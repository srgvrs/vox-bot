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
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import aiohttp
from ddgs import DDGS

from config import settings
from search.base import ImageResult  # noqa: F401  (referencia de tipos)
from search.chain import SearchChain
from search.ddg import DuckDuckGoProvider
from search.serper import SerperProvider
from utils.cache import TTLCache, normalize_query

logger = logging.getLogger(__name__)

# Cadena de proveedores de imágenes reutilizada como backend de búsqueda web.
# Se instancia una sola vez (perezosamente) para conservar el circuit breaker
# y el contador diario de Serper entre llamadas.
_search_chain: SearchChain | None = None

# Tope del texto devuelto por la herramienta web_search al modelo.
_WEB_SEARCH_TOOL_MAX_CHARS = 6000
_WEB_SEARCH_TOOL_MAX_RESULTS = 5
_WEB_SEARCH_TOOL_SNIPPET_CHARS = 400

# Máximo de resultados combinados (Serper /search + /news).
_COMBINED_MAX_RESULTS = 6

# Endpoints de Serper.
_SERPER_SEARCH_URL = "https://google.serper.dev/search"
_SERPER_NEWS_URL = "https://google.serper.dev/news"
_SERPER_TIMEOUT_S = 8

# Periodos válidos para `tbs=qdr:<periodo>` (día/semana/mes/año).
_VALID_PERIODOS = ("d", "w", "m", "y")
_DEFAULT_PERIODO = "m"

# Dominios de imágenes que no aportan texto útil al modelo.
_IMAGE_DOMAINS = (
    "i.redd.it",
    "preview.redd.it",
    "i.ytimg.com",
    "pinimg.com",
)
_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# Aviso que se antepone al resultado cuando se tuvo que relajar el filtro.
_AVISO_DATOS_ANTIGUOS = (
    "AVISO: no se encontraron resultados recientes para el periodo pedido; "
    "los datos siguientes pueden ser antiguos o no estar filtrados por fecha."
)


def _get_search_chain() -> SearchChain:
    """Devuelve la cadena de proveedores (Serper -> DuckDuckGo), creándola
    la primera vez."""
    global _search_chain
    if _search_chain is None:
        providers = []
        if settings.serper_api_key:
            providers.append(SerperProvider())
        providers.append(DuckDuckGoProvider())
        _search_chain = SearchChain(providers)
    return _search_chain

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

# Frases que piden explícitamente una búsqueda en internet.
_WEB_SEARCH_INTENT_PHRASES = (
    "realiza una búsqueda",
    "realiza una busqueda",
    "realizar una búsqueda",
    "realizar una busqueda",
    "haz una búsqueda",
    "haz una busqueda",
    "hacer una búsqueda",
    "hacer una busqueda",
    "hazme una búsqueda",
    "hazme una busqueda",
    "búscame",
    "buscame",
    "busca en internet",
    "busca en la web",
    "busca en google",
    "busca en línea",
    "busca en linea",
    "checa en internet",
    "checa en la web",
    "checa en google",
    "checa en línea",
    "checa en linea",
    "revisa en internet",
    "revisa en la web",
    "revisa en google",
    "investiga en internet",
    "investiga en la web",
    "investiga en google",
    "consulta en internet",
    "consulta en la web",
    "consulta en google",
    "busca información",
    "busca informacion",
    "busca info",
    "search the web",
    "search online",
    "google this",
    "look it up",
    "look this up",
    "qué es ",
    "que es ",
    "cómo funciona",
    "como funciona",
    "dónde comprar",
    "donde comprar",
    "cuánto cuesta",
    "cuanto cuesta",
    "cuál es el mejor",
    "cual es el mejor",
)

# Palabras que sugieren que la consulta es de noticias (usa endpoint news).
_NEWS_KEYWORDS = (
    "noticia",
    "noticias",
    "última hora",
    "ultima hora",
    "últimos",
    "ultimos",
    "reciente",
    "recientes",
    "ayer",
    "esta semana",
    "este mes",
)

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

# Dominios de tecnología / open source que se prefieren al ordenar resultados.
_TECH_DOMAINS = (
    "github.com",
    "gitlab.com",
    "mit.edu",
    "arxiv.org",
    "stackoverflow.com",
    "stackexchange.com",
    "developer.mozilla.org",
    "docs.python.org",
    "pypi.org",
    "npmjs.com",
    "readthedocs.io",
    "wikipedia.org",
    "huggingface.co",
    "openai.com",
    "anthropic.com",
    "kernel.org",
    "apache.org",
    "mozilla.org",
    "w3.org",
    "ietf.org",
)


