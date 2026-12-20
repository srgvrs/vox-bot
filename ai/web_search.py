# Palabras que sugieren que la consulta necesita datos actuales de la web.
_WEB_SEARCH_KEYWORDS = (
    "noticia",
    "noticias",
    "última hora",
    "ultima hora",
    "hoy",
    "ayer",
    "esta semana",
    "este mes",
    "este año",
    "actual",
    "actualmente",
    "precio",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "resultado",
    "marcador",
    "quién ganó",
    "quien gano",
    "cuándo",
    "cuando",
    "dónde",
    "donde",
    "qué pasó",
    "que paso",
    "últimos",
    "ultimos",
    "reciente",
    "recientes",
    "2024",
    "2025",
    "2026",
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si la consulta parece requerir datos actuales de la web."""
    lowered = text.lower()
    return any(kw in lowered for kw in _WEB_SEARCH_KEYWORDS)


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    - Si la consulta es de noticias genéricas, usa el endpoint de noticias de
      DDG (devuelve artículos reales con título, fuente y fecha).
    - Si no, usa la búsqueda web normal.
    - Si el fetch está habilitado, añade un extracto del contenido real de las
      páginas más relevantes.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    items = await search_results(query, max_results)
    if not items:
        return ""

    # Fetch en paralelo de las primeras N páginas (si está habilitado).
    # Se prefieren URLs de artículo (con ruta) sobre portadas ("/").
    excerpts: dict[str, str] = {}
    if settings.web_fetch_enabled and settings.web_fetch_max_pages > 0:
        candidates = [it["href"] for it in items if it["href"]]
        candidates.sort(key=_url_specificity, reverse=True)
        urls = candidates[: settings.web_fetch_max_pages]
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
        header = f"[{i}] {item['title']}"
        meta_parts: list[str] = []
        if item.get("source"):
            meta_parts.append(item["source"])
        if item.get("date"):
            meta_parts.append(item["date"])
        if meta_parts:
            header += f" ({' · '.join(meta_parts)})"
        block = f"{header}\n{item['body']}\n{item['href']}".strip()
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


def _search_news_sync(query: str, max_results: int) -> list[dict]:
    """Búsqueda en el endpoint de noticias de DDG (artículos reales con fecha)."""
    return DDGS().news(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )
"""Búsqueda web con DuckDuckGo (ddgs) y extracción de texto de páginas.

Provee:
- `search_results`: lista de resultados normalizados (title, body, href, ...).
- `search_context`: bloque de texto listo para inyectar en el prompt.
- `needs_web_search`: heurística para decidir si hace falta buscar.
- `fetch_page_text`: descarga y extrae texto plano de una URL.

Incluye caché TTL por consulta/URL, circuit breaker por host y reintentos cortos.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp
from ddgs import DDGS

from config import settings
from utils.cache import TTLCache, normalize_query

logger = logging.getLogger(__name__)

# --- Configuración interna -------------------------------------------------

_MAX_RESULTS = 8
_FETCH_RETRIES = 2
_FETCH_BACKOFF_S = 0.5
_FETCH_MAX_BYTES = 512 * 1024  # 512 KB por página
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Caché de resultados de búsqueda (por consulta normalizada).
_results_cache: TTLCache[list[dict[str, Any]]] = TTLCache(ttl_seconds=300)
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


# --- Búsqueda --------------------------------------------------------------

# Palabras que sugieren que la consulta necesita datos actuales de la web.
_WEB_SEARCH_KEYWORDS = (
    "noticia",
    "noticias",
    "última hora",
    "ultima hora",
    "hoy",
    "ayer",
    "esta semana",
    "este mes",
    "este año",
    "actual",
    "actualmente",
    "precio",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "resultado",
    "marcador",
    "quién ganó",
    "quien gano",
    "cuándo",
    "cuando",
    "dónde",
    "donde",
    "qué pasó",
    "que paso",
    "últimos",
    "ultimos",
    "reciente",
    "recientes",
    "2024",
    "2025",
    "2026",
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si la consulta parece requerir datos actuales de la web."""
    lowered = text.lower()
    return any(kw in lowered for kw in _WEB_SEARCH_KEYWORDS)


async def search_results(
    query: str, max_results: int = _MAX_RESULTS
) -> list[dict[str, Any]]:
    """Busca en la web y devuelve una lista de resultados normalizados.

    Cada resultado es un dict con: title, body, href, source, date.
    Usa caché TTL por consulta normalizada.
    """
    key = normalize_query(query)
    cached = _results_cache.get(key)
    if cached is not None:
        return cached

    try:
        raw = await asyncio.to_thread(_search_sync, query, max_results)
    except Exception:
        logger.exception("Búsqueda web falló para %r", query)
        return []

    items = _normalize_results(raw)
    if items:
        _results_cache.set(key, items)
    return items


def _normalize_results(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza los resultados de ddgs a un formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        href = (r.get("href") or r.get("url") or "").strip()
        if not href:
            continue
        items.append(
            {
                "title": (r.get("title") or "").strip(),
                "body": (r.get("body") or r.get("snippet") or "").strip(),
                "href": href,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    - Si el fetch está habilitado, añade un extracto del contenido real de las
      páginas más relevantes.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    items = await search_results(query, max_results)
    if not items:
        return ""

    # Fetch en paralelo de las primeras N páginas (si está habilitado).
    # Se prefieren URLs de artículo (con ruta) sobre portadas ("/").
    excerpts: dict[str, str] = {}
    if settings.web_fetch_enabled and settings.web_fetch_max_pages > 0:
        candidates = [it["href"] for it in items if it["href"]]
        candidates.sort(key=_url_specificity, reverse=True)
        urls = candidates[: settings.web_fetch_max_pages]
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
        header = f"[{i}] {item['title']}"
        meta_parts: list[str] = []
        if item.get("source"):
            meta_parts.append(item["source"])
        if item.get("date"):
            meta_parts.append(item["date"])
        if meta_parts:
            header += f" ({' · '.join(meta_parts)})"
        block = f"{header}\n{item['body']}\n{item['href']}".strip()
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


# --- Backends bloqueantes (se ejecutan en hilo) ----------------------------

def _search_sync(query: str, max_results: int) -> list[dict[str, Any]]:
    # ddgs es bloqueante: se ejecuta en un hilo aparte.
    return DDGS().text(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )


def _search_news_sync(query: str, max_results: int) -> list[dict[str, Any]]:
    """Búsqueda en el endpoint de noticias de DDG (artículos reales con fecha)."""
    return DDGS().news(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )
