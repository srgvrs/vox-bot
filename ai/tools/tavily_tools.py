"""Tools de Tavily para function calling + executor.

- `TAVILY_TOOLS`: definiciones OpenAI-compatible para el modelo.
- `execute_tavily_tool`: despacha una tool_call a la función de Tavily
  correspondiente. Nunca lanza excepción hacia el loop: devuelve JSON
  serializado como string ({"error": "..."} si falla).
- `tavily_crawl` NO se expone como tool automática (es caro y el modelo
  lo usa de más). Solo se usa desde el comando `/tavily rastrear`.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ai.web_search.tavily import (
    TavilyAuthError,
    TavilyError,
    TavilyRateLimitError,
    tavily_extract,
    tavily_research,
    tavily_search,
)
from chatbot.discord_utils import _is_admin_id
from config import settings
from utils.ratelimit import DailyUserLimiter

logger = logging.getLogger(__name__)

# Limitadores por usuario/día (en memoria; se reinician al reiniciar el bot).
_search_limiter = DailyUserLimiter(settings.tavily_daily_search_limit)
_extract_limiter = DailyUserLimiter(settings.tavily_daily_extract_limit)
_research_limiter = DailyUserLimiter(settings.tavily_daily_research_limit)

# Contador global de créditos del día (aproximado: se conoce tras la llamada).
_global_credits_used: int = 0
_global_credits_date: str = ""


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _bump_global_credits(credits: int) -> None:
    global _global_credits_used, _global_credits_date
    today = _today()
    if _global_credits_date != today:
        _global_credits_used = 0
        _global_credits_date = today
    _global_credits_used += max(0, int(credits or 0))


def _global_credits_exceeded() -> bool:
    if settings.tavily_daily_global_credits <= 0:
        return False
    today = _today()
    if _global_credits_date != today:
        return False
    return _global_credits_used >= settings.tavily_daily_global_credits


TAVILY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "tavily_search",
            "description": (
                "Busca en la web y devuelve resultados con título, URL y "
                "extracto. Úsala cuando necesites información actual o "
                "verificar datos recientes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Consulta en lenguaje natural.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Número de resultados (1-10). Default 5.",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tavily_extract",
            "description": (
                "Extrae contenido limpio (texto/markdown) de URLs concretas. "
                "Úsala cuando ya tengas URLs y necesites leer su contenido."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Lista de URLs (1-20).",
                    },
                },
                "required": ["urls"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tavily_research",
            "description": (
                "Investigación profunda multi-paso. Devuelve informe con "
                "fuentes citadas. Úsala solo cuando el usuario pida "
                "explícitamente investigar a fondo, comparar fuentes o un "
                "informe detallado. Tarda 30-120 s y consume créditos."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Pregunta o tema a investigar.",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def _error_json(msg: str) -> str:
    return json.dumps({"error": msg}, ensure_ascii=False)


async def _run_search(args: dict[str, Any], user_id: int) -> str:
    if not await _search_limiter.check(user_id):
        return _error_json("límite diario de búsquedas alcanzado")
    if _global_credits_exceeded():
        return _error_json("límite global de créditos de Tavily alcanzado")
    query = str(args.get("query") or "").strip()
    if not query:
        return _error_json("falta 'query'")
    max_results = args.get("max_results")
    try:
        max_results_int = int(max_results) if max_results is not None else None
    except (TypeError, ValueError):
        max_results_int = None
    if max_results_int is not None:
        max_results_int = max(1, min(10, max_results_int))
    try:
        results = await tavily_search(query, max_results=max_results_int)
    except TavilyRateLimitError:
        return _error_json("cuota de Tavily agotada (429)")
    except TavilyAuthError:
        return _error_json("API key de Tavily inválida")
    except TavilyError as exc:
        return _error_json(f"Tavily falló: {exc}")
    await _search_limiter.consume_async(user_id)
    return json.dumps({"results": results}, ensure_ascii=False)


async def _run_extract(args: dict[str, Any], user_id: int) -> str:
    if not await _extract_limiter.check(user_id):
        return _error_json("límite diario de extracciones alcanzado")
    if _global_credits_exceeded():
        return _error_json("límite global de créditos de Tavily alcanzado")
    urls = args.get("urls")
    if not isinstance(urls, list) or not urls:
        return _error_json("falta 'urls' (lista no vacía)")
    urls = [str(u) for u in urls if str(u).strip()][:20]
    if not urls:
        return _error_json("'urls' no contiene URLs válidas")
    try:
        data = await tavily_extract(urls)
    except TavilyRateLimitError:
        return _error_json("cuota de Tavily agotada (429)")
    except TavilyAuthError:
        return _error_json("API key de Tavily inválida")
    except TavilyError as exc:
        return _error_json(f"Tavily falló: {exc}")
    await _extract_limiter.consume_async(user_id)
    usage = data.get("usage") or {}
    _bump_global_credits(usage.get("credits") or 0)
    return json.dumps(data, ensure_ascii=False)


async def _run_research(
    args: dict[str, Any],
    user_id: int,
    on_status: Callable[[str], Awaitable[None]] | None,
) -> str:
    if not _is_admin_id(user_id):
        return _error_json("research solo para admins")
    if not await _research_limiter.check(user_id):
        return _error_json("límite diario de investigaciones alcanzado")
    if _global_credits_exceeded():
        return _error_json("límite global de créditos de Tavily alcanzado")
    query = str(args.get("query") or "").strip()
    if not query:
        return _error_json("falta 'query'")
    if on_status is not None:
        try:
            await on_status(f"🔬 Investigando: {query[:80]}…")
        except Exception:
            logger.debug("on_status falló antes de research")
    try:
        # En el tool loop SIEMPRE stream=False: el modelo espera el
        # tool_result completo para continuar.
        data = await tavily_research(query, stream=False)
    except TavilyRateLimitError:
        return _error_json("cuota de Tavily agotada (429)")
    except TavilyAuthError:
        return _error_json("API key de Tavily inválida")
    except TavilyError as exc:
        return _error_json(f"Tavily falló: {exc}")
    await _research_limiter.consume_async(user_id)
    if isinstance(data, dict):
        usage = data.get("usage") or {}
        _bump_global_credits(usage.get("credits") or 0)
    return json.dumps(data, ensure_ascii=False)


async def execute_tavily_tool(
    name: str,
    arguments: dict[str, Any],
    user_id: int,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Ejecuta una tool de Tavily. Nunca lanza: devuelve JSON como string."""
    try:
        if name == "tavily_search":
            return await _run_search(arguments, user_id)
        if name == "tavily_extract":
            return await _run_extract(arguments, user_id)
        if name == "tavily_research":
            return await _run_research(arguments, user_id, on_status)
        return _error_json(f"herramienta desconocida: {name}")
    except Exception as exc:
        logger.exception("execute_tavily_tool(%s) falló", name)
        return _error_json(f"error interno: {type(exc).__name__}")
