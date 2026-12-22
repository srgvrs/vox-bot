"""Bucle de function calling: llamada al modelo y ejecución de herramientas."""
from __future__ import annotations

import asyncio
import json as _json
import logging
from typing import Any

import aiohttp

from ai.client import AIChain, AIError
from chatbot.sources import _collect_fuentes
from chatbot.tools import (
    HANDLERS,
    _buscar_libros_con_ids,
    _filter_kwargs,
    _tools_para_peticion,
)
from config import settings

logger = logging.getLogger(__name__)

# Tope de llamadas a web_search por mensaje del usuario.
_MAX_WEB_SEARCH_CALLS = 2

# Reglas que se anteponen al resultado de web_search para que el modelo
# responda solo con datos presentes en los resultados y verifique que cada
# fuente habla de lo mismo que se preguntó.
_WEB_SEARCH_RULES = (
    "Reglas para usar estos resultados de búsqueda web:\n"
    "- Responde SOLO con datos presentes en los resultados siguientes.\n"
    "- Comprueba que cada fuente habla de lo mismo que se preguntó; "
    "cuidado con nombres ambiguos (un producto, una persona o un lugar "
    "pueden compartir nombre con una palabra común).\n"
    "- No inventes nombres, cifras ni fechas que no aparezcan en los "
    "resultados.\n"
    "- Si la información no basta para responder, dilo claramente en una "
    "frase.\n"
    "- Incluye la URL de la fuente que uses, en formato [título](url).\n"
)

# Máximo de rondas de tool calls antes de forzar una respuesta final.
_MAX_TOOL_ROUNDS = 3


async def _ask(
    chain: AIChain,
    session: aiohttp.ClientSession,
    messages: list[dict[str, Any]],
    preferred_provider: str | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> Any:
    if session is None or chain is None:
        raise AIError("Sesión no inicializada")
    # El router puede pedir Groq con un modelo concreto (GROQ_CHAT_MODEL).
    model_override = (
        settings.groq_chat_model
        if preferred_provider == "groq"
        else None
    )
    return await asyncio.wait_for(
        chain.ask(
            messages,
            session,
            preferred_provider,
            tools=tools,
            model_override=model_override,
        ),
        timeout=settings.ai_timeout_seconds * 2 + 5,
    )


async def _run_tool_loop(
    chain: AIChain,
    session: aiohttp.ClientSession,
    messages: list[dict[str, Any]],
    preferred_provider: str | None,
    fuentes: list[tuple[str, str]] | None = None,
    contexto_libros: list[str] | None = None,
    fragment_ids: list[str] | None = None,
) -> Any:
    """Bucle de function calling: hasta `_MAX_TOOL_ROUNDS` rondas.

    - Llama al modelo con `tools=TOOLS`.
    - Si la respuesta trae `tool_calls`, ejecuta cada handler con los
      argumentos (json.loads), añade el mensaje del asistente y los
      mensajes `role: "tool"` (con `tool_call_id`), y vuelve a llamar.
    - Si no hay `tool_calls`, esa es la respuesta final.
    - Al agotar las rondas, se hace una última llamada sin herramientas
      para forzar una respuesta en texto.

    Si `fuentes` es una lista, se le añaden los (título, url) de los
    resultados realmente devueltos por la herramienta, para que el
    llamador pueda construir la sección "**Fuentes**".
    """
    tools = _tools_para_peticion()
    tool_names = [t["function"]["name"] for t in tools]
    logger.info("Herramientas enviadas al modelo: %s", ", ".join(tool_names))

    # Contador de llamadas a web_search en este mensaje (máx. 2).
    web_search_calls = 0

    for _round in range(_MAX_TOOL_ROUNDS):
        result = await _ask(
            chain, session, messages, preferred_provider, tools=tools
        )
        tool_calls = getattr(result, "tool_calls", None)
        if not tool_calls:
            logger.info(
                "Respuesta final del modelo (recortada): %s",
                (getattr(result, "text", "") or "")[:1500],
            )
            return result

        # Reenviar el mensaje del asistente tal cual (con tool_calls).
        raw = getattr(result, "raw_message", None)
        if raw is not None:
            messages.append(raw)
        else:
            messages.append(
                {
                    "role": "assistant",
                    "content": result.text or "",
                    "tool_calls": tool_calls,
                }
            )

        for call in tool_calls:
            call_id = call.get("id") or ""
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            raw_args = fn.get("arguments") or "{}"
            try:
                args = _json.loads(raw_args) if raw_args else {}
            except (ValueError, TypeError):
                args = {}
            handler = HANDLERS.get(name)
            if handler is None:
                output = f"ERROR: herramienta desconocida {name!r}"
            elif name == "web_search" and web_search_calls >= _MAX_WEB_SEARCH_CALLS:
                # Tope por mensaje: se le dice al modelo que ya no puede
                # buscar más y que responda con lo que tenga.
                output = (
                    "ERROR: límite de búsquedas alcanzado para este "
                    "mensaje; responde con la información ya obtenida."
                )
            else:
                try:
                    if name == "buscar_libros":
                        safe_args = _filter_kwargs(
                            _buscar_libros_con_ids, args, name
                        )
                        output, ids_principales = await _buscar_libros_con_ids(
                            **safe_args
                        )
                        if fragment_ids is not None:
                            for fid in ids_principales:
                                if fid not in fragment_ids:
                                    fragment_ids.append(fid)
                    else:
                        if name == "web_search":
                            web_search_calls += 1
                        safe_args = _filter_kwargs(handler, args, name)
                        output = await handler(**safe_args)
                except Exception as exc:
                    logger.exception(
                        "Handler %s falló: %s", name, exc
                    )
                    output = f"ERROR: la herramienta {name} falló"
            if fuentes is not None and name == "web_search":
                _collect_fuentes(output, fuentes)
            if contexto_libros is not None and name == "buscar_libros":
                contexto_libros.append(output)
            if name == "web_search":
                logger.info(
                    "web_search devolvió al modelo (recortado): %s",
                    (output or "")[:1500],
                )
                # Anteponer las reglas al resultado para que el modelo
                # responda solo con datos presentes y verifique la fuente.
                output = f"{_WEB_SEARCH_RULES}\n{output}"
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": output,
                }
            )

    # Rondas agotadas: última llamada sin herramientas para forzar texto.
    final = await _ask(
        chain, session, messages, preferred_provider, tools=None
    )
    logger.info(
        "Respuesta final del modelo (recortada): %s",
        (getattr(final, "text", "") or "")[:1500],
    )
    return final
