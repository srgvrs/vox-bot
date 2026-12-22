"""Búsqueda web con DuckDuckGo (ddgs) y extracción de texto de páginas.

Paquete dividido en submódulos:
- `detect`: heurísticas de detección y fechas.
- `ddg`: búsqueda con ddgs y helpers de contexto.
- `fetch`: descarga y extracción de texto de páginas.
- `serper`: endpoints de Serper y normalización/combinación.
- `tool`: herramienta `web_search` para function calling.

Este `__init__` reexporta la API pública para mantener compatibilidad con
los imports existentes (`from ai.web_search import ...`).
"""
from __future__ import annotations

from ai.web_search.ddg import (
    buscar_web,
    search_context,
    search_results,
)
from ai.web_search.detect import (
    current_date_es,
    current_year,
    needs_web_search,
)
from ai.web_search.fetch import fetch_page_text
from ai.web_search.tavily import (
    TavilyAuthError,
    TavilyError,
    TavilyRateLimitError,
    tavily_crawl,
    tavily_extract,
    tavily_research,
    tavily_search,
)
from ai.web_search.tool import _web_search_tool_results, web_search_tool

__all__ = [
    "TavilyAuthError",
    "TavilyError",
    "TavilyRateLimitError",
    "buscar_web",
    "current_date_es",
    "current_year",
    "fetch_page_text",
    "needs_web_search",
    "search_context",
    "search_results",
    "tavily_crawl",
    "tavily_extract",
    "tavily_research",
    "tavily_search",
    "web_search_tool",
]
