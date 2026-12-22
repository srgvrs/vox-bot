"""Herramienta `web_search` para function calling."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from urllib.parse import parse_qs, urlparse

import aiohttp

from ai.web_search.ddg import (
    _filter_useful,
    _is_image_url,
    _normalize_results,
    _search_news_sync,
    _search_sync,
)
from ai.web_search.detect import _is_news_query
from ai.web_search.fetch import fetch_page_text
from ai.web_search.serper import (
    _COMBINED_MAX_RESULTS,
    _SERPER_NEWS_URL,
    _SERPER_SEARCH_URL,
    _combine_serper_results,
    _normalize_serper_news,
    _normalize_serper_search,
    _serper_post,
)
from ai.web_search.tavily import TavilyError, tavily_search
from config import settings

logger = logging.getLogger(__name__)

# Tope del texto devuelto por la herramienta web_search al modelo.
_WEB_SEARCH_TOOL_MAX_CHARS = 6000
_WEB_SEARCH_TOOL_MAX_RESULTS = 5
_WEB_SEARCH_TOOL_SNIPPET_CHARS = 400

# Periodos válidos para `tbs=qdr:<periodo>` (día/semana/mes/año).
_VALID_PERIODOS = ("d", "w", "m", "y")

# Tipos válidos para el parámetro `tipo`.
_VALID_TIPOS = ("noticias", "general")
_DEFAULT_TIPO = "general"

# Máximo de resultados a los que se les hace fetch de la página.
_FETCH_TOP_N = 2
_FETCH_MAX_CHARS = 1200

# Umbral mínimo de texto limpio para considerar un resultado "útil".
_USEFUL_MIN_CHARS = 80

# Dominios de redes sociales: se omiten en el fetch y se ordenan al final.
_SOCIAL_DOMAINS = (
    "facebook.com",
    "fb.com",
    "instagram.com",
    "youtube.com",
    "youtu.be",
)

# Aviso que se antepone al resultado cuando se tuvo que relajar el filtro.
_AVISO_DATOS_ANTIGUOS = (
    "AVISO: no se encontraron resultados recientes para el periodo pedido; "
    "los datos siguientes pueden ser antiguos o no estar filtrados por fecha."
)

# Palabras que indican que la consulta es sobre México.
_MEXICO_KEYWORDS = (
    "méxico",
    "mexico",
    "cdmx",
    "monterrey",
    "guadalajara",
    "puebla",
    "tijuana",
    "mérida",
    "merida",
    "querétaro",
    "queretaro",
    "mexicano",
    "mexicana",
    "mexicanos",
    "mexicanas",
)

# Palabras comunes en español para detectar el idioma de la consulta.
_SPANISH_HINTS = (
    " el ",
    " la ",
    " los ",
    " las ",
    " de ",
    " que ",
    " qué ",
    " cómo ",
    " como ",
    " cuál ",
    " cual ",
    " cuándo ",
    " cuando ",
    " dónde ",
    " donde ",
    " por ",
    " para ",
    " con ",
    " una ",
    " uno ",
    " es ",
    " son ",
    " está ",
    " esta ",
    " hoy ",
    " ayer ",
    " noticias ",
    " última ",
    " ultima ",
    " precio ",
    " clima ",
    " resultado ",
)


def _is_social_url(url: str) -> bool:
    """True si la URL pertenece a una red social (Facebook, Instagram, YouTube)."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in _SOCIAL_DOMAINS)


