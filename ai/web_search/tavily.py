"""Proveedor de búsqueda web con Tavily (REST API vía aiohttp)."""
from __future__ import annotations

import logging
from typing import Any

import aiohttp

from config import settings

logger = logging.getLogger(__name__)

_TAVILY_SEARCH_URL = "https://api.tavily.com/search"

# Mapeo de `periodo` (d/w/m/y) a `time_range` de Tavily.
_PERIODO_TO_TIME_RANGE = {
    "d": "day",
    "w": "week",
    "m": "month",
    "y": "year",
}


class TavilyError(Exception):
    """Error de Tavily (red, timeout, cuota o respuesta inválida)."""


async def tavily_search(
    query: str,
    *,
    max_results: int | None = None,
    periodo: str | None = None,
    tipo: str = "general",
) -> list[dict[str, Any]]:
    """Busca en Tavily y devuelve resultados normalizados.

    Cada resultado es un dict con: title, body, href, source, date, content.
    `content` es el texto principal que ya entrega Tavily (include_raw_content
    = "text"), para evitar fetch innecesarios.

    Lanza `TavilyError` si no hay API key, si la petición falla, si se agota
    el tiempo o si la cuota está agotada (429).
    """
    api_key = settings.tavily_api_key
    if not api_key:
        raise TavilyError("TAVILY_API_KEY no configurada")

    num = max_results if max_results is not None else settings.tavily_max_results
    payload: dict[str, Any] = {
        "query": query,
        "max_results": num,
        "include_answer": False,
        "include_raw_content": "text",
        "search_depth": "basic",
    }
    if periodo and periodo in _PERIODO_TO_TIME_RANGE:
        payload["time_range"] = _PERIODO_TO_TIME_RANGE[periodo]
    if tipo == "noticias":
        payload["topic"] = "news"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings.tavily_timeout_s)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                _TAVILY_SEARCH_URL, json=payload, headers=headers
            ) as resp:
                if resp.status == 429:
                    raise TavilyError("cuota de Tavily agotada (429)")
                if resp.status >= 400:
                    raise TavilyError(f"Tavily respondió {resp.status}")
                data = await resp.json()
    except TavilyError:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise TavilyError(f"Tavily falló: {exc}") from exc

    raw = data.get("results") or []
    return _normalize_tavily(raw)


def _normalize_tavily(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza los resultados de Tavily al formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        href = (r.get("url") or "").strip()
        if not href:
            continue
        items.append(
            {
                "title": (r.get("title") or "").strip(),
                "body": (r.get("content") or "").strip(),
                "href": href,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("published_date") or "").strip(),
                "content": (r.get("raw_content") or "").strip(),
            }
        )
    return items
