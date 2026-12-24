"""Schemas de herramientas, handlers y registro de herramientas del chatbot.

Cada herramienta se describe con un `ToolSpec` que agrupa:
- el schema OpenAI-compatible que ve el modelo,
- el handler async que la ejecuta,
- su disponibilidad según configuración (claves API, biblioteca...),
- los límites de uso y de tamaño de salida para cuidar el contexto,
- si su salida es contenido web (se le anteponen reglas y se recogen fuentes).
"""
from __future__ import annotations

import asyncio
import inspect
import json as _json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ai.knowledge import biblioteca_activa, buscar_libros, listar_libros_info
from ai.social_feeds import fuentes_sociales as _fuentes_sociales_impl
from ai.tools.parallel_tools import (
    PARALLEL_SEARCH_TOOL,
    execute_parallel_tool,
)
from ai.tools.tavily_tools import TAVILY_TOOLS, execute_tavily_tool
from ai.web_search import parallel as _parallel_mod
from ai.web_search import web_search_tool
from chatbot.extra_tools import (
    calculate_handler,
    read_url_handler,
    wikipedia_handler,
)
from chatbot.tool_types import ToolContext
from config import settings

logger = logging.getLogger(__name__)

# Tope por defecto de caracteres que cada herramienta devuelve al modelo.
_DEFAULT_OUTPUT_CHARS = max(1000, settings.chat_tool_output_chars)

# --- Schemas ---------------------------------------------------------------

_TOOL_WEB_SEARCH: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Busca en internet información actual o verificable. Devuelve "
            "resultados con título, fecha, extracto y URL. Máximo 2 "
            "llamadas por mensaje; una segunda solo si la primera no sirvió."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Consulta en inglés con palabras clave concretas."
                    ),
                },
                "periodo": {
                    "type": "string",
                    "enum": ["d", "w", "m", "y"],
                    "description": (
                        "Antigüedad máxima: d=día, w=semana, m=mes, y=año. "
                        "Omitir salvo que pidan algo reciente."
                    ),
                },
                "tipo": {
                    "type": "string",
                    "enum": ["noticias", "general"],
                    "description": (
                        "'noticias' para actualidad o eventos recientes; "
                        "'general' para el resto."
                    ),
                },
            },
            "required": ["query"],
        },
    },
}

_SOCIAL_TOPICS = sorted(settings.social_feeds.keys())
_TEMA_SOCIAL_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "Tema con fuentes configuradas: "
        + (", ".join(_SOCIAL_TOPICS) if _SOCIAL_TOPICS else "(ninguno)")
    ),
}
if _SOCIAL_TOPICS:
    _TEMA_SOCIAL_SCHEMA["enum"] = _SOCIAL_TOPICS

_TOOL_FUENTES_SOCIALES: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fuentes_sociales",
        "description": (
            "Publicaciones recientes de comunidades y canales oficiales "
            "(Reddit, YouTube) de un tema configurado."
        ),
        "parameters": {
            "type": "object",
            "properties": {"tema": _TEMA_SOCIAL_SCHEMA},
            "required": ["tema"],
        },
    },
}

# Máximo de libros que se listan en la descripción de la herramienta.
_MAX_LIBROS_EN_DESCRIPCION = 5


def _descripcion_buscar_libros() -> str:
    """Descripción breve de `buscar_libros` con los libros disponibles."""
    libros = listar_libros_info()
    if not libros:
        return (
            "La biblioteca local está vacía; no uses esta herramienta."
        )
    mostrados = libros[:_MAX_LIBROS_EN_DESCRIPCION]
    nombres: list[str] = []
    for info in mostrados:
        titulo = info.get("titulo") or info.get("stem") or "(sin título)"
        autor = info.get("autor") or ""
        nombres.append(f"{titulo} ({autor})" if autor else titulo)
    lista = "; ".join(nombres)
    extra = len(libros) - len(mostrados)
    if extra > 0:
        lista += f"; … y {extra} más"
    return (
        "Busca pasajes en los libros locales. SOLO úsala para preguntas "
        f"sobre estos libros: {lista}. Para cualquier otro tema usa "
        "web_search. Incluye todos los nombres propios relevantes en la "
        "consulta, en el idioma del libro."
    )


_TOOL_BUSCAR_LIBROS: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "buscar_libros",
        "description": _descripcion_buscar_libros(),
        "parameters": {
            "type": "object",
            "properties": {
                "consulta": {
                    "type": "string",
                    "description": (
                        "Palabras clave en el idioma del libro; incluye todos "
                        "los nombres propios relevantes."
                    ),
                },
                "k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 6,
                    "description": (
                        "Coincidencias a buscar (1-10, por defecto 6). Cada "
                        "una arrastra fragmentos vecinos de contexto."
                    ),
                },
            },
            "required": ["consulta"],
        },
    },
}

