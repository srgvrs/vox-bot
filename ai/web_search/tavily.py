"""Proveedor de búsqueda web con Tavily (REST API vía aiohttp)."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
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


class TavilyRateLimitError(TavilyError):
    """Tavily respondió 429 (cuota agotada)."""


class TavilyAuthError(TavilyError):
    """Tavily respondió 401/403 (API key inválida o sin permisos)."""


_TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
_TAVILY_CRAWL_URL = "https://api.tavily.com/crawl"
_TAVILY_RESEARCH_URL = "https://api.tavily.com/research"

# Reintentos ante 429/5xx: backoff corto (1 s, 2 s).
_TAVILY_MAX_RETRIES = 2
_TAVILY_BACKOFF_S = (1.0, 2.0)


async def _post_tavily(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """POST a un endpoint de Tavily con reintentos y backoff corto.

    - 401/403 -> TavilyAuthError (no reintenta).
    - 429 -> TavilyRateLimitError (no reintenta; el llamador decide).
    - 5xx / red / timeout -> reintenta hasta `_TAVILY_MAX_RETRIES` veces.
    - 4xx distinto -> TavilyError (no reintenta).
    """
    api_key = settings.tavily_api_key
    if not api_key:
        raise TavilyError("TAVILY_API_KEY no configurada")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(
        total=timeout_s if timeout_s is not None else settings.tavily_timeout_s
    )
    last_exc: Exception | None = None
    for attempt in range(_TAVILY_MAX_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload, headers=headers) as resp:
                    if resp.status in (401, 403):
                        raise TavilyAuthError(f"Tavily respondió {resp.status}")
                    if resp.status == 429:
                        raise TavilyRateLimitError("cuota de Tavily agotada (429)")
                    if resp.status >= 500:
                        raise TavilyError(f"Tavily respondió {resp.status}")
                    if resp.status >= 400:
                        body = await resp.text()
                        raise TavilyError(
                            f"Tavily respondió {resp.status}: {body[:200]}"
                        )
                    return await resp.json()
        except (TavilyAuthError, TavilyRateLimitError):
            raise
        except TavilyError as exc:
            # 4xx no reintentable.
            if "respondió 4" in str(exc):
                raise
            last_exc = exc
        except (aiohttp.ClientError, TimeoutError) as exc:
            last_exc = exc
        if attempt < _TAVILY_MAX_RETRIES:
            await asyncio.sleep(_TAVILY_BACKOFF_S[attempt])
    raise TavilyError(f"Tavily falló tras reintentos: {last_exc}")


async def tavily_extract(
    urls: list[str],
    *,
    extract_depth: str | None = None,
) -> dict[str, Any]:
    """Extrae contenido limpio de una o varias URLs.

    Devuelve el JSON crudo de Tavily: {"results": [...], "failed_results": [...],
    "usage": {...}}. Cada resultado trae `url`, `raw_content` y `title`.
    """
    if not urls:
        raise TavilyError("tavily_extract requiere al menos una URL")
    depth = extract_depth or settings.tavily_extract_depth
    payload: dict[str, Any] = {
        "urls": list(urls),
        "extract_depth": depth,
        "include_usage": True,
    }
    return await _post_tavily(_TAVILY_EXTRACT_URL, payload)


async def tavily_crawl(
    url: str,
    *,
    limit: int | None = None,
    max_depth: int | None = None,
) -> dict[str, Any]:
    """Rastrea un sitio desde `url` y devuelve el JSON crudo de Tavily.

    `limit` es el número máximo de páginas; `max_depth` la profundidad.
    """
    if not url:
        raise TavilyError("tavily_crawl requiere una URL")
    payload: dict[str, Any] = {
        "url": url,
        "limit": limit if limit is not None else settings.tavily_crawl_limit,
        "max_depth": (
            max_depth if max_depth is not None else settings.tavily_crawl_max_depth
        ),
        "extract_depth": settings.tavily_extract_depth,
        "include_usage": True,
    }
    return await _post_tavily(_TAVILY_CRAWL_URL, payload)


async def _parse_research_sse(
    resp: aiohttp.ClientResponse,
) -> AsyncIterator[dict[str, Any]]:
    """Parsea el stream SSE de Tavily research.

    Aísla el formato del stream en un solo sitio: si Tavily cambia el
    formato, se arregla aquí. Cada evento `data: {...}` se decodifica como
    JSON y se devuelve tal cual. `data: [DONE]` termina el stream.
    """
    async for raw_line in resp.content:
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            break
        try:
            yield json.loads(data)
        except ValueError:
            # Línea no JSON: se ignora (puede ser un comentario SSE).
            continue


async def tavily_research(
    query: str,
    *,
    model: str | None = None,
    stream: bool = False,
) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
    """Investigación profunda multi-paso.

    - `stream=False` (default): devuelve el JSON completo de Tavily.
    - `stream=True`: devuelve un async iterator de chunks (dicts ya
      decodificados). El llamador debe consumirlo con `async for`.

    El streaming real solo se usa en el comando `/tavily investigar`; en el
    tool loop siempre se llama con `stream=False`.
    """
    if not query:
        raise TavilyError("tavily_research requiere una consulta")
    api_key = settings.tavily_api_key
    if not api_key:
        raise TavilyError("TAVILY_API_KEY no configurada")
    payload: dict[str, Any] = {
        "input": query,
        "model": model or settings.tavily_research_model,
        "stream": stream,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=settings.tavily_research_timeout_s)
    if not stream:
        return await _post_tavily(
            _TAVILY_RESEARCH_URL,
            payload,
            timeout_s=settings.tavily_research_timeout_s,
        )
    # Streaming: se abre la sesión y se devuelve el iterator. La sesión se
    # cierra cuando el iterator se agota (finally dentro del generador).
    session = aiohttp.ClientSession(timeout=timeout)
    try:
        resp = await session.post(
            _TAVILY_RESEARCH_URL, json=payload, headers=headers
        )
    except Exception:
        await session.close()
        raise
    if resp.status in (401, 403):
        resp.release()
        await session.close()
        raise TavilyAuthError(f"Tavily respondió {resp.status}")
    if resp.status == 429:
        resp.release()
        await session.close()
        raise TavilyRateLimitError("cuota de Tavily agotada (429)")
    if resp.status >= 400:
        body = await resp.text()
        resp.release()
        await session.close()
        raise TavilyError(f"Tavily respondió {resp.status}: {body[:200]}")

    async def _gen() -> AsyncIterator[dict[str, Any]]:
        try:
            async for chunk in _parse_research_sse(resp):
                yield chunk
        finally:
            resp.release()
            await session.close()

    return _gen()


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
    data = await _post_tavily(_TAVILY_SEARCH_URL, payload)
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
