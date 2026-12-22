"""Dispatcher unificado de búsqueda web: Parallel y Tavily.

- `SEARCH_PROVIDER` en .env: parallel | tavily | auto.
- En `auto`: intenta Parallel y, si falla o tarda demasiado, cae a Tavily.
- Devuelve siempre `SearchResult` con el proveedor que respondió de verdad.
- Registra en el log proveedor, consulta, tiempo, número de resultados y
  errores (incluido el motivo del cambio a Tavily).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from ai import estado
from ai.web_search.parallel import ParallelError
from ai.web_search.parallel import search_web as _parallel_search
from ai.web_search.tavily import TavilyError, tavily_search
from config import settings

logger = logging.getLogger(__name__)

_VALID_PROVIDERS = ("parallel", "tavily", "auto")
_ESTADO_KEY = "search_provider_override"


@dataclass
class SearchResult:
    """Resultado normalizado de búsqueda web."""

    title: str
    url: str
    excerpt: str
    provider: str  # "parallel" | "tavily"


def set_provider_override(provider: str | None) -> None:
    """Fija (o limpia) el proveedor para pruebas. Persiste en estado.json."""
    if provider is None:
        estado.guardar(_ESTADO_KEY, None)
        return
    p = provider.strip().lower()
    if p not in _VALID_PROVIDERS:
        raise ValueError(f"proveedor inválido: {provider!r}")
    estado.guardar(_ESTADO_KEY, p)


def get_effective_provider() -> str:
    """Proveedor efectivo: override de /buscador o el de .env."""
    override = estado.leer(_ESTADO_KEY, None)
    if isinstance(override, str) and override in _VALID_PROVIDERS:
        return override
    return settings.search_provider


def _from_parallel(raw: list) -> list[SearchResult]:
    out: list[SearchResult] = []
    for r in raw:
        excerpt = " ".join(r.excerpts).strip() if r.excerpts else ""
        out.append(
            SearchResult(
                title=r.title,
                url=r.url,
                excerpt=excerpt,
                provider="parallel",
            )
        )
    return out


def _from_tavily(raw: list[dict]) -> list[SearchResult]:
    out: list[SearchResult] = []
    for r in raw:
        out.append(
            SearchResult(
                title=(r.get("title") or "").strip() or "(sin título)",
                url=(r.get("href") or "").strip(),
                excerpt=(r.get("body") or "").strip(),
                provider="tavily",
            )
        )
    return out


def _tavily_query(objective: str, search_queries: list[str]) -> str:
    """Construye una consulta para Tavily a partir del objective y queries."""
    if search_queries:
        return search_queries[0]
    return objective


async def _run_parallel(
    objective: str, search_queries: list[str]
) -> list[SearchResult]:
    raw = await _parallel_search(objective, search_queries)
    return _from_parallel(raw)


async def _run_tavily(
    objective: str, search_queries: list[str]
) -> list[SearchResult]:
    query = _tavily_query(objective, search_queries)
    raw = await tavily_search(query)
    return _from_tavily(raw)


async def search_web(
    objective: str,
    search_queries: list[str],
) -> tuple[list[SearchResult], str]:
    """Ejecuta la búsqueda con el proveedor efectivo.

    Devuelve `(resultados, proveedor_usado)`. Lanza `ParallelError` o
    `TavilyError` si el proveedor explícito falla (sin fallback).
    """
    provider = get_effective_provider()
    start = time.monotonic()
    query_log = search_queries[0] if search_queries else objective

    if provider == "parallel":
        try:
            results = await _run_parallel(objective, search_queries)
        except ParallelError as exc:
            logger.warning(
                "Búsqueda web falló · proveedor=parallel · consulta=%r · "
                "tiempo=%.2fs · error=%s",
                query_log,
                time.monotonic() - start,
                exc,
            )
            raise
        logger.info(
            "Búsqueda web OK · proveedor=parallel · consulta=%r · "
            "tiempo=%.2fs · resultados=%d",
            query_log,
            time.monotonic() - start,
            len(results),
        )
        return results, "parallel"

    if provider == "tavily":
        try:
            results = await _run_tavily(objective, search_queries)
        except TavilyError as exc:
            logger.warning(
                "Búsqueda web falló · proveedor=tavily · consulta=%r · "
                "tiempo=%.2fs · error=%s",
                query_log,
                time.monotonic() - start,
                exc,
            )
            raise
        logger.info(
            "Búsqueda web OK · proveedor=tavily · consulta=%r · "
            "tiempo=%.2fs · resultados=%d",
            query_log,
            time.monotonic() - start,
            len(results),
        )
        return results, "tavily"

    # auto: Parallel primero, Tavily como respaldo.
    try:
        results = await _run_parallel(objective, search_queries)
        logger.info(
            "Búsqueda web OK · proveedor=parallel · consulta=%r · "
            "tiempo=%.2fs · resultados=%d",
            query_log,
            time.monotonic() - start,
            len(results),
        )
        return results, "parallel"
    except ParallelError as exc:
        reason = str(exc)
    except asyncio.TimeoutError:
        reason = "timeout"

    logger.warning(
        "Búsqueda web: cambio a Tavily · consulta=%r · motivo=%s",
        query_log,
        reason,
    )
    try:
        results = await _run_tavily(objective, search_queries)
    except TavilyError as exc:
        logger.warning(
            "Búsqueda web falló · proveedor=tavily · consulta=%r · "
            "tiempo=%.2fs · error=%s",
            query_log,
            time.monotonic() - start,
            exc,
        )
        raise
    logger.info(
        "Búsqueda web OK · proveedor=tavily · consulta=%r · "
        "tiempo=%.2fs · resultados=%d",
        query_log,
        time.monotonic() - start,
        len(results),
    )
    return results, "tavily"