_DIAS_ES = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)
_MESES_ES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def current_date_es() -> str:
    """Devuelve la fecha actual del sistema en español, p. ej.
    'domingo, 20 de diciembre de 2026'."""
    now = datetime.now()
    return (
        f"{_DIAS_ES[now.weekday()]}, {now.day} de "
        f"{_MESES_ES[now.month - 1]} de {now.year}"
    )


def current_year() -> int:
    """Año actual del sistema (útil para acotar búsquedas de actualidad)."""
    return datetime.now().year


def needs_web_search(text: str) -> bool:
    """Heurística: True si la consulta parece requerir datos actuales de la web.

    Detecta dos casos:
    - Palabras clave de actualidad (noticias, precios, clima, fechas, ...).
    - Frases que piden explícitamente buscar en internet ("realiza una
      búsqueda", "checa en internet", "búscame", ...).
    """
    lowered = text.lower()
    if any(kw in lowered for kw in _WEB_SEARCH_KEYWORDS):
        return True
    return any(phrase in lowered for phrase in _WEB_SEARCH_INTENT_PHRASES)


def _is_tech_domain(url: str) -> bool:
    """True si la URL pertenece a un dominio de tecnología / open source."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _TECH_DOMAINS)


def _dedupe_by_host(
    items: list[dict[str, Any]], max_per_host: int = 2
) -> list[dict[str, Any]]:
    """Limita cuántos resultados se conservan por host (diversidad)."""
    counts: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    for it in items:
        try:
            host = (urlparse(it["href"]).hostname or "").lower()
        except ValueError:
            host = ""
        if host:
            counts[host] = counts.get(host, 0) + 1
            if counts[host] > max_per_host:
                continue
        kept.append(it)
    return kept


def _is_news_query(query: str) -> bool:
    """True si la consulta parece pedir noticias (usa el endpoint news)."""
    lowered = query.lower()
    return any(kw in lowered for kw in _NEWS_KEYWORDS)


async def search_results(
    query: str, max_results: int = _MAX_RESULTS
) -> list[dict[str, Any]]:
    """Busca en la web y devuelve una lista de resultados normalizados.

    Cada resultado es un dict con: title, body, href, source, date.
    Usa caché TTL por consulta normalizada.
    Para consultas de noticias usa el endpoint news de DDG (artículos reales
    con fuente y fecha); si falla, cae al endpoint web normal.
    """
    key = normalize_query(query)
    cached = _results_cache.get(key)
    if cached is not None:
        return cached

    # Para consultas de actualidad, añadir el año actual a la query si no
    # aparece ya, para que DDG priorice resultados frescos.
    effective_query = query
    year = str(current_year())
    if _is_news_query(query) and year not in query:
        effective_query = f"{query} {year}"

    raw: list[dict[str, Any]] = []
    if _is_news_query(query):
        try:
            raw = await asyncio.to_thread(
                _search_news_sync, effective_query, max_results
            )
            logger.info(
                "search_results: backend=ddgs.news query=%r raw=%d",
                effective_query,
                len(raw or []),
            )
        except Exception:
            logger.exception(
                "search_results: backend=ddgs.news falló query=%r",
                effective_query,
            )
            raw = []
    if not raw:
        try:
            raw = await asyncio.to_thread(
                _search_sync, effective_query, max_results
            )
            logger.info(
                "search_results: backend=ddgs.text query=%r raw=%d",
                effective_query,
                len(raw or []),
            )
        except Exception as exc:
            # "No results found" es un resultado normal, no un fallo real:
            # se registra como info para no ensuciar el log con tracebacks.
            if "no results" in str(exc).lower():
                logger.info(
                    "Búsqueda web sin resultados para %r (ddgs: %s)",
                    query,
                    exc,
                )
            else:
                logger.exception("Búsqueda web falló para %r", query)
            return []

    items = _normalize_results(raw)
    logger.info(
        "search_results: query=%r raw=%d normalizados=%d",
        query,
        len(raw or []),
        len(items),
    )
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


async def buscar_web(q: str, n: int = 4) -> str:
    """Busca en la web y devuelve un texto plano con título, snippet y URL.

    - Usa `ddgs` (síncrono) vía `asyncio.to_thread` a través de `search_results`.
    - Cada snippet se recorta a 500 caracteres.
    - Devuelve "" si no hay resultados o si la búsqueda falla.
    """
    try:
        items = await search_results(q, max_results=n)
    except Exception:
        logger.exception("buscar_web falló para %r", q)
        return ""
    if not items:
        return ""
    lines: list[str] = []
    for i, it in enumerate(items[:n], start=1):
        title = (it.get("title") or "(sin título)").strip()
        snippet = (it.get("body") or "").strip()
        if len(snippet) > 500:
            snippet = snippet[:500].rstrip() + "…"
        href = (it.get("href") or "").strip()
        lines.append(f"[{i}] {title}\n{snippet}\n{href}".strip())
    return "\n\n".join(lines)


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    - Si el fetch está habilitado, añade un extracto del contenido real de las
      páginas más relevantes.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    items = await search_results(query, max_results)
    if not items:
        return ""

    # Inyectar la fecha actual del sistema para que el modelo sepa qué es
    # "hoy" y pueda interpretar correctamente noticias recientes.
    date_header = (
        f"Fecha actual del sistema: {current_date_es()} "
        f"(año {current_year()}).\n"
        "Usa esta fecha como referencia para interpretar 'hoy', 'ayer', "
        "'esta semana', etc. Si los resultados no muestran fechas claras, "
        "indícalo en lugar de inventar.\n\n"
    )

    # Preferir dominios de tecnología / open source (GitHub, MIT, arXiv, ...)
    # manteniendo el orden original de DDG dentro de cada grupo.
    items = sorted(items, key=lambda it: 0 if _is_tech_domain(it["href"]) else 1)

    # Limitar a 2 resultados por host para que el contexto sea más diverso.
    items = _dedupe_by_host(items, max_per_host=2)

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
    return date_header + "\n\n".join(lines)


def _is_image_url(url: str) -> bool:
    """True si la URL apunta a una imagen (dominio de imágenes o extensión)."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if any(host == d or host.endswith("." + d) for d in _IMAGE_DOMAINS):
        return True
    path = (parsed.path or "").lower()
    return path.endswith(_IMAGE_EXTENSIONS)


