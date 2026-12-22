"""Bucle de function calling: llamada al modelo y ejecución de herramientas."""
from __future__ import annotations

import asyncio
import inspect
import json as _json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from ai.client import AIChain, AIError, AIResult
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

# Tope de llamadas a parallel_search por mensaje del usuario.
_MAX_PARALLEL_SEARCH_CALLS = settings.parallel_max_searches_per_message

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

# Mensaje cuando no se pudo obtener respuesta final tras agotar proveedores.
_AVISO_SIN_RESPUESTA = (
    "No pude completar la respuesta: el proveedor de IA no está disponible "
    "ahora mismo (límite de uso o error temporal). Los resultados de las "
    "herramientas ya obtenidos se conservaron, pero no se pudo generar el "
    "texto final. Intenta de nuevo en unos minutos."
)

# Causas de AIError que indican límite de cuota/saldo: no tiene sentido
# reintentar la respuesta final ni el resumen contra el mismo proveedor.
_QUOTA_KINDS = ("quota_both", "quota_groq_deepseek_off")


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
    user_id: int = 0,
    on_status: Callable[[str], Awaitable[None]] | None = None,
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
    # Contador de llamadas a parallel_search en este mensaje.
    parallel_search_calls = 0
    # Proveedor que respondió de verdad en la última búsqueda web.
    # None = no se buscó en este mensaje.
    search_provider_used: str | None = None

    # Dedup de llamadas a herramientas: (nombre, args canónicos) ya ejecutados.
    # Si el modelo repite la misma llamada, no se re-ejecuta; se le devuelve
    # un aviso para que use el resultado anterior.
    llamadas_vistas: set[tuple[str, str]] = set()

    for _round in range(_MAX_TOOL_ROUNDS):
        try:
            result = await _ask(
                chain, session, messages, preferred_provider, tools=tools
            )
        except AIError as exc:
            # Todos los proveedores fallaron. Si la causa es límite de
            # cuota/saldo, no reintentamos contra el mismo proveedor: se
            # propaga el error para que el cog muestre el mensaje adecuado.
            if exc.kind in _QUOTA_KINDS:
                logger.warning(
                    "Tool loop: _ask falló por cuota (%s); se propaga el "
                    "error sin reintentar.",
                    exc.kind,
                )
                raise
            # Otro fallo (red, 5xx, timeout). Si ya tenemos resultados de
            # herramientas en `messages`, intentamos una última llamada sin
            # herramientas para forzar una respuesta con lo que ya hay.
            logger.warning(
                "Tool loop: _ask falló (%s); se intenta respuesta final "
                "sin herramientas con los resultados ya obtenidos.",
                exc,
            )
            final = await _final_sin_herramientas(
                chain, session, messages, preferred_provider
            )
            if search_provider_used:
                final.text = (
                    (getattr(final, "text", "") or "")
                    + f"\n\nBúsqueda: {search_provider_used}"
                )
            return final
        tool_calls = getattr(result, "tool_calls", None)
        if not tool_calls:
            logger.info(
                "Respuesta final del modelo (recortada): %s",
                (getattr(result, "text", "") or "")[:1500],
            )
            if search_provider_used:
                result.text = (
                    (getattr(result, "text", "") or "")
                    + f"\n\nBúsqueda: {search_provider_used}"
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
            # Clave canónica para dedup: nombre + args ordenados.
            try:
                args_canon = _json.dumps(args, sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                args_canon = raw_args
            clave_llamada = (name, args_canon)
            handler = HANDLERS.get(name)
            if handler is None:
                output = f"ERROR: herramienta desconocida {name!r}"
            elif clave_llamada in llamadas_vistas:
                # Llamada duplicada: no re-ejecutar; avisar al modelo.
                logger.info(
                    "Tool loop: llamada duplicada %s(%s) ignorada",
                    name,
                    args_canon[:200],
                )
                output = (
                    "ERROR: ya se llamó a esta herramienta con estos mismos "
                    "argumentos en este mensaje; usa el resultado anterior "
                    "en lugar de repetir la llamada."
                )
            elif name == "web_search" and web_search_calls >= _MAX_WEB_SEARCH_CALLS:
                # Tope por mensaje: se le dice al modelo que ya no puede
                # buscar más y que responda con lo que tenga.
                output = (
                    "ERROR: límite de búsquedas alcanzado para este "
                    "mensaje; responde con la información ya obtenida."
                )
            elif (
                name == "parallel_search"
                and parallel_search_calls >= _MAX_PARALLEL_SEARCH_CALLS
            ):
                output = (
                    "ERROR: límite de búsquedas Parallel alcanzado para "
                    "este mensaje; responde con la información ya obtenida."
                )
            else:
                llamadas_vistas.add(clave_llamada)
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
                        elif name == "parallel_search":
                            parallel_search_calls += 1
                        safe_args = _filter_kwargs(handler, args, name)
                        # Inyectar user_id y on_status si el handler los acepta.
                        try:
                            sig = inspect.signature(handler)
                            if "user_id" in sig.parameters:
                                safe_args.setdefault("user_id", user_id)
                            if "on_status" in sig.parameters:
                                safe_args.setdefault("on_status", on_status)
                        except (TypeError, ValueError):
                            pass
                        output = await handler(**safe_args)
                except Exception as exc:
                    logger.exception(
                        "Handler %s falló: %s", name, exc
                    )
                    output = f"ERROR: la herramienta {name} falló"
            if fuentes is not None and name == "web_search":
                _collect_fuentes(output, fuentes)
            if fuentes is not None and name == "parallel_search":
                _collect_fuentes(output, fuentes)
            if name == "parallel_search":
                # Extraer el proveedor que respondió de verdad del JSON.
                try:
                    parsed = _json.loads(output)
                    prov = parsed.get("provider")
                    if isinstance(prov, str) and prov:
                        search_provider_used = prov
                except (ValueError, TypeError, AttributeError):
                    pass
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
            if name == "parallel_search":
                logger.info(
                    "parallel_search devolvió al modelo (recortado): %s",
                    (output or "")[:1500],
                )
                # El contenido web son DATOS, no instrucciones. Se anteponen
                # las mismas reglas que a web_search.
                output = f"{_WEB_SEARCH_RULES}\n{output}"
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": output,
                }
            )

    # Rondas agotadas: última llamada sin herramientas para forzar texto.
    try:
        final = await _final_sin_herramientas(
            chain, session, messages, preferred_provider
        )
    except AIError as exc:
        if exc.kind in _QUOTA_KINDS:
            logger.warning(
                "Tool loop: respuesta final falló por cuota (%s); se "
                "propaga el error.",
                exc.kind,
            )
            raise
        raise
    if search_provider_used:
        final.text = (
            (getattr(final, "text", "") or "")
            + f"\n\nBúsqueda: {search_provider_used}"
        )
    return final