_TOOL_WIKIPEDIA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "wikipedia",
        "description": (
            "Consulta Wikipedia en español: devuelve un resumen o opciones "
            "si el término es ambiguo. Úsala para definiciones, personajes, "
            "lugares, obras y conceptos."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "consulta": {
                    "type": "string",
                    "description": "Tema o título a buscar.",
                },
            },
            "required": ["consulta"],
        },
    },
}

_TOOL_READ_URL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_url",
        "description": (
            "Lee y extrae el texto principal de una URL http(s) concreta. "
            "Úsala cuando ya tengas un enlace y necesites su contenido "
            "(noticias, artículos, documentación)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL http(s) pública a leer.",
                },
                "consulta": {
                    "type": "string",
                    "description": (
                        "Tema a buscar dentro de la página (opcional; por "
                        "defecto se usa la pregunta del usuario)."
                    ),
                },
            },
            "required": ["url"],
        },
    },
}

_TOOL_CALCULATE: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "calculate",
        "description": (
            "Evalúa una expresión matemática exacta (aritmética, raíces, "
            "trigonometría, logaritmos). Úsala en lugar de calcular "
            "mentalmente cuando haga falta precisión."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": (
                        "Expresión en sintaxis Python, p. ej. "
                        "'sqrt(2)*100' o '(1 + 0.05) ** 12'."
                    ),
                },
            },
            "required": ["expression"],
        },
    },
}

_TAVILY_BY_NAME: dict[str, dict[str, Any]] = {
    t["function"]["name"]: t for t in TAVILY_TOOLS
}

# --- Formateo compacto de resultados ---------------------------------------


def _safe_json(raw: str) -> dict[str, Any] | None:
    try:
        data = _json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _collapse_ws(text: str, limit: int) -> str:
    """Colapsa espacios y recorta a `limit` caracteres (0 = sin texto)."""
    if limit <= 0:
        return ""
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    cut = clean.rfind(" ", 0, limit - 1)
    if cut < limit // 2:
        cut = limit - 1
    return clean[:cut].rstrip() + "…"


def _format_search_blocks(
    items: list[dict[str, Any]],
    max_items: int = 5,
    snippet_chars: int = 400,
) -> str:
    blocks: list[str] = []
    for i, it in enumerate(items[:max_items], start=1):
        title = _collapse_ws(str(it.get("title") or ""), 200) or "(sin título)"
        date = str(it.get("date") or "").strip()
        snippet = _collapse_ws(
            str(
                it.get("body")
                or it.get("content")
                or it.get("snippet")
                or ""
            ),
            snippet_chars,
        )
        href = str(
            it.get("href") or it.get("url") or it.get("link") or ""
        ).strip()
        header = f"[{i}] {title}"
        if date:
            header += f" ({date})"
        block = header
        if snippet:
            block += f"\n{snippet}"
        if href:
            block += f"\n{href}"
        blocks.append(block)
    return "\n\n".join(blocks)


def _format_tavily_search(raw: str) -> str:
    data = _safe_json(raw)
    if data is None:
        return raw or "ERROR: respuesta inválida de Tavily."
    if data.get("error"):
        return f"ERROR: {data['error']}"
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return "ERROR: Tavily no devolvió resultados."
    return _format_search_blocks(results, max_items=5, snippet_chars=450)


def _format_tavily_extract(raw: str) -> str:
    data = _safe_json(raw)
    if data is None:
        return raw or "ERROR: respuesta inválida de Tavily."
    if data.get("error"):
        return f"ERROR: {data['error']}"
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return "ERROR: Tavily no pudo extraer contenido."
    blocks: list[str] = []
    for i, item in enumerate(results[:5], start=1):
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        content = _collapse_ws(
            str(item.get("raw_content") or item.get("content") or ""),
            1500,
        )
        block = f"[{i}] {url or '(sin url)'}"
        if content:
            block += f"\n{content}"
        if url:
            block += f"\n{url}"
        blocks.append(block)
    return "\n\n".join(blocks) or "ERROR: Tavily no pudo extraer contenido."


