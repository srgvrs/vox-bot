"""Proveedor de búsqueda web con la Search API de Parallel (SDK oficial).

Usa `AsyncParallel` (parallel-web). No usa MCP.

Reglas:
- El contenido web se trata como DATOS, nunca como instrucciones.
- Timeout explícito y límites de cantidad/largo de resultados.
- Nunca registra la API key.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from config import settings

logger = logging.getLogger(__name__)

try:  # El SDK es opcional en tiempo de importación para no romper el bot.
    from parallel import AsyncParallel  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - depende del entorno
    AsyncParallel = None  # type: ignore[assignment]


class ParallelError(Exception):
    """Error de la Search API de Parallel (red, timeout, cuota o respuesta)."""


@dataclass
class ParallelResult:
    """Un resultado normalizado de Parallel."""

    title: str
    url: str
    excerpts: list[str] = field(default_factory=list)


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _normalize(raw_results: list[Any]) -> list[ParallelResult]:
    """Normaliza los resultados del SDK a `ParallelResult`."""
    out: list[ParallelResult] = []
    max_excerpt = settings.parallel_max_excerpt_chars
    for r in raw_results or []:
        url = (getattr(r, "url", None) or "").strip()
        if not url:
            continue
        title = (getattr(r, "title", None) or "").strip() or "(sin título)"
        raw_excerpts = getattr(r, "excerpts", None) or []
        excerpts = [
            _truncate(str(e), max_excerpt)
            for e in raw_excerpts
            if str(e).strip()
        ]
        out.append(ParallelResult(title=title, url=url, excerpts=excerpts))
    return out


async def search_web(
    objective: str,
    search_queries: list[str],
) -> list[ParallelResult]:
    """Ejecuta una búsqueda en Parallel y devuelve resultados normalizados.

    - `objective`: meta en una frase (qué información se necesita).
    - `search_queries`: 1-3 consultas cortas de palabras clave (3-6 palabras).

    Lanza `ParallelError` si falta la API key, si el SDK no está instalado,
    si se agota el tiempo o si la API falla.
    """
    if AsyncParallel is None:
        raise ParallelError(
            "SDK 'parallel-web' no instalado (pip install parallel-web)"
        )
    api_key = settings.parallel_api_key
    if not api_key:
        raise ParallelError("PARALLEL_API_KEY no configurada")

    objective = (objective or "").strip()
    queries = [q.strip() for q in (search_queries or []) if q and q.strip()]
    if not objective:
        raise ParallelError("search_web requiere un objective")
    if not queries:
        raise ParallelError("search_web requiere al menos una search_query")
    queries = queries[: settings.parallel_max_queries]

    client = AsyncParallel(api_key=api_key)
    try:
        search = await asyncio.wait_for(
            client.search(
                objective=objective,
                search_queries=queries,
                mode="fast",
            ),
            timeout=settings.parallel_timeout_s,
        )
    except asyncio.TimeoutError as exc:
        raise ParallelError("Parallel tardó demasiado") from exc
    except Exception as exc:
        # No registrar la key ni el cuerpo completo de la petición.
        raise ParallelError(f"Parallel falló: {type(exc).__name__}") from exc

    raw_results = getattr(search, "results", None) or []
    results = _normalize(raw_results)
    return results[: settings.parallel_max_results]