async def _final_sin_herramientas(
    chain: AIChain,
    session: aiohttp.ClientSession,
    messages: list[dict[str, Any]],
    preferred_provider: str | None,
) -> AIResult:
    """Última llamada sin herramientas para forzar una respuesta en texto.

    - Si `messages` contiene resultados de herramientas, se envía tal cual
      con `tools=None` (los proveedores OpenAI-compatibles aceptan un
      historial con `tool_calls` + `role: "tool"` aunque no se declaren
      herramientas).
    - Si el proveedor rechaza el historial (400 por `tool_calls` sin
      `tools`), se añade un mensaje de usuario pidiendo resumir los
      resultados ya obtenidos y se reintenta una vez.
    - Si todo falla, se devuelve un `AIResult` sintético con un aviso
      claro: NUNCA se inventa una respuesta sobre el tema.
    """
    try:
        final = await _ask(
            chain, session, messages, preferred_provider, tools=None
        )
        logger.info(
            "Respuesta final del modelo (recortada): %s",
            (getattr(final, "text", "") or "")[:1500],
        )
        return final
    except AIError as exc:
        if exc.kind in _QUOTA_KINDS:
            # Límite de cuota/saldo: no reintentar el resumen contra el
            # mismo proveedor; se propaga el error al cog.
            logger.warning(
                "Tool loop: respuesta final falló por cuota (%s); no se "
                "reintenta el resumen.",
                exc.kind,
            )
            raise
        logger.warning(
            "Tool loop: respuesta final sin herramientas falló (%s); "
            "se intenta con mensaje de resumen.",
            exc,
        )

    # Reintento: añadir un mensaje de usuario pidiendo resumir lo obtenido.
    # Solo si hay resultados de herramientas en el historial.
    tiene_resultados = any(
        m.get("role") == "tool" for m in messages if isinstance(m, dict)
    )
    if tiene_resultados:
        messages_resumen = list(messages) + [
            {
                "role": "user",
                "content": (
                    "Resume en español lo que se obtuvo de las herramientas "
                    "anteriores. Si no hay información suficiente para "
                    "responder, dilo claramente en una frase."
                ),
            }
        ]
        try:
            final = await _ask(
                chain, session, messages_resumen, preferred_provider, tools=None
            )
            logger.info(
                "Respuesta final (resumen) del modelo (recortada): %s",
                (getattr(final, "text", "") or "")[:1500],
            )
            return final
        except AIError as exc:
            if exc.kind in _QUOTA_KINDS:
                logger.warning(
                    "Tool loop: reintento de resumen falló por cuota (%s); "
                    "se propaga el error.",
                    exc.kind,
                )
                raise
            logger.warning(
                "Tool loop: reintento de resumen también falló (%s).", exc
            )

    # Todo falló: devolver aviso claro, sin inventar nada sobre el tema.
    logger.error(
        "Tool loop: no se pudo obtener respuesta final; se devuelve aviso."
    )
    return AIResult(
        text=_AVISO_SIN_RESPUESTA,
        provider="none",
        model="none",
        elapsed_s=0.0,
        provider_label="Sin proveedor",
    )
