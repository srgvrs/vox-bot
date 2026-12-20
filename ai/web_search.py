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
    r"<(script|style|noscript|nav|footer|header|aside)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEADING_RE = re.compile(
    r"<h[1-3][^>]*>(.*?)</h[1-3]>", re.IGNORECASE | re.DOTALL
)
_ARTICLE_RE = re.compile(
    r"<article[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL
)
_MAIN_RE = re.compile(r"<main[^>]*>(.*?)</main>", re.IGNORECASE | re.DOTALL)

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


# Meses en español para detectar preguntas con fecha ("diciembre 2026").
_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "setiembre", "octubre",
    "noviembre", "diciembre",
)
_MONTH_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(?:de\s+)?(20\d{2})\b",
    re.IGNORECASE,
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si el texto parece requerir información actual."""
    lowered = text.lower()
    if any(kw in lowered for kw in _FRESH_KEYWORDS):
        return True
    # Fechas tipo "diciembre 2026" o "de diciembre de 2026".
    if _MONTH_YEAR_RE.search(text):
        return True
    return False


# Palabras de relleno que no aportan tema a una consulta de noticias.
_FILLER_WORDS = {
    "una", "un", "unos", "unas", "el", "la", "los", "las", "de", "del",
    "que", "qué", "cual", "cuál", "como", "cómo", "cuando", "cuándo",
    "reciente", "recientes", "nueva", "nuevo", "nuevas", "nuevos",
    "actual", "actuales", "hoy", "ahora", "última", "ultima", "últimas",
    "ultimas", "último", "ultimo", "últimos", "ultimos", "hora",
    "noticia", "noticias", "news", "dime", "dame", "muéstrame",
    "muestrame", "enséñame", "ensename", "cuéntame", "cuentame",
    "busca", "buscar", "encuentra", "quiero", "ver", "saber",
    "sobre", "acerca", "algo", "algunas", "algunos", "por", "favor",
    "favor", "me", "te", "se", "lo", "le", "y", "o", "a", "en", "con",
}

# Palabras que indican que el usuario quiere noticias (no un tema concreto).
_NEWS_HINTS = (
    "noticia", "noticias", "última hora", "ultima hora",
    "últimas noticias", "ultimas noticias", "actualidad",
    "qué pasa", "que pasa", "novedades", "titulares",
)


def _looks_like_news_query(query: str) -> bool:
    """True si la consulta pide noticias genéricas (no un tema concreto)."""
    lowered = query.lower()
    if not any(h in lowered for h in _NEWS_HINTS):
        return False
    # Si además hay un tema sustantivo (más allá de relleno), no es genérica.
    tokens = re.findall(r"[a-záéíóúñü]+", lowered)
    meaningful = [t for t in tokens if t not in _FILLER_WORDS and len(t) > 2]
    return len(meaningful) == 0


def _strip_filler(query: str) -> str:
    """Quita palabras de relleno para quedarse con el tema real."""
    tokens = re.findall(r"[A-Za-zÁÉÍÓÚÑÜáéíóúñü0-9]+", query)
    kept = [t for t in tokens if t.lower() not in _FILLER_WORDS]
    return " ".join(kept).strip()


def _enrich_query(query: str) -> str:
    """Limpia la consulta y añade la fecha si es genérica.

    - Quita relleno ('una noticia reciente' -> '').
    - Si queda vacío, usa 'última hora' + fecha para forzar resultados frescos.
    - Si ya incluye un año, no toca.
    """
    q = query.strip()
    if not q:
        return q
    if re.search(r"\b20\d{2}\b", q):
        return q

    cleaned = _strip_filler(q)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if not cleaned:
        # Consulta genérica de noticias: usar término de actualidad + fecha.
        return f"última hora {today}"
    if len(cleaned.split()) <= 2:
        return f"{cleaned} {today}"
    return cleaned


async def search_results(
    query: str, max_results: int = _MAX_RESULTS
) -> list[dict[str, str]]:
    """Devuelve resultados web estructurados (title, body, href, source, date).

    No lanza excepción: si la búsqueda falla devuelve una lista vacía.
    """
    is_news = _looks_like_news_query(query)
    enriched = _enrich_query(query)

    raw: list[dict] = []
    if is_news:
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(_search_news_sync, enriched, max_results),
                timeout=_TIMEOUT_S,
            )
        except Exception:
            logger.exception("Búsqueda de noticias falló; se intenta búsqueda web")
            raw = []

    if not raw:
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(_search_sync, enriched, max_results),
                timeout=_TIMEOUT_S,
            )
        except Exception:
            logger.exception("Búsqueda web falló para %r", query)
            return []

    items: list[dict[str, str]] = []
    for item in raw:
        title = (item.get("title") or "").strip()
        body = (item.get("body") or "").strip()
        href = (item.get("href") or item.get("url") or "").strip()
        source = (item.get("source") or "").strip()
        date = (item.get("date") or "").strip()
        if not title and not body:
            continue
        items.append(
            {
                "title": title,
                "body": body,
                "href": href,
                "source": source,
                "date": date,
            }
        )
    return items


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