def _is_google_goto(url: str) -> bool:
    """True si la URL es un redirector google.com/goto (o similar)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not (host == "google.com" or host.endswith(".google.com")):
        return False
    return (parsed.path or "").startswith("/goto")


async def _resolve_google_goto(url: str) -> str | None:
    """Intenta resolver un enlace google.com/goto a su URL real.

    Primero mira el parámetro `url`/`q`/`u` de la query. Si no está, hace
    una petición sin seguir redirecciones y lee el header `Location`.
    Devuelve la URL destino si se puede resolver; None si falla.
    """
    try:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        for key in ("url", "q", "u"):
            values = qs.get(key)
            if values and values[0].startswith(("http://", "https://")):
                return values[0]
    except ValueError:
        pass
    # Fallback: leer el header Location sin seguir la redirección.
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, allow_redirects=False) as resp:
                location = resp.headers.get("Location")
                if location and location.startswith(("http://", "https://")):
                    if not _is_google_goto(location):
                        return location
    except Exception:
        return None
    return None


def _detect_gl_hl(query: str) -> tuple[str, str]:
    """Devuelve `(gl, hl)` para Serper según la consulta.

    - `gl="mx"` y `hl="es"` si la consulta menciona México o parece estar en
      español.
    - En caso contrario, `gl="us"` y `hl="en"`.
    """
    lowered = f" {query.lower()} "
    if any(kw in lowered for kw in _MEXICO_KEYWORDS):
        return "mx", "es"
    if any(hint in lowered for hint in _SPANISH_HINTS):
        return "mx", "es"
    return "us", "en"


async def web_search_tool(
    query: str,
    periodo: str | None = None,
    tipo: str = _DEFAULT_TIPO,
    lang: str = "es",
    mexico: bool = False,
) -> str:
    """Herramienta `web_search` para function calling.

    - `periodo` (d/w/m/y) es opcional: solo se usa si el usuario pide
      información reciente. Si es None, no se aplica filtro de fecha.
    - `tipo` ("noticias" o "general") lo decide el modelo. Solo "noticias"
      consulta el endpoint /news de Serper.
    - Filtra resultados que sean imágenes (dominios de imágenes o extensiones
      .png/.jpg/.jpeg/.gif/.webp).
    - Hace fetch del texto de las 2 mejores páginas (máx. 1200 caracteres
      cada una), omitiendo Facebook, Instagram y YouTube. Si falla, usa el
      snippet.
    - Ordena las redes sociales al final, salvo que no haya otra fuente.
    - Resuelve o descarta enlaces google.com/goto.
    - Devuelve un texto compacto: máx. 5 resultados con título, fecha (si
      existe), snippet/extracto y URL. Tope ~6000 caracteres.
    - NUNCA lanza excepciones. Si todo falla o no hay resultados, devuelve un
      string que empieza con "ERROR:" describiendo el fallo. El error real se
      registra en el log con timestamp.
    """
    query = (query or "").strip()
    if not query:
        return "ERROR: consulta vacía"

    if periodo is not None:
        periodo = periodo.strip().lower()
        if periodo not in _VALID_PERIODOS:
            periodo = None

    tipo = (tipo or _DEFAULT_TIPO).strip().lower()
    if tipo not in _VALID_TIPOS:
        tipo = _DEFAULT_TIPO

    logger.info(
        "web_search_tool: inicio query=%r periodo=%r tipo=%r serper_key=%s",
        query,
        periodo,
        tipo,
        bool(settings.serper_api_key),
    )
    try:
        # Resolver vía el paquete para que los monkeypatches sobre
        # `ai.web_search._web_search_tool_results` surtan efecto.
        import inspect

        import ai.web_search as _pkg

        fn = _pkg._web_search_tool_results
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {}
        if "lang" in params:
            kwargs["lang"] = lang
        if "mexico" in params:
            kwargs["mexico"] = mexico
        if "tipo" in params:
            kwargs["tipo"] = tipo
        # Tope total: Tavily + Serper + fetch no deben acumularse sin límite.
        items, aviso = await asyncio.wait_for(
            fn(query, periodo, **kwargs),
            timeout=settings.web_search_total_timeout_s,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "web_search_tool: timeout total (%ss) para %r",
            settings.web_search_total_timeout_s,
            query,
        )
        return "ERROR: la búsqueda web tardó demasiado"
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
            "web_search_tool sin resultados para %r (periodo=%s tipo=%s)",
            query,
            periodo,
            tipo,
        )
        return "ERROR: Serper y DDG no devolvieron resultados"

    items = await _enrich_and_order(items, query)

    text = _format_web_search_tool(items)
    if aviso:
        text = f"{aviso}\n\n{text}"
    if len(text) > _WEB_SEARCH_TOOL_MAX_CHARS:
        text = text[:_WEB_SEARCH_TOOL_MAX_CHARS].rstrip() + "\n…(recortado)"
    return text


def _rank_by_query(
    items: list[dict[str, Any]], query: str
) -> list[dict[str, Any]]:
    """Ordena resultados por coincidencia con las palabras de la consulta.

    Puntúa título + snippet + URL; las palabras más largas pesan más.
    """
    words = [
        w for w in re.findall(r"\w+", query.lower()) if len(w) >= 3
    ]
    if not words:
        return list(items)

    def score(it: dict[str, Any]) -> int:
        haystack = " ".join(
            str(it.get(k) or "") for k in ("title", "body", "excerpt", "href")
        ).lower()
        return sum(len(w) for w in words if w in haystack)

    return sorted(items, key=score, reverse=True)


async def _enrich_and_order(
    items: list[dict[str, Any]], query: str = ""
) -> list[dict[str, Any]]:
    """Resuelve enlaces google.com/goto, hace fetch de los 2 mejores
    resultados y ordena las redes sociales al final."""
    # 1) Resolver enlaces google.com/goto. Si no se puede resolver, se
    # conserva el resultado con título y snippet pero sin URL.
    resolved: list[dict[str, Any]] = []
    for it in items:
        href = (it.get("href") or "").strip()
        if not href:
            continue
        if _is_google_goto(href):
            real = await _resolve_google_goto(href)
            if not real:
                logger.info(
                    "google_goto sin resolver, se conserva sin URL: %s", href
                )
                it = {**it, "href": ""}
            else:
                it = {**it, "href": real}
        resolved.append(it)

    # 2) Ordenar: no-sociales primero, sociales al final.
    non_social = [it for it in resolved if not _is_social_url(it["href"])]
    social = [it for it in resolved if _is_social_url(it["href"])]
    ordered = non_social + social

    # 3) Fetch de los 2 mejores resultados no sociales, ordenados por
    # coincidencia con las palabras de la consulta. Se omite el fetch si el
    # proveedor ya entregó contenido (p. ej. Tavily con include_raw_content).
    fetch_targets = [
        it
        for it in ordered
        if it["href"]
        and not _is_social_url(it["href"])
        and not (it.get("content") or "").strip()
    ]
    fetch_targets = _rank_by_query(fetch_targets, query)[:_FETCH_TOP_N]
    if fetch_targets:
        results = await asyncio.gather(
            *(
                fetch_page_text(
                    it["href"], query=query, max_chars=_FETCH_MAX_CHARS
                )
                for it in fetch_targets
            ),
            return_exceptions=True,
        )
        for it, res in zip(fetch_targets, results):
            if isinstance(res, str) and res:
                it["excerpt"] = res[:_FETCH_MAX_CHARS].strip()
    # Si el proveedor ya entregó contenido (Tavily), usarlo como excerpt.
    for it in ordered:
        if not (it.get("excerpt") or "").strip():
            content = (it.get("content") or "").strip()
            if content:
                it["excerpt"] = content[:_FETCH_MAX_CHARS].strip()
    return ordered


def _has_useful_content(items: list[dict[str, Any]]) -> bool:
    """True si al menos un resultado tiene contenido útil.

    "Útil" = href http(s), texto (content/body) de al menos
    `_USEFUL_MIN_CHARS` caracteres, y no es imagen ni solo red social.
    """
    for it in items:
        href = (it.get("href") or "").strip()
        if not href.startswith(("http://", "https://")):
            continue
        if _is_image_url(href) or _is_social_url(href):
            continue
        text = (it.get("content") or it.get("body") or "").strip()
        if len(text) >= _USEFUL_MIN_CHARS:
            return True
    return False


async def _web_search_tool_results(
    query: str,
    periodo: str | None,
    lang: str = "es",
    mexico: bool = False,
    tipo: str = _DEFAULT_TIPO,
) -> tuple[list[dict[str, Any]], bool]:
    """Obtiene resultados normalizados para la herramienta.

    Devuelve `(items, aviso)` donde `aviso` es True si se tuvo que relajar el
    filtro de fecha (los datos pueden ser antiguos).

    Orden de intentos:
    1. Tavily (proveedor principal).
    2. Serper /search (y /news si `tipo == "noticias"`).
    3. DDG news (si `tipo == "noticias"`).
    4. DDG text.
    """
    # 1) Tavily: proveedor principal.
    if settings.tavily_api_key:
        try:
            tavily_items = await tavily_search(
                query,
                max_results=settings.tavily_max_results,
                periodo=periodo,
                tipo=tipo,
            )
            tavily_items = [
                it
                for it in tavily_items
                if it.get("href") and not _is_image_url(it["href"])
            ]
            if _has_useful_content(tavily_items):
                logger.info(
                    "web_search_tool: proveedor=tavily query=%r items=%d",
                    query,
                    len(tavily_items),
                )
                return tavily_items, False
            logger.info(
                "web_search_tool: Tavily sin contenido útil para %r; "
                "se usa Serper como respaldo",
                query,
            )
        except TavilyError as exc:
            logger.info(
                "web_search_tool: Tavily falló para %r (%s); "
                "se usa Serper como respaldo",
                query,
                exc,
            )
        except Exception as exc:
            logger.warning(
                "web_search_tool: Tavily error inesperado para %r (%s); "
                "se usa Serper como respaldo",
                query,
                exc,
            )
    else:
        logger.info(
            "web_search_tool: TAVILY_API_KEY no configurada; "
            "se usa Serper como respaldo"
        )

    # 2) Serper: siempre /search; además /news si tipo == "noticias".
    if settings.serper_api_key:
        try:
            tbs = f"qdr:{periodo}" if periodo else None
            gl, hl = _detect_gl_hl(query)
            if mexico:
                gl = "mx"
            if lang == "es":
                hl = "es"
            is_news = tipo == "noticias"
            if is_news:
                news_raw, search_raw = await asyncio.gather(
                    _serper_post(
                        _SERPER_NEWS_URL, query, tbs, _COMBINED_MAX_RESULTS,
                        gl=gl, hl=hl,
                    ),
                    _serper_post(
                        _SERPER_SEARCH_URL, query, tbs, _COMBINED_MAX_RESULTS,
                        gl=gl, hl=hl,
                    ),
                    return_exceptions=True,
                )
            else:
                news_raw = []
                search_raw = await _serper_post(
                    _SERPER_SEARCH_URL, query, tbs, _COMBINED_MAX_RESULTS,
                    gl=gl, hl=hl,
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
                    "web_search_tool: proveedor=serper query=%r items=%d",
                    query,
                    len(combined),
                )
                return combined, False
        except Exception:
            logger.exception(
                "web_search_tool: Serper falló para %r", query
            )

    # 3) Respaldo: DDG texto (news si tipo == "noticias", si no text).
    if tipo == "noticias":
        try:
            raw = await asyncio.to_thread(
                _search_news_sync, query, _WEB_SEARCH_TOOL_MAX_RESULTS
            )
            items = _filter_useful(_normalize_results(raw))
            if items:
                logger.info(
                    "web_search_tool: proveedor=ddg.news query=%r items=%d",
                    query,
                    len(items),
                )
                return items, False
        except Exception:
            logger.exception(
                "web_search_tool: búsqueda de noticias falló para %r", query
            )

    try:
        raw = await asyncio.to_thread(
            _search_sync, query, _WEB_SEARCH_TOOL_MAX_RESULTS
        )
        items = _filter_useful(_normalize_results(raw))
        if items:
            logger.info(
                "web_search_tool: proveedor=ddg.text query=%r items=%d",
                query,
                len(items),
            )
            return items, False
    except Exception:
        logger.exception(
            "web_search_tool: búsqueda de texto DDG falló para %r", query
        )
    return [], False


def _clean_title(title: str) -> str:
    """Se queda con la primera línea no vacía del título."""
    if not title:
        return ""
    for line in title.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _format_web_search_tool(items: list[dict[str, Any]]) -> str:
    """Formatea los resultados como texto compacto para el modelo."""
    lines: list[str] = []
    for i, it in enumerate(items[:_WEB_SEARCH_TOOL_MAX_RESULTS], start=1):
        title = _clean_title(it.get("title") or "") or "(sin título)"
        date = (it.get("date") or "").strip()
        excerpt = (it.get("excerpt") or "").strip()
        snippet = excerpt or (it.get("body") or "").strip()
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