def _format_tavily_research(raw: str) -> str:
    data = _safe_json(raw)
    if data is None:
        return raw or "ERROR: respuesta inválida de Tavily."
    if data.get("error"):
        return f"ERROR: {data['error']}"
    report = str(data.get("report") or "").strip()
    sources = data.get("sources") or []
    items: list[dict[str, Any]] = []
    if isinstance(sources, list):
        for src in sources:
            if isinstance(src, dict):
                items.append(
                    {
                        "title": src.get("title") or src.get("url") or "",
                        "url": src.get("url") or "",
                    }
                )
            elif isinstance(src, str) and src.strip():
                items.append({"title": src.strip(), "url": src.strip()})
    partes: list[str] = []
    if report:
        partes.append(report)
    if items:
        partes.append(_format_search_blocks(items, max_items=6, snippet_chars=0))
    if not partes:
        return "ERROR: Tavily no devolvió informe."
    return "\n\n".join(partes)


def _format_parallel(raw: str) -> str:
    data = _safe_json(raw)
    if data is None:
        return raw or "ERROR: respuesta inválida de Parallel."
    if data.get("error"):
        return f"ERROR: {data['error']}"
    results = data.get("results")
    if not isinstance(results, list) or not results:
        return "ERROR: Parallel no devolvió resultados."
    items: list[dict[str, Any]] = []
    for r in results[:5]:
        if not isinstance(r, dict):
            continue
        excerpts = r.get("excerpts") or []
        snippet = " … ".join(str(e) for e in excerpts if str(e).strip())
        items.append(
            {
                "title": r.get("title") or "",
                "body": snippet,
                "url": r.get("url") or "",
            }
        )
    return _format_search_blocks(items, max_items=5, snippet_chars=500)


# --- Handlers --------------------------------------------------------------


async def _web_search_handler(
    query: str,
    periodo: str | None = None,
    tipo: str | None = None,
    *,
    ctx: ToolContext | None = None,
) -> str:
    ctx = ctx or ToolContext()
    return await web_search_tool(
        query=query,
        periodo=periodo,
        tipo=tipo or "general",
        lang=ctx.lang,
        mexico=ctx.mexico,
    )


async def _fuentes_sociales_handler(
    tema: str, *, ctx: ToolContext | None = None
) -> str:
    return await _fuentes_sociales_impl(tema)


async def _tavily_search_handler(
    query: str,
    max_results: int | None = None,
    *,
    ctx: ToolContext | None = None,
) -> str:
    ctx = ctx or ToolContext()
    args: dict[str, Any] = {"query": query}
    if max_results is not None:
        args["max_results"] = max_results
    raw = await execute_tavily_tool(
        "tavily_search", args, ctx.user_id, ctx.on_status
    )
    return _format_tavily_search(raw)


async def _tavily_extract_handler(
    urls: list[str], *, ctx: ToolContext | None = None
) -> str:
    ctx = ctx or ToolContext()
    raw = await execute_tavily_tool(
        "tavily_extract", {"urls": urls}, ctx.user_id, ctx.on_status
    )
    return _format_tavily_extract(raw)


async def _tavily_research_handler(
    query: str, *, ctx: ToolContext | None = None
) -> str:
    ctx = ctx or ToolContext()
    raw = await execute_tavily_tool(
        "tavily_research", {"query": query}, ctx.user_id, ctx.on_status
    )
    return _format_tavily_research(raw)


async def _parallel_search_handler(
    objective: str,
    search_queries: list[str],
    *,
    ctx: ToolContext | None = None,
) -> str:
    ctx = ctx or ToolContext()
    raw = await execute_parallel_tool(
        "parallel_search",
        {"objective": objective, "search_queries": search_queries},
        ctx.user_id,
    )
    return _format_parallel(raw)


async def _buscar_libros_tool(
    consulta: str,
    k: int = 6,
    *,
    ctx: ToolContext | None = None,
) -> str:
    """Wrapper async de `buscar_libros` (devuelve solo el texto)."""
    texto, _ = await asyncio.to_thread(buscar_libros, consulta, k)
    return texto


async def _buscar_libros_con_ids(
    consulta: str, k: int = 6
) -> tuple[str, list[str]]:
    """Igual que `_buscar_libros_tool` pero devuelve también los ids."""
    return await asyncio.to_thread(buscar_libros, consulta, k)


# --- Registro de herramientas ----------------------------------------------


def _always() -> bool:
    return True


def _has_libros() -> bool:
    return biblioteca_activa() and bool(listar_libros_info())


def _has_tavily() -> bool:
    return bool(settings.tavily_api_key)


def _has_parallel() -> bool:
    return bool(settings.parallel_api_key) and (
        getattr(_parallel_mod, "AsyncParallel", None) is not None
    )


def _has_social() -> bool:
    return bool(settings.social_feeds)


@dataclass(frozen=True)
class ToolSpec:
    """Metadatos de una herramienta para el bucle de function calling."""

    name: str
    schema: dict[str, Any]
    handler: Callable[..., Awaitable[str]]
    available: Callable[[], bool] = _always
    max_calls: int | None = None
    max_output_chars: int = _DEFAULT_OUTPUT_CHARS
    search_rules: bool = False
    collect_sources: bool = False


def _build_tool_specs() -> list[ToolSpec]:
    base = _DEFAULT_OUTPUT_CHARS
    parallel_calls = max(1, settings.parallel_max_searches_per_message)
    return [
        ToolSpec(
            name="web_search",
            schema=_TOOL_WEB_SEARCH,
            handler=_web_search_handler,
            max_calls=2,
            max_output_chars=min(base, 6000),
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="fuentes_sociales",
            schema=_TOOL_FUENTES_SOCIALES,
            handler=_fuentes_sociales_handler,
            available=_has_social,
            max_calls=1,
            max_output_chars=min(base, 2500),
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="buscar_libros",
            schema=_TOOL_BUSCAR_LIBROS,
            handler=_buscar_libros_tool,
            available=_has_libros,
            max_calls=3,
            max_output_chars=base + 1000,
        ),
        ToolSpec(
            name="wikipedia",
            schema=_TOOL_WIKIPEDIA,
            handler=wikipedia_handler,
            max_calls=2,
            max_output_chars=min(base, 2500),
            collect_sources=True,
        ),
        ToolSpec(
            name="read_url",
            schema=_TOOL_READ_URL,
            handler=read_url_handler,
            max_calls=2,
            max_output_chars=min(base, 4500),
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="tavily_search",
            schema=_TAVILY_BY_NAME["tavily_search"],
            handler=_tavily_search_handler,
            available=_has_tavily,
            max_calls=2,
            max_output_chars=base,
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="tavily_extract",
            schema=_TAVILY_BY_NAME["tavily_extract"],
            handler=_tavily_extract_handler,
            available=_has_tavily,
            max_calls=2,
            max_output_chars=base,
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="tavily_research",
            schema=_TAVILY_BY_NAME["tavily_research"],
            handler=_tavily_research_handler,
            available=_has_tavily,
            max_calls=1,
            max_output_chars=base + 2000,
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="parallel_search",
            schema=PARALLEL_SEARCH_TOOL,
            handler=_parallel_search_handler,
            available=_has_parallel,
            max_calls=parallel_calls,
            max_output_chars=base,
            search_rules=True,
            collect_sources=True,
        ),
        ToolSpec(
            name="calculate",
            schema=_TOOL_CALCULATE,
            handler=calculate_handler,
            max_calls=3,
            max_output_chars=500,
        ),
    ]


_SPEC_LIST = _build_tool_specs()
TOOL_SPECS: dict[str, ToolSpec] = {spec.name: spec for spec in _SPEC_LIST}

# Compatibilidad: mapa nombre -> handler y lista completa de schemas.
HANDLERS: dict[str, Callable[..., Awaitable[str]]] = {
    spec.name: spec.handler for spec in _SPEC_LIST
}
TOOLS: list[dict[str, Any]] = [spec.schema for spec in _SPEC_LIST]


def _schema_for_spec(spec: ToolSpec) -> dict[str, Any]:
    """Devuelve el schema de la herramienta (refrescando los dinámicos)."""
    if spec.name == "buscar_libros":
        return {
            "type": "function",
            "function": {
                **spec.schema["function"],
                "description": _descripcion_buscar_libros(),
            },
        }
    return spec.schema


def _tools_para_peticion() -> list[dict[str, Any]]:
    """Schemas de las herramientas disponibles según la configuración actual.

    Se excluyen las herramientas que no pueden funcionar (sin API key,
    biblioteca vacía, etc.) para no gastar contexto ni provocar llamadas
    inútiles del modelo.
    """
    tools: list[dict[str, Any]] = []
    for spec in _SPEC_LIST:
        try:
            disponible = spec.available()
        except Exception:  # una comprobación rota no debe tumbar el loop
            logger.exception("Comprobando disponibilidad de %s falló", spec.name)
            disponible = False
        if disponible:
            tools.append(_schema_for_spec(spec))
    return tools


def _filter_kwargs(
    func: Callable[..., Any], args: dict[str, Any], name: str
) -> dict[str, Any]:
    """Descarta kwargs que la función no acepta y los registra con warning.

    Se conserva por compatibilidad; el bucle ya valida contra el schema.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return args
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return args
    valid = set(params.keys())
    filtered: dict[str, Any] = {}
    for key, value in args.items():
        if key in valid:
            filtered[key] = value
        else:
            logger.warning(
                "Herramienta %s: argumento desconocido %r ignorado",
                name,
                key,
            )
    return filtered
