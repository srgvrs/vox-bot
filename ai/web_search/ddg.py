"""Búsqueda web con DuckDuckGo (ddgs) y helpers de contexto."""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlparse

from ddgs import DDGS

from ai.web_search.detect import (
    _is_news_query,
    current_date_es,
    current_year,
)
from ai.web_search.fetch import _url_specificity, fetch_page_text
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

# --- Configuración interna -------------------------------------------------

_MAX_RESULTS = 8

# Dominios de imágenes que no aportan texto útil al modelo.
_IMAGE_DOMAINS = (
    "i.redd.it",
    "preview.redd.it",
    "i.ytimg.com",
    "pinimg.com",
)
_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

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

# Caché de resultados de búsqueda (por consulta normalizada).
_results_cache: TTLCache[list[dict[str, Any]]] = TTLCache(ttl_seconds=300)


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


async def search_results(
    query: str,
    max_results: int = _MAX_RESULTS,
    lang: str = "es",
    mexico: bool = False,
) -> list[dict[str, Any]]:
    """Busca en la web y devuelve una lista de resultados normalizados.

    Cada resultado es un dict con: title, body, href, source, date.
    Usa caché TTL por consulta normalizada.
    Para consultas de noticias usa el endpoint news de DDG (artículos reales
    con fuente y fecha); si falla, cae al endpoint web normal.
    `lang` y `mexico` se usan para ajustar `gl`/`hl` en Serper.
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


def _clean_title(title: str) -> str:
    """Se queda con la primera línea no vacía del título.

    Algunos resultados traen varios títulos pegados separados por saltos de
    línea; solo el primero corresponde al enlace.
    """
    if not title:
        return ""
    for line in title.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _normalize_results(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza los resultados de ddgs a un formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        href = (r.get("href") or r.get("url") or "").strip()
        if not href:
            continue
        items.append(
            {
                "title": _clean_title(r.get("title") or ""),
                "body": (r.get("body") or r.get("snippet") or "").strip(),
                "href": href,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


async def buscar_web(
    q: str,
    n: int = 4,
    lang: str = "es",
    mexico: bool = False,
) -> str:
    """Busca en la web y devuelve un texto plano con título, snippet y URL.

    - Usa `ddgs` (síncrono) vía `asyncio.to_thread` a través de `search_results`.
    - Cada snippet se recorta a 500 caracteres.
    - `lang` y `mexico` se propagan a `search_results` para ajustar
      `gl`/`hl` en Serper y el idioma de la query.
    - Devuelve "" si no hay resultados o si la búsqueda falla.
    """
    try:
        items = await search_results(
            q, max_results=n, lang=lang, mexico=mexico
        )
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