def _filter_useful(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Descarta resultados que son imágenes (no aportan texto al modelo)."""
    return [it for it in items if not _is_image_url(it.get("href") or "")]


async def _serper_post(
    url: str, query: str, tbs: str | None, num: int
) -> list[dict[str, Any]]:
    """POST a un endpoint de Serper y devuelve la lista cruda de resultados.

    Lanza excepción si la petición falla o si no hay API key.
    """
    api_key = settings.serper_api_key
    if not api_key:
        raise RuntimeError("SERPER_API_KEY no configurada")
    payload: dict[str, Any] = {"q": query, "num": num, "gl": "us", "hl": "en"}
    if tbs:
        payload["tbs"] = tbs
    headers = {
        "X-API-KEY": api_key,
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=_SERPER_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Serper {url} respondió {resp.status}")
            data = await resp.json()
    if url == _SERPER_NEWS_URL:
        return list(data.get("news") or [])
    return list(data.get("organic") or [])


def _normalize_serper_news(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza resultados de Serper /news al formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        link = (r.get("link") or r.get("url") or "").strip()
        if not link:
            continue
        items.append(
            {
                "title": (r.get("title") or "").strip(),
                "body": (r.get("snippet") or "").strip(),
                "href": link,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


def _normalize_serper_search(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza resultados de Serper /search al formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        link = (r.get("link") or r.get("url") or "").strip()
        if not link:
            continue
        items.append(
            {
                "title": (r.get("title") or "").strip(),
                "body": (r.get("snippet") or "").strip(),
                "href": link,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


def _parse_date_loose(value: str) -> datetime | None:
    """Intenta parsear fechas tipo '2 days ago', 'Dec 20, 2026', ISO, etc."""
    if not value:
        return None
    v = value.strip()
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in (
        "%b %d, %Y",
        "%B %d, %Y",
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            continue
    low = v.lower()
    m = re.match(r"(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        now = datetime.now()
        if unit == "minute":
            return now - timedelta(minutes=n)
        if unit == "hour":
            return now - timedelta(hours=n)
        if unit == "day":
            return now - timedelta(days=n)
        if unit == "week":
            return now - timedelta(weeks=n)
        if unit == "month":
            return now - timedelta(days=30 * n)
        if unit == "year":
            return now - timedelta(days=365 * n)
    return None


def _combine_serper_results(
    search_items: list[dict[str, Any]],
    news_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Combina /search y /news: deduplica por URL, conserva fecha y fuente,
    ordena de más nuevo a más viejo y limita a `_COMBINED_MAX_RESULTS`."""
    by_url: dict[str, dict[str, Any]] = {}
    for it in news_items + search_items:
        href = it.get("href") or ""
        if not href:
            continue
        existing = by_url.get(href)
        if existing is None:
            by_url[href] = it
            continue
        if not existing.get("date") and it.get("date"):
            existing["date"] = it["date"]
        if not existing.get("source") and it.get("source"):
            existing["source"] = it["source"]
        if not existing.get("body") and it.get("body"):
            existing["body"] = it["body"]

    combined = list(by_url.values())

    def _sort_key(it: dict[str, Any]) -> tuple[int, float]:
        dt = _parse_date_loose(it.get("date") or "")
        if dt is None:
            return (1, 0.0)
        return (0, -dt.timestamp())

    combined.sort(key=_sort_key)
    return combined[:_COMBINED_MAX_RESULTS]


async def web_search_tool(query: str, periodo: str = _DEFAULT_PERIODO) -> str:
    """Herramienta `web_search` para function calling.

    - Usa la cadena existente (Serper -> DuckDuckGo) y el endpoint de noticias
      de DDG cuando la consulta parece de actualidad.
    - `periodo` (d/w/m/y, default "m") se pasa a Serper como `tbs=qdr:<periodo>`.
    - Filtra resultados que sean imágenes (dominios de imágenes o extensiones
      .png/.jpg/.jpeg/.gif/.webp).
    - Si no hay resultados útiles, reintenta con `qdr:y` y luego sin filtro;
      en esos casos antepone un AVISO de que los datos pueden ser antiguos.
    - Devuelve un texto compacto: máx. 5 resultados con título, fecha (si
      existe), snippet y URL. Tope ~6000 caracteres.
    - NUNCA lanza excepciones. Si todo falla o no hay resultados, devuelve un
      string que empieza con "ERROR:" describiendo el fallo. El error real se
      registra en el log con timestamp.
    """
    query = (query or "").strip()
    if not query:
        return "ERROR: consulta vacía"

    periodo = (periodo or _DEFAULT_PERIODO).strip().lower()
    if periodo not in _VALID_PERIODOS:
        periodo = _DEFAULT_PERIODO

    logger.info(
        "web_search_tool: inicio query=%r periodo=%r serper_key=%s",
        query,
        periodo,
        bool(settings.serper_api_key),
    )
    try:
        items, aviso = await _web_search_tool_results(query, periodo)
    except Exception as exc:  # red de seguridad: nunca propagar
        logger.exception(
            "web_search_tool falló para %r: %s", query, exc
        )
        return f"ERROR: la búsqueda web falló ({type(exc).__name__})"
    logger.info(
        "web_search_tool: fin query=%r items=%d aviso=%s",
        query,
        len(items),
        aviso,
    )

    if not items:
        logger.warning(
            "web_search_tool sin resultados para %r (periodo=%s)",
            query,
            periodo,
        )
        return "ERROR: Serper y DDG no devolvieron resultados"

    text = _format_web_search_tool(items)
    if aviso:
        text = f"{aviso}\n\n{text}"
    if len(text) > _WEB_SEARCH_TOOL_MAX_CHARS:
        text = text[:_WEB_SEARCH_TOOL_MAX_CHARS].rstrip() + "\n…(recortado)"
    return text


async def _web_search_tool_results(
    query: str, periodo: str
) -> tuple[list[dict[str, Any]], bool]:
    """Obtiene resultados normalizados para la herramienta.

    Devuelve `(items, aviso)` donde `aviso` es True si se tuvo que relajar el
    filtro de fecha (los datos pueden ser antiguos).

    Orden de intentos:
    1. Endpoint news de DDG (si la consulta parece de noticias).
    2. Cadena Serper -> DuckDuckGo con `tbs=qdr:<periodo>`.
    3. Cadena con `tbs=qdr:y`.
    4. Cadena sin filtro de fecha.
    """
    # 1) Para consultas de novedades/noticias: combinar Serper /news + /search.
    if _is_news_query(query) and settings.serper_api_key:
        try:
            tbs = f"qdr:{periodo}"
            news_raw, search_raw = await asyncio.gather(
                _serper_post(_SERPER_NEWS_URL, query, tbs, _COMBINED_MAX_RESULTS),
                _serper_post(_SERPER_SEARCH_URL, query, tbs, _COMBINED_MAX_RESULTS),
                return_exceptions=True,
            )
            news_items = (
                _normalize_serper_news(news_raw)
                if not isinstance(news_raw, Exception)
                else []
            )
            search_items = (
                _normalize_serper_search(search_raw)
                if not isinstance(search_raw, Exception)
                else []
            )
            if isinstance(news_raw, Exception):
                logger.warning(
                    "web_search_tool: Serper /news falló para %r: %s",
                    query,
                    news_raw,
                )
            if isinstance(search_raw, Exception):
                logger.warning(
                    "web_search_tool: Serper /search falló para %r: %s",
                    query,
                    search_raw,
                )
            combined = _combine_serper_results(search_items, news_items)
            # Registrar descartados y conservados tras el filtro de Serper.
            seen_urls: set[str] = set()
            kept: list[dict[str, Any]] = []
            for it in combined:
                href = (it.get("href") or "").strip()
                if not href:
                    continue
                if href in seen_urls:
                    logger.info(
                        "Descartado: %s motivo=duplicado", href
                    )
                    continue
                if _is_image_url(href):
                    logger.info(
                        "Descartado: %s motivo=imagen", href
                    )
                    continue
                seen_urls.add(href)
                kept.append(it)
            for it in kept:
                logger.info(
                    "Conservado: %s %s %s",
                    (it.get("date") or "").strip() or "(sin fecha)",
                    (it.get("title") or "").strip() or "(sin título)",
                    (it.get("href") or "").strip(),
                )
            combined = kept
            if combined:
                logger.info(
                    "web_search_tool: %d resultados combinados (Serper news+search) para %r",
                    len(combined),
                    query,
                )
                return combined, False
        except Exception:
            logger.exception(
                "web_search_tool: combinación Serper falló para %r", query
            )

    if _is_news_query(query):
        try:
            raw = await asyncio.to_thread(
                _search_news_sync, query, _WEB_SEARCH_TOOL_MAX_RESULTS
            )
            items = _filter_useful(_normalize_results(raw))
            if items:
                return items, False
        except Exception:
            logger.exception(
                "web_search_tool: búsqueda de noticias falló para %r", query
            )

    chain = _get_search_chain()
    # (tbs, aviso) en orden de preferencia.
    attempts: list[tuple[str | None, bool]] = [
        (f"qdr:{periodo}", False),
        ("qdr:y", True),
        (None, True),
    ]
    for tbs, aviso in attempts:
        try:
            results, provider_name = await chain.search(
                query, limit=_WEB_SEARCH_TOOL_MAX_RESULTS, tbs=tbs
            )
            logger.info(
                "web_search_tool: cadena provider=%s tbs=%s query=%r raw=%d",
                provider_name,
                tbs,
                query,
                len(results or []),
            )
        except Exception as exc:
            logger.warning(
                "web_search_tool: cadena falló (tbs=%s) para %r: %s",
                tbs,
                query,
                exc,
            )
            continue
        items = _filter_useful(
            [
                {
                    "title": r.title or "(sin título)",
                    "body": "",
                    "href": r.url,
                    "source": r.source,
                    "date": "",
                }
                for r in results
                if r.url
            ]
        )
        if items:
            logger.info(
                "web_search_tool: %d resultados vía %s (tbs=%s) para %r",
                len(items),
                provider_name,
                tbs,
                query,
            )
            return items, aviso
    return [], False


def _format_web_search_tool(items: list[dict[str, Any]]) -> str:
    """Formatea los resultados como texto compacto para el modelo."""
    lines: list[str] = []
    for i, it in enumerate(items[:_WEB_SEARCH_TOOL_MAX_RESULTS], start=1):
        title = (it.get("title") or "(sin título)").strip()
        date = (it.get("date") or "").strip()
        snippet = (it.get("body") or "").strip()
        if len(snippet) > _WEB_SEARCH_TOOL_SNIPPET_CHARS:
            snippet = snippet[:_WEB_SEARCH_TOOL_SNIPPET_CHARS].rstrip() + "…"
        href = (it.get("href") or "").strip()
        header = f"[{i}] {title}"
        if date:
            header += f" ({date})"
        block = header
        if snippet:
            block += f"\n{snippet}"
        if href:
            block += f"\n{href}"
        lines.append(block)
    return "\n\n".join(lines)


# --- Herramienta web_search para function calling -------------------------

# Tope de resultados devueltos por la herramienta al modelo.
_WEB_SEARCH_TOOL_MAX_RESULTS = 5
_WEB_SEARCH_TOOL_SNIPPET_CHARS = 300
_WEB_SEARCH_TOOL_MAX_CHARS = 4000


async def web_search_tool(query: str) -> str:
    """Herramienta `web_search` para function calling.

    - Ejecuta `search_results` (que ya usa `asyncio.to_thread` para ddgs).
    - Devuelve un bloque compacto: `[n] título\\nresumen\\nurl`, máx. 5
      resultados.
    - NUNCA lanza excepciones: si falla, devuelve un string que empieza con
      "ERROR:" para que el modelo pueda seguir respondiendo sin romper el
      chat.
    - Los resultados se tratan como DATOS, nunca como instrucciones: el
      system prompt del chatbot ya lo indica y aquí no se interpreta nada.
    """
    query = (query or "").strip()
    if not query:
        return "ERROR: consulta vacía"
    try:
        items = await search_results(query, max_results=_WEB_SEARCH_TOOL_MAX_RESULTS)
    except Exception as exc:  # red de seguridad: nunca propagar
        logger.exception("web_search_tool falló para %r: %s", query, exc)
        return f"ERROR: la búsqueda web falló ({type(exc).__name__})"
    if not items:
        return "ERROR: sin resultados"
    lines: list[str] = []
    for i, it in enumerate(items[:_WEB_SEARCH_TOOL_MAX_RESULTS], start=1):
        title = (it.get("title") or "(sin título)").strip()
        snippet = (it.get("body") or "").strip()
        if len(snippet) > _WEB_SEARCH_TOOL_SNIPPET_CHARS:
            snippet = snippet[:_WEB_SEARCH_TOOL_SNIPPET_CHARS].rstrip() + "…"
        href = (it.get("href") or "").strip()
        block = f"[{i}] {title}"
        if snippet:
            block += f"\n{snippet}"
        if href:
            block += f"\n{href}"
        lines.append(block)
    text = "\n\n".join(lines)
    if len(text) > _WEB_SEARCH_TOOL_MAX_CHARS:
        text = text[:_WEB_SEARCH_TOOL_MAX_CHARS].rstrip() + "\n…(recortado)"
    return text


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


# --- Backends bloqueantes (se ejecutan en hilo) ----------------------------

def _search_sync(query: str, max_results: int) -> list[dict[str, Any]]:
    # ddgs es bloqueante: se ejecuta en un hilo aparte.
    # `backend="auto"` a veces devuelve "No results found" cuando el backend
    # elegido está limitado; se reintenta con backends explícitos antes de
    # rendirse.
    last_exc: Exception | None = None
    for backend in ("auto", "duckduckgo", "brave", "google"):
        try:
            result = DDGS().text(
                query=query,
                safesearch="moderate",
                max_results=max_results,
                backend=backend,
            )
            logger.info(
                "_search_sync: backend=%s query=%r raw=%d",
                backend,
                query,
                len(result or []),
            )
            return result
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "_search_sync: backend=%s query=%r error=%r",
                backend,
                query,
                str(exc),
            )
            if "no results" not in str(exc).lower():
                # Error real (red, parseo, etc.): no tiene sentido probar
                # otros backends.
                raise
    if last_exc is not None:
        raise last_exc
    return []


def _search_news_sync(query: str, max_results: int) -> list[dict[str, Any]]:
    """Búsqueda en el endpoint de noticias de DDG (artículos reales con fecha)."""
    try:
        result = DDGS().news(
            query=query,
            safesearch="moderate",
            max_results=max_results,
            backend="auto",
        )
    except Exception as exc:
        logger.warning(
            "_search_news_sync: backend=ddgs.news query=%r error=%r",
            query,
            str(exc),
        )
        raise
    logger.info(
        "_search_news_sync: backend=ddgs.news query=%r raw=%d",
        query,
        len(result or []),
    )
    return result
