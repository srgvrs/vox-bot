"""Schemas de herramientas, handlers y wrappers de libros para el chatbot."""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from ai.knowledge import biblioteca_activa, buscar_libros, listar_libros_info
from ai.social_feeds import fuentes_sociales
from ai.tools.tavily_tools import TAVILY_TOOLS, execute_tavily_tool
from ai.web_search import web_search_tool

logger = logging.getLogger(__name__)

# --- Function calling ------------------------------------------------------

# Herramientas expuestas al modelo (formato OpenAI / DeepSeek).
# `buscar_libros` se añade solo si la biblioteca local está activada.
_TOOL_WEB_SEARCH: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": (
            "Busca información actual en internet (noticias, cambios "
            "recientes, eventos, versiones). NO la uses para libros o "
            "textos locales: para eso usa buscar_libros."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Consulta de búsqueda en español",
                },
                "periodo": {
                    "type": "string",
                    "enum": ["d", "w", "m", "y"],
                    "description": (
                        "Antigüedad máxima de los resultados: "
                        "d=día, w=semana, m=mes, y=año. "
                        "Omitir si no se pide algo reciente."
                    ),
                },
                "tipo": {
                    "type": "string",
                    "enum": ["noticias", "general"],
                    "description": (
                        "Tipo de búsqueda: 'noticias' para actualidad "
                        "o eventos recientes; 'general' para el resto."
                    ),
                },
            },
            "required": ["query"],
        },
    },
}

_TOOL_FUENTES_SOCIALES: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "fuentes_sociales",
        "description": (
            "Publicaciones recientes de comunidades y canales oficiales "
            "de un juego o tema (Reddit, YouTube)"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tema": {
                    "type": "string",
                    "description": "Tema o juego (p. ej. 'arknights')",
                }
            },
            "required": ["tema"],
        },
    },
}

# Máximo de libros que se listan en la descripción de la herramienta.
_MAX_LIBROS_EN_DESCRIPCION = 5


def _descripcion_buscar_libros() -> str:
    """Construye la descripción de `buscar_libros` con la lista de libros.

    Lista como máximo `_MAX_LIBROS_EN_DESCRIPCION` libros (título y autor si
    están en el catálogo) y añade "… y N más" si hay más. Deja claro que la
    herramienta SOLO sirve para preguntas sobre esos libros.
    """
    libros = listar_libros_info()
    if not libros:
        return (
            "Busca pasajes en los libros locales. La biblioteca está vacía "
            "ahora mismo; no la uses."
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
        "sobre estos libros concretos: "
        f"{lista}. "
        "NO la uses para preguntas sobre videojuegos, noticias, personas "
        "actuales ni temas que no aparezcan en esa lista: para eso usa "
        "web_search. "
        "Escribe la consulta en el idioma del libro con palabras clave "
        "concretas, aunque el usuario pregunte en español. "
        "IMPORTANTE: si la pregunta involucra a DOS personajes, incluye "
        "AMBOS nombres en la consulta (p. ej. 'Satan Beelzebub') para que "
        "la búsqueda encuentre fragmentos donde aparezcan juntos. "
        "Si la primera búsqueda no da resultados útiles, prueba con "
        "variantes (sinónimos, nombres alternativos) antes de rendirte."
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
                        "Consulta con palabras clave en el idioma del libro. "
                        "Incluye todos los nombres propios relevantes."
                    ),
                },
                "k": {
                    "type": "integer",
                    "description": (
                        "Número de coincidencias a buscar (por defecto 6). "
                        "Cada coincidencia arrastra fragmentos vecinos de "
                        "contexto, así que el texto devuelto puede tener "
                        "más de k fragmentos."
                    ),
                    "default": 6,
                },
            },
            "required": ["consulta"],
        },
    },
}


def _tools_para_peticion() -> list[dict[str, Any]]:
    """Devuelve la lista de herramientas según el estado de la biblioteca.

    La descripción de `buscar_libros` se reconstruye en cada petición para
    reflejar libros añadidos en caliente (la lista de libros es barata de
    leer: un `iterdir` sobre data/knowledge/libros/).
    """
    tools = [_TOOL_WEB_SEARCH, _TOOL_FUENTES_SOCIALES, *TAVILY_TOOLS]
    if biblioteca_activa():
        tool_libros = {
            "type": "function",
            "function": {
                **_TOOL_BUSCAR_LIBROS["function"],
                "description": _descripcion_buscar_libros(),
            },
        }
        tools.append(tool_libros)
    return tools


# Compatibilidad: lista completa (todas las herramientas).
# Reutiliza los mismos objetos que `_tools_para_peticion` para no duplicar.
TOOLS: list[dict[str, Any]] = [
    _TOOL_WEB_SEARCH,
    _TOOL_FUENTES_SOCIALES,
    _TOOL_BUSCAR_LIBROS,
]


async def _buscar_libros_tool(consulta: str, k: int = 6) -> str:
    """Wrapper async de buscar_libros (que es síncrona).

    Devuelve solo el texto; los ids principales se recogen aparte en
    `_run_tool_loop` mediante `_buscar_libros_con_ids`.
    """
    texto, _ = await asyncio.to_thread(buscar_libros, consulta, k)
    return texto


async def _buscar_libros_con_ids(
    consulta: str, k: int = 6
) -> tuple[str, list[str]]:
    """Igual que `_buscar_libros_tool` pero devuelve también los ids principales."""
    return await asyncio.to_thread(buscar_libros, consulta, k)


def _filter_kwargs(
    func: Callable[..., Any], args: dict[str, Any], name: str
) -> dict[str, Any]:
    """Descarta kwargs que la función no acepta y los registra con warning.

    Protege el bucle de tool calls frente a desajustes entre el schema
    declarado al modelo y la firma real del handler.
    """
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return args
    params = sig.parameters
    # Si la función acepta **kwargs, pasar todo tal cual.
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


async def _tavily_search_handler(
    query: str,
    max_results: int | None = None,
    *,
    user_id: int = 0,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Handler de la tool `tavily_search` (delega en execute_tavily_tool)."""
    args: dict[str, Any] = {"query": query}
    if max_results is not None:
        args["max_results"] = max_results
    return await execute_tavily_tool("tavily_search", args, user_id, on_status)


async def _tavily_extract_handler(
    urls: list[str],
    *,
    user_id: int = 0,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Handler de la tool `tavily_extract`."""
    return await execute_tavily_tool(
        "tavily_extract", {"urls": urls}, user_id, on_status
    )


async def _tavily_research_handler(
    query: str,
    *,
    user_id: int = 0,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Handler de la tool `tavily_research`."""
    return await execute_tavily_tool(
        "tavily_research", {"query": query}, user_id, on_status
    )


# Mapa nombre -> handler async. Fácil de ampliar con más herramientas.
HANDLERS: dict[str, Callable[..., Awaitable[str]]] = {
    "web_search": web_search_tool,
    "fuentes_sociales": fuentes_sociales,
    "buscar_libros": _buscar_libros_tool,
    "tavily_search": _tavily_search_handler,
    "tavily_extract": _tavily_extract_handler,
    "tavily_research": _tavily_research_handler,
}
