"""Herramienta `web_search` para function calling."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from ai.web_search.ddg import (
    _filter_useful,
    _is_image_url,
    _normalize_results,
    _search_news_sync,
    _search_sync,
)
from ai.web_search.detect import _is_news_query
from ai.web_search.serper import (
    _COMBINED_MAX_RESULTS,
    _SERPER_NEWS_URL,
    _SERPER_SEARCH_URL,
    _combine_serper_results,
    _normalize_serper_news,
    _normalize_serper_search,
    _serper_post,
)
from config import settings

logger = logging.getLogger(__name__)

# Tope del texto devuelto por la herramienta web_search al modelo.
_WEB_SEARCH_TOOL_MAX_CHARS = 6000
_WEB_SEARCH_TOOL_MAX_RESULTS = 5
_WEB_SEARCH_TOOL_SNIPPET_CHARS = 400

# Periodos válidos para `tbs=qdr:<periodo>` (día/semana/mes/año).
_VALID_PERIODOS = ("d", "w", "m", "y")
_DEFAULT_PERIODO = "m"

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
    periodo: str = _DEFAULT_PERIODO,
    lang: str = "es",
    mexico: bool = False,
) -> str:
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
        items, aviso = await fn(query, periodo, **kwargs)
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
    query: str,
    periodo: str,
    lang: str = "es",
    mexico: bool = False,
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
    # 1) Serper: siempre /search; además /news si la consulta es de noticias.
    if settings.serper_api_key:
        try:
            tbs = f"qdr:{periodo}"
            gl, hl = _detect_gl_hl(query)
            if mexico:
                gl = "mx"
            if lang == "es":
                hl = "es"
            is_news = _is_news_query(query)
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
                    "web_search_tool: %d resultados combinados (Serper) para %r",
                    len(combined),
                    query,
                )
                return combined, False
        except Exception:
            logger.exception(
                "web_search_tool: Serper falló para %r", query
            )

    # 2) Respaldo: DDG texto (news si es de noticias, si no text).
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

    try:
        raw = await asyncio.to_thread(
            _search_sync, query, _WEB_SEARCH_TOOL_MAX_RESULTS
        )
        items = _filter_useful(_normalize_results(raw))
        if items:
            return items, False
    except Exception:
        logger.exception(
            "web_search_tool: búsqueda de texto DDG falló para %r", query
        )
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
