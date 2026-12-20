"""Búsqueda web ligera para el chatbot (ddgs, sin clave) + fetch de páginas."""
import asyncio
import logging
import re
import time
from urllib.parse import urlparse

import aiohttp
from ddgs import DDGS

from config import settings
from utils.cache import TTLCache

logger = logging.getLogger(__name__)

_MAX_RESULTS = 5
_TIMEOUT_S = 15

# Fetch de páginas
_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_FETCH_MAX_BYTES = 512 * 1024  # 512 KB por página
_FETCH_RETRIES = 2
_FETCH_BACKOFF_S = 0.6
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

# Caché de páginas fetcheadas (clave: URL normalizada).
_page_cache: TTLCache[str] = TTLCache(
    ttl_seconds=settings.web_fetch_cache_minutes * 60
)
# Circuit breaker por host.
_host_failures: dict[str, int] = {}
_host_skip_until: dict[str, float] = {}

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# Palabras clave que sugieren que la pregunta necesita información fresca.
# Heurística simple: si aparece alguna, se dispara la búsqueda web.
_FRESH_KEYWORDS = (
    "hoy",
    "ahora",
    "actual",
    "actualmente",
    "último",
    "ultimo",
    "última",
    "ultima",
    "reciente",
    "recientes",
    "noticia",
    "noticias",
    "precio",
    "precios",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "temperatura",
    "versión",
    "version",
    "lanzamiento",
    "estreno",
    "2024",
    "2025",
    "2026",
    "quién ganó",
    "quien gano",
    "resultado",
    "resultados",
    "marcador",
    "elecciones",
    "dólar",
    "dolar",
    "euro",
    "bitcoin",
    "bolsa",
    "acción",
    "accion",
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si el texto parece requerir información actual."""
    lowered = text.lower()
    return any(kw in lowered for kw in _FRESH_KEYWORDS)


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    Incluye el snippet de DDG y, si el fetch está habilitado, un extracto del
    contenido real de las páginas más relevantes.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    raw = await asyncio.wait_for(
        asyncio.to_thread(_search_sync, query, max_results),
        timeout=_TIMEOUT_S,
    )
    if not raw:
        return ""

    items: list[dict] = []
    for item in raw:
        title = (item.get("title") or "").strip()
        body = (item.get("body") or "").strip()
        href = (item.get("href") or "").strip()
        if not title and not body:
            continue
        items.append({"title": title, "body": body, "href": href})

    if not items:
        return ""

    # Fetch en paralelo de las primeras N páginas (si está habilitado).
    excerpts: dict[str, str] = {}
    if settings.web_fetch_enabled and settings.web_fetch_max_pages > 0:
        urls = [it["href"] for it in items if it["href"]][
            : settings.web_fetch_max_pages
        ]
        if urls:
            results = await asyncio.gather(
                *(fetch_page_text(u) for u in urls),
                return_exceptions=True,
            )
            for url, res in zip(urls, results):
                if isinstance(res, str) and res:
                    excerpts[url] = res

    lines: list[str] = []
    for i, item in enumerate(items, start=1):
        block = f"[{i}] {item['title']}\n{item['body']}\n{item['href']}".strip()
        excerpt = excerpts.get(item["href"])
        if excerpt:
            block += f"\n--- Extracto de la página ---\n{excerpt}"
        lines.append(block)
    return "\n\n".join(lines)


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
    last_exc: Exception | None = None
    for attempt in range(_FETCH_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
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
    """Extrae título + texto plano del HTML, truncado a web_fetch_max_chars."""
    title_match = _TITLE_RE.search(html)
    title = _WS_RE.sub(" ", title_match.group(1)).strip() if title_match else ""

    cleaned = _SCRIPT_STYLE_RE.sub(" ", html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()

    limit = settings.web_fetch_max_chars
    if title:
        body = cleaned[: max(0, limit - len(title) - 2)]
        text = f"{title}\n{body}".strip()
    else:
        text = cleaned[:limit]
    return text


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


def _search_sync(query: str, max_results: int) -> list[dict]:
    # ddgs es bloqueante: se ejecuta en un hilo aparte.
    return DDGS().text(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )
