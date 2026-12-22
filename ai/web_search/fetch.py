"""Descarga y extracción de texto de páginas web, con circuit breaker."""
from __future__ import annotations

import asyncio
import logging
import re
import ssl
import time
from urllib.parse import urlparse

import aiohttp
import certifi

from config import settings
from utils.cache import TTLCache

logger = logging.getLogger(__name__)

# --- Configuración interna -------------------------------------------------

_FETCH_RETRIES = 2
_FETCH_BACKOFF_S = 0.5
_FETCH_MAX_BYTES = 512 * 1024  # 512 KB por página
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Caché de texto extraído de páginas (por URL).
_page_cache: TTLCache[str] = TTLCache(ttl_seconds=600)

# Circuit breaker por host.
_host_failures: dict[str, int] = {}
_host_skip_until: dict[str, float] = {}

# Regex para extraer texto del HTML.
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEADING_RE = re.compile(r"<h[1-3][^>]*>(.*?)</h[1-3]>", re.IGNORECASE | re.DOTALL)
_ARTICLE_RE = re.compile(r"<article[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL)
_MAIN_RE = re.compile(r"<main[^>]*>(.*?)</main>", re.IGNORECASE | re.DOTALL)
_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Frases de boilerplate que se eliminan del texto extraído de páginas.
_BOILERPLATE_PHRASES = (
    "aceptar cookies",
    "aceptar todas",
    "política de cookies",
    "politica de cookies",
    "suscríbete",
    "suscribete",
    "inicia sesión",
    "inicia sesion",
    "regístrate",
    "registrate",
    "compartir en",
    "síguenos",
    "siguenos",
    "todos los derechos reservados",
    "all rights reserved",
    "privacy policy",
    "terms of service",
    "cookie policy",
    "skip to content",
    "saltar al contenido",
    "menú principal",
    "menu principal",
)


async def fetch_page_text(url: str) -> str:
    """Descarga una URL y devuelve texto plano (título + cuerpo) o '' si falla.

    - Respeta el circuit breaker por host.
    - Usa caché TTL por URL.
    - Timeout y reintentos cortos.
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""

    cached = _page_cache.get(url)
    if cached is not None:
        return cached

    host = (urlparse(url).hostname or "").lower()
    if host and _is_host_skipped(host):
        return ""

    text = await _fetch_with_retries(url)
    if text:
        _page_cache.set(url, text)
        if host:
            _record_host_success(host)
    elif host:
        _record_host_failure(host)
    return text


async def _fetch_with_retries(url: str) -> str:
    timeout = aiohttp.ClientTimeout(total=settings.web_fetch_timeout_s)
    headers = {
        "User-Agent": _FETCH_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    last_exc: Exception | None = None
    for attempt in range(_FETCH_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(
                timeout=timeout, connector=aiohttp.TCPConnector(ssl=ssl_ctx)
            ) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status >= 400:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                        )
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "html" not in ctype and "text" not in ctype:
                        return ""
                    raw = await resp.content.read(_FETCH_MAX_BYTES)
                    html = raw.decode("utf-8", errors="ignore")
                    return _extract_text(html)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < _FETCH_RETRIES:
                await asyncio.sleep(_FETCH_BACKOFF_S * (attempt + 1))
                continue
    logger.info("Fetch falló para %s: %s", url, last_exc)
    return ""


def _extract_text(html: str) -> str:
    """Extrae título + titulares + texto plano del HTML.

    Prioriza el contenido real (article/main) y los encabezados h1-h3, que
    suelen ser los titulares de las noticias. Trunca a web_fetch_max_chars.
    """
    title_match = _TITLE_RE.search(html)
    title = _WS_RE.sub(" ", title_match.group(1)).strip() if title_match else ""

    # 1) Titulares: encabezados h1-h3 (lo más útil en portadas de noticias).
    headings: list[str] = []
    for m in _HEADING_RE.finditer(html):
        h = _WS_RE.sub(" ", _TAG_RE.sub(" ", m.group(1))).strip()
        if h and h not in headings:
            headings.append(h)

    # 2) Cuerpo: preferir <article>, luego <main>, luego todo el documento.
    body_html = html
    article_match = _ARTICLE_RE.search(html)
    if article_match:
        body_html = article_match.group(1)
    else:
        main_match = _MAIN_RE.search(html)
        if main_match:
            body_html = main_match.group(1)

    cleaned = _SCRIPT_STYLE_RE.sub(" ", body_html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    cleaned = _strip_boilerplate(cleaned)

    limit = settings.web_fetch_max_chars
    parts: list[str] = []
    if title:
        parts.append(title)
    if headings:
        # Los titulares son lo más valioso: van primero y con tope propio.
        head_block = "\n".join(f"• {h}" for h in headings[:15])
        parts.append(head_block)
    if cleaned:
        parts.append(cleaned)

    text = "\n".join(parts).strip()
    return text[:limit]


def _strip_boilerplate(text: str) -> str:
    """Elimina frases comunes de navegación/cookies/footers del texto."""
    lowered = text.lower()
    # Si el texto es corto, no vale la pena procesarlo.
    if len(text) < 200:
        return text
    # Cortar en oraciones aproximadas y descartar las que son boilerplate.
    parts = re.split(r"(?<=[.!?])\s+", text)
    kept: list[str] = []
    for part in parts:
        low = part.lower().strip()
        if not low:
            continue
        if any(phrase in low for phrase in _BOILERPLATE_PHRASES):
            continue
        # Descartar fragmentos muy cortos que suelen ser menús.
        if len(low) < 25 and not low.endswith((".", "!", "?")):
            continue
        kept.append(part)
    result = " ".join(kept).strip()
    return result if result else text


def _url_specificity(url: str) -> int:
    """Heurística: URLs de artículo (ruta larga) puntúan más que portadas."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return 0
    path = (parsed.path or "").strip("/")
    if not path:
        return 0
    # Más segmentos y más longitud => más probable que sea un artículo.
    return len(path) + path.count("/") * 10


# --- Circuit breaker por host ----------------------------------------------

def _is_host_skipped(host: str) -> bool:
    return time.monotonic() < _host_skip_until.get(host, 0.0)


def _record_host_failure(host: str) -> None:
    count = _host_failures.get(host, 0) + 1
    _host_failures[host] = count
    if count >= _CIRCUIT_FAILURES:
        _host_skip_until[host] = time.monotonic() + _CIRCUIT_SECONDS
        logger.warning(
            "Fetch: host %s en pausa %ss tras %d fallos",
            host,
            _CIRCUIT_SECONDS,
            count,
        )


def _record_host_success(host: str) -> None:
    _host_failures.pop(host, None)
    _host_skip_until.pop(host, None)
