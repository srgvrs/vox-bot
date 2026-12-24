"""Cog del chatbot: mención directa y comando /preguntar."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from ai.charts import extract_chart_spec, needs_chart, render_chart
from ai.client import (
    AI_CONNECT_ERROR_MESSAGE,
    AI_QUOTA_BOTH_MESSAGE,
    AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE,
    AIChain,
    AIError,
    daily_usage,
)
from ai.knowledge import (
    biblioteca_activa,
    cita_valida,
    construir_indice,
)
from ai.web_search import (
    buscar_web,
    current_date_es,
    needs_web_search,
    search_context,
    search_results,
)
from ai.web_search.wiki_intent import (
    detect_wiki_intent,
    fetch_wiki_article,
    format_wiki_response,
)
from chatbot.discord_utils import (
    _cost_footer,
    _is_admin,
    _split_message,
    quitar_tablas,
)
from chatbot.prompt import _build_messages
from chatbot.router import (
    _choose_provider,
    _detect_lang,
    _detect_provider_override,
    _is_mexico_query,
    _nota_deepseek_off,
    _proveedores_permitidos,
    _strip_provider_override,
)
from chatbot.sources import (
    _collect_fuentes,
    _es_peticion_fuentes_pura,
    _format_fragment_ids,
    _format_fuentes,
    _format_search_fallback,
    _pide_fuentes,
    guardar_fuentes,
    obtener_fuentes,
)
from chatbot.tool_loop import (
    _MAX_TOOL_ROUNDS,
    _ask,
    _run_tool_loop,
)
from chatbot.tools import (
    HANDLERS,
    TOOLS,
    _buscar_libros_con_ids,
    _buscar_libros_tool,
    _filter_kwargs,
    _tools_para_peticion,
)
from config import settings
from utils.chat_store import ChatStore
from utils.errors import new_error_ref, report_error

logger = logging.getLogger(__name__)

# Fallback legado: auto-trigger por palabras clave. Desactivado por defecto;
# el modelo decide ahora cuándo buscar vía function calling.
USE_LEGACY_TRIGGER = False

store = ChatStore()

# --- Constantes ------------------------------------------------------------

_EMPTY_ANSWER_MESSAGE = "No tengo una respuesta para eso."
_CHAT_FAILED_MESSAGE = (
    "El chatbot no está disponible en este momento. Intenta más tarde."
)


def _ai_error_message(exc: AIError) -> str:
    """Mensaje al usuario según la causa real del fallo de IA."""
    if exc.kind == "quota_both":
        return AI_QUOTA_BOTH_MESSAGE
    if exc.kind == "quota_groq_deepseek_off":
        return AI_QUOTA_GROQ_DEEPSEEK_OFF_MESSAGE
    return AI_CONNECT_ERROR_MESSAGE

# --- Estado en memoria -----------------------------------------------------

_last_ask: dict[int, float] = {}
_daily_count: dict[str, int] = {}


# --- Helpers ---------------------------------------------------------------

def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _check_daily() -> bool:
    limit = settings.chat_daily_limit
    if limit <= 0:
        return True
    return _daily_count.get(_today(), 0) < limit


def _bump_daily() -> None:
    today = _today()
    _daily_count[today] = _daily_count.get(today, 0) + 1
    # Limpiar días viejos.
    for day in list(_daily_count):
        if day != today:
            _daily_count.pop(day, None)


def _guild_allowed(guild: discord.Guild | None) -> bool:
    allowed = settings.allowed_guild_ids
    if not allowed:
        return True
    return guild is not None and guild.id in allowed


def _channel_allowed(channel_id: int) -> bool:
    allowed = settings.chat_channel_ids
    if not allowed:
        return True
    return channel_id in allowed


def _looks_like_no_answer(text: str | None) -> bool:
    if not text:
        return True
    low = text.lower()
    markers = (
        "no tengo información",
        "no tengo informacion",
        "no puedo responder",
        "no sé",
        "no se",
        "no encontré",
        "no encontre",
        "i don't know",
        "i do not know",
    )
    return any(m in low for m in markers)


# --- Cog -------------------------------------------------------------------

class Chat(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        self.chain: AIChain | None = None
        self._owns_session = False

    async def cog_load(self) -> None:
        # Reutiliza la sesión/cadena del bot si existen; si no, crea las suyas.
        self.session = getattr(self.bot, "http_session", None)
        self.chain = getattr(self.bot, "ai_chain", None)
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._owns_session = True
        if self.chain is None:
            self.chain = AIChain()
        if biblioteca_activa():
            try:
                total = await asyncio.to_thread(construir_indice)
                logger.info(
                    "Índice de libros construido al arrancar: %d fragmentos.",
                    total,
                )
            except Exception as exc:
                logger.warning("No se pudo construir el índice de libros: %s", exc)
        else:
            logger.info("Biblioteca local desactivada al arrancar; no se indexa.")

    async def cog_unload(self) -> None:
        if self._owns_session and self.session is not None:
            await self.session.close()
            self.session = None

    # --- Mención directa --------------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not self.bot.user or self.bot.user not in message.mentions:
            return
        if not _guild_allowed(message.guild):
            return
        if not _channel_allowed(message.channel.id):
            return
        if not store.enabled:
            return

        # Fuente única de verdad: solo procesar si la mención es "chat".
        from utils.menciones import clasificar_mencion

        categoria = clasificar_mencion(message, self.bot.user)
        logger.info(
            "Mención clasificada (chat) msg=%s categoria=%s",
            message.id,
            categoria,
        )
        if categoria != "chat":
            return

        text = message.content
        for mention in message.mentions:
            text = text.replace(f"<@{mention.id}>", "")
            text = text.replace(f"<@!{mention.id}>", "")
        text = text.strip()
        if not text:
            return
        # Búsqueda directa en Wikipedia (se revisa antes que "investiga").
        wiki_tema = detect_wiki_intent(text)
        if wiki_tema:
            respuesta_wiki = await format_wiki_response(wiki_tema)
            await message.reply(
                respuesta_wiki,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # Interceptar peticiones puras de fuentes/links sin llamar al modelo.
            fuentes_guardadas = obtener_fuentes(
                message.channel.id, message.author.id
            )
            texto_fuentes = _format_fuentes(fuentes_guardadas or [])
            if not texto_fuentes:
                texto_fuentes = (
                    "No tengo fuentes guardadas de una búsqueda reciente."
                )
            await message.reply(
                texto_fuentes,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if len(text) > settings.chat_max_input_chars:
            await message.reply(
                f"Tu mensaje supera el máximo de "
                f"{settings.chat_max_input_chars} caracteres.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        remaining = self._cooldown_remaining(message.author.id)
        if remaining > 0:
            await message.reply(
                f"Espera {remaining} s antes de volver a preguntar.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not _check_daily():
            await message.reply(
                "Se alcanzó el límite diario de consultas. Intenta mañana.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        _last_ask[message.author.id] = time.monotonic()
        _bump_daily()

        logger.info("Proveedores permitidos: %s", _proveedores_permitidos())
        logger.info(
            "Biblioteca: %s",
            "activada" if biblioteca_activa() else "desactivada",
        )
        logger.info(
            "Pregunta (mención) usuario=%s canal=%s: %s",
            message.author.id,
            message.channel.id,
            text,
        )

        web_context = ""
        if USE_LEGACY_TRIGGER and needs_web_search(text):
            try:
                web_context = await search_context(text)
            except Exception:
                logger.exception(
                    "Búsqueda web falló (mención) usuario=%s consulta=%r",
                    message.author.id,
                    text,
                )
            if not web_context:
                logger.info(
                    "Búsqueda web sin resultados (mención) usuario=%s consulta=%r",
                    message.author.id,
                    text,
                )
        chart_prompt = settings.chat_charts_enabled and needs_chart(text)
        override = _detect_provider_override(text)
        provider = override or _choose_provider(text)
        if override:
            text = _strip_provider_override(text)
        logger.info(
            "Router (mención) usuario=%s proveedor=%s override=%s",
            message.author.id,
            provider,
            override,
        )
        messages = _build_messages(text, web_context, chart_prompt)
        fuentes: list[tuple[str, str]] = []
        contexto_libros: list[str] = []
        fragment_ids: list[str] = []
        try:
            async with message.channel.typing():
                async def _on_status(texto: str) -> None:
                    try:
                        await message.channel.send(
                            texto,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except discord.HTTPException:
                        logger.debug("No se pudo enviar estado de tool: %s", texto)

                result = await self._run_tool_loop(
                    messages,
                    provider,
                    fuentes=fuentes,
                    contexto_libros=contexto_libros,
                    fragment_ids=fragment_ids,
                    user_id=message.author.id,
                    on_status=_on_status,
                )
                # Fallback legado: si el modelo no supo responder y no se buscó
                # aún, buscar y reintentar (solo con USE_LEGACY_TRIGGER).
                if (
                    USE_LEGACY_TRIGGER
                    and not web_context
                    and _looks_like_no_answer(result.text)
                ):
                    logger.info(
                        "Respuesta sin datos (mención) usuario=%s; se intenta búsqueda web",
                        message.author.id,
                    )
                    try:
                        web_context = await search_context(text)
                    except Exception:
                        logger.exception(
                            "Búsqueda web de respaldo falló (mención) usuario=%s",
                            message.author.id,
                        )
                    if web_context:
                        messages = _build_messages(
                            text, web_context, chart_prompt
                        )
                        result = await self._run_tool_loop(
                            messages, provider, fuentes=fuentes
                        )
                    else:
                        # Sin resultados: mostrar fallback con lo que haya.
                        items = await search_results(text)
                        if items:
                            fallback = _format_search_fallback(items)
                            await message.reply(
                                fallback,
                                mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                            return
        except AIError as exc:
            logger.warning(
                "Chat no disponible (mención) usuario=%s canal=%s kind=%s: %s",
                message.author.id,
                message.channel.id,
                exc.kind,
                exc,
            )
            await message.reply(
                _ai_error_message(exc),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as exc:
            ref = new_error_ref()
            logger.exception(
                "Error inesperado en chatbot (ref=%s) usuario=%s canal=%s",
                ref,
                message.author.id,
                message.channel.id,
            )
            await report_error(f"chat ref={ref}", exc)
            await message.reply(
                _CHAT_FAILED_MESSAGE,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        logger.info(
            "Chat respondió (mención) usuario=%s canal=%s proveedor=%s modelo=%s",
            message.author.id,
            message.channel.id,
            result.provider,
            result.model,
        )
        logger.info(
            "Uso (mención) proveedor=%s modelo=%s tokens_in=%d tokens_out=%d costo~$%s",
            result.provider,
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            f"{result.cost_usd:.6f}" if result.cost_usd is not None else "n/d",
        )

        result = await self._verificar_citas(
            result,
            messages,
            provider,
            contexto_libros,
            fuentes,
            user_id=message.author.id,
            canal=message.channel.id,
        )
        result.text = _nota_deepseek_off(getattr(result, "text", "") or "")
        if fuentes:
            guardar_fuentes(message.channel.id, message.author.id, fuentes)

        await self._send_answer(
            result,
            lambda chunk, file: message.reply(
                chunk,
                file=file,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
            fuentes=fuentes,
            fragment_ids=fragment_ids,
            include_sources=_pide_fuentes(text),
        )

    # --- Comando /preguntar ----------------------------------------------

    @app_commands.command(
        name="preguntar", description="Hazle una pregunta al chatbot"
    )
    @app_commands.describe(
        texto="Tu pregunta",
        buscar="Buscar en la web antes de responder (opcional)",
        grafica="Permitir que el bot genere una gráfica (opcional)",
    )
    async def preguntar(
        self,
        interaction: discord.Interaction,
        texto: str,
        buscar: bool = False,
        grafica: bool = False,
    ) -> None:
        if not _guild_allowed(interaction.guild):
            await interaction.response.send_message(
                "Este bot solo funciona en servidores autorizados.",
                ephemeral=True,
            )
            return
        if interaction.channel_id is None or not _channel_allowed(
            interaction.channel_id
        ):
            await interaction.response.send_message(
                "El chatbot no está habilitado en este canal.", ephemeral=True
            )
            return
        if not store.enabled:
            await interaction.response.send_message(
                "El chatbot está desactivado.", ephemeral=True
            )
            return
        texto = texto.strip()
        if not texto:
            await interaction.response.send_message(
                "Escribe una pregunta.", ephemeral=True
            )
            return
        # Búsqueda directa en Wikipedia (se revisa antes que "investiga").
        wiki_tema = detect_wiki_intent(texto)
        if wiki_tema:
            respuesta_wiki = await format_wiki_response(wiki_tema)
            await interaction.response.send_message(
                respuesta_wiki, ephemeral=True
            )
            return
        # Interceptar peticiones puras de fuentes/links sin llamar al modelo.
            fuentes_guardadas = obtener_fuentes(
                interaction.channel_id, interaction.user.id
            )
            texto_fuentes = _format_fuentes(fuentes_guardadas or [])
            if not texto_fuentes:
                texto_fuentes = (
                    "No tengo fuentes guardadas de una búsqueda reciente."
                )
            await interaction.response.send_message(
                texto_fuentes, ephemeral=True
            )
            return
        if len(texto) > settings.chat_max_input_chars:
            await interaction.response.send_message(
                f"Tu pregunta supera el máximo de "
                f"{settings.chat_max_input_chars} caracteres.",
                ephemeral=True,
            )
            return

        remaining = self._cooldown_remaining(interaction.user.id)
        if remaining > 0:
            await interaction.response.send_message(
                f"Espera {remaining} s antes de volver a preguntar.",
                ephemeral=True,
            )
            return
        if not _check_daily():
            await interaction.response.send_message(
                "Se alcanzó el límite diario de consultas. Intenta mañana.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        _last_ask[interaction.user.id] = time.monotonic()
        _bump_daily()

        logger.info("Proveedores permitidos: %s", _proveedores_permitidos())
        logger.info(
            "Biblioteca: %s",
            "activada" if biblioteca_activa() else "desactivada",
        )
        logger.info(
            "Pregunta (/preguntar) usuario=%s canal=%s: %s",
            interaction.user.id,
            interaction.channel_id,
            texto,
        )

        web_context = ""
        if buscar:
            # Búsqueda explícita: formato compacto (título, snippet, URL).
            try:
                web_context = await buscar_web(
                    texto,
                    n=4,
                    lang=_detect_lang(texto),
                    mexico=_is_mexico_query(texto),
                )
            except Exception:
                logger.exception(
                    "buscar_web falló (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
                web_context = ""
        elif USE_LEGACY_TRIGGER and needs_web_search(texto):
            try:
                web_context = await search_context(texto)
            except Exception:
                logger.exception(
                    "Búsqueda web falló (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
            if not web_context:
                logger.info(
                    "Búsqueda web sin resultados (/preguntar) usuario=%s consulta=%r",
                    interaction.user.id,
                    texto,
                )
        chart_prompt = settings.chat_charts_enabled and (
            grafica or needs_chart(texto)
        )
        override = _detect_provider_override(texto)
        provider = override or _choose_provider(texto)
        if override:
            texto = _strip_provider_override(texto)
        logger.info(
            "Router (/preguntar) usuario=%s proveedor=%s override=%s",
            interaction.user.id,
            provider,
            override,
        )
        messages = _build_messages(texto, web_context, chart_prompt)
        fuentes: list[tuple[str, str]] = []
        contexto_libros: list[str] = []
        fragment_ids: list[str] = []
        try:
            async def _on_status(texto: str) -> None:
                try:
                    await interaction.followup.send(
                        texto,
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except discord.HTTPException:
                    logger.debug("No se pudo enviar estado de tool: %s", texto)

            result = await self._run_tool_loop(
                messages,
                provider,
                fuentes=fuentes,
                contexto_libros=contexto_libros,
                fragment_ids=fragment_ids,
                user_id=interaction.user.id,
                on_status=_on_status,
            )
            # Fallback legado: si el modelo no supo responder y no se buscó
            # aún, buscar y reintentar (solo con USE_LEGACY_TRIGGER).
            if (
                USE_LEGACY_TRIGGER
                and not web_context
                and _looks_like_no_answer(result.text)
            ):
                logger.info(
                    "Respuesta sin datos (/preguntar) usuario=%s; se intenta búsqueda web",
                    interaction.user.id,
                )
                try:
                    web_context = await search_context(texto)
                except Exception:
                    logger.exception(
                        "Búsqueda web de respaldo falló (/preguntar) usuario=%s",
                        interaction.user.id,
                    )
                if web_context:
                    messages = _build_messages(
                        texto, web_context, chart_prompt
                    )
                    result = await self._run_tool_loop(
                        messages, provider, fuentes=fuentes
                    )
                else:
                    items = await search_results(texto)
                    if items:
                        fallback = _format_search_fallback(items)
                        await interaction.followup.send(
                            fallback,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        return
        except AIError as exc:
            logger.warning(
                "Chat no disponible (/preguntar) usuario=%s canal=%s "
                "kind=%s: %s",
                interaction.user.id,
                interaction.channel_id,
                exc.kind,
                exc,
            )
            await interaction.followup.send(
                _ai_error_message(exc), ephemeral=True
            )
            return
        except Exception as exc:
            ref = new_error_ref()
            logger.exception(
                "Error inesperado en /preguntar (ref=%s) usuario=%s canal=%s",
                ref,
                interaction.user.id,
                interaction.channel_id,
            )
            await report_error(f"chat ref={ref}", exc)
            await interaction.followup.send(
                _CHAT_FAILED_MESSAGE, ephemeral=True
            )
            return

        logger.info(
            "Chat respondió (/preguntar) usuario=%s canal=%s proveedor=%s modelo=%s",
            interaction.user.id,
            interaction.channel_id,
            result.provider,
            result.model,
        )
        logger.info(
            "Uso (/preguntar) proveedor=%s modelo=%s tokens_in=%d tokens_out=%d costo~$%s",
            result.provider,
            result.model,
            result.prompt_tokens,
            result.completion_tokens,
            f"{result.cost_usd:.6f}" if result.cost_usd is not None else "n/d",
        )

        result = await self._verificar_citas(
            result,
            messages,
            provider,
            contexto_libros,
            fuentes,
            user_id=interaction.user.id,
            canal=interaction.channel_id,
        )
        result.text = _nota_deepseek_off(getattr(result, "text", "") or "")
        if fuentes:
            guardar_fuentes(
                interaction.channel_id, interaction.user.id, fuentes
            )

        await self._send_answer(
            result,
            lambda chunk, file: interaction.followup.send(
                chunk,
                file=file,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
            fuentes=fuentes,
            fragment_ids=fragment_ids,
            include_sources=_pide_fuentes(texto),
        )

    async def _ask(
        self,
        messages: list[dict[str, Any]],
        preferred_provider: str | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        if self.session is None or self.chain is None:
            raise AIError("Sesión no inicializada")
        return await _ask(
            self.chain,
            self.session,
            messages,
            preferred_provider,
            tools=tools,
        )

    async def _run_tool_loop(
        self,
        messages: list[dict[str, Any]],
        preferred_provider: str | None,
        fuentes: list[tuple[str, str]] | None = None,
        contexto_libros: list[str] | None = None,
        fragment_ids: list[str] | None = None,
        user_id: int = 0,
        on_status: Callable[[str], Awaitable[None]] | None = None,
    ) -> Any:
        """Bucle de function calling: hasta `_MAX_TOOL_ROUNDS` rondas.

        Delegado a `chatbot.tool_loop._run_tool_loop`; se conserva como
        método para no romper llamadas existentes ni mocks de pruebas.
        """
        if self.session is None or self.chain is None:
            raise AIError("Sesión no inicializada")
        return await _run_tool_loop(
            self.chain,
            self.session,
            messages,
            preferred_provider,
            fuentes=fuentes,
            contexto_libros=contexto_libros,
            fragment_ids=fragment_ids,
            user_id=user_id,
            on_status=on_status,
        )

    async def _verificar_citas(
        self,
        result: Any,
        messages: list[dict[str, Any]],
        provider: str | None,
        contexto_libros: list[str],
        fuentes: list[tuple[str, str]],
        user_id: int,
        canal: int | None,
    ) -> Any:
        """Verifica que las citas largas de la respuesta existan en el contexto.

        - Si no hay contexto de libros o no hay citas largas, devuelve `result`
          sin cambios.
        - Si alguna cita no aparece en el contexto, reintenta UNA vez pidiendo
          al modelo que use solo texto literal de los fragmentos.
        - Si el reintento también falla, añade el aviso "⚠️ cita no verificada"
          al texto de la respuesta.
        - Registra el resultado en el log.
        """
        if not biblioteca_activa() or not contexto_libros:
            return result
        contexto = "\n\n".join(contexto_libros)
        texto = getattr(result, "text", "") or ""
        if cita_valida(texto, contexto):
            logger.info(
                "Citas verificadas OK usuario=%s canal=%s",
                user_id,
                canal,
            )
            return result

        logger.warning(
            "Cita no verificada en la primera respuesta usuario=%s canal=%s; "
            "reintentando con instrucción estricta.",
            user_id,
            canal,
        )
        # Reintento: añadir instrucción al final del prompt del sistema.
        retry_messages = list(messages)
        if retry_messages and retry_messages[0].get("role") == "system":
            retry_messages[0] = {
                "role": "system",
                "content": (
                    retry_messages[0].get("content", "")
                    + "\n\nIMPORTANTE: tu respuesta anterior contenía una "
                    "cita que NO aparece literalmente en los fragmentos "
                    "devueltos por buscar_libros. Vuelve a responder usando "
                    "SOLO texto literal de esos fragmentos entre comillas. "
                    "Si no encuentras la frase exacta, dilo claramente."
                ),
            }
        try:
            retry_result = await self._run_tool_loop(
                retry_messages,
                provider,
                fuentes=fuentes,
                contexto_libros=contexto_libros,
            )
        except Exception as exc:
            logger.warning(
                "Reintento de verificación de citas falló usuario=%s canal=%s: %s",
                user_id,
                canal,
                exc,
            )
            retry_result = None

        if retry_result is not None:
            retry_text = getattr(retry_result, "text", "") or ""
            if cita_valida(retry_text, contexto):
                logger.info(
                    "Citas verificadas OK tras reintento usuario=%s canal=%s",
                    user_id,
                    canal,
                )
                return retry_result
            logger.warning(
                "Cita sigue sin verificarse tras reintento usuario=%s canal=%s",
                user_id,
                canal,
            )
            result = retry_result

        # Aviso final: añadir al texto de la respuesta.
        aviso = "\n\n⚠️ cita no verificada"
        try:
            result.text = (getattr(result, "text", "") or "") + aviso
        except Exception:
            pass
        return result

    async def _send_answer(
        self,
        result: Any,
        send: Callable[[str, discord.File | None], Awaitable[None]],
        fuentes: list[tuple[str, str]] | None = None,
        fragment_ids: list[str] | None = None,
        include_sources: bool = False,
    ) -> None:
        """Envía la respuesta del modelo troceada, con gráfica opcional.

        `send` recibe (texto, archivo) y se encarga de publicarlo (reply o
        followup). La gráfica se adjunta al último trozo y se borra siempre.

        Si `include_sources` es True y `fuentes` tiene elementos, se añade al
        final una sección "**Fuentes**" sin duplicados (construida por código,
        no por el modelo).
        """
        answer = (result.text or "").strip() or _EMPTY_ANSWER_MESSAGE
        chart_path = None
        # Siempre extraer el bloque ```chart``` para que no se filtre al texto,
        # aunque las gráficas estén desactivadas.
        answer, spec = extract_chart_spec(answer)
        # Discord no renderiza tablas markdown: convertirlas antes de enviar.
        answer = quitar_tablas(answer)
        if getattr(result, "truncated", False):
            answer = f"{answer}\n\n_(respuesta recortada)_"
        if include_sources and fuentes:
            fuentes_block = _format_fuentes(fuentes)
            if fuentes_block:
                answer = f"{answer}\n\n{fuentes_block}"
        if fragment_ids and biblioteca_activa():
            ids_block = _format_fragment_ids(fragment_ids)
            if ids_block:
                answer = f"{answer}\n\n{ids_block}"
        if spec is not None and settings.chat_charts_enabled:
            chart_path = await render_chart(spec)
        footer = _cost_footer(result)
        model = getattr(result, "model", None)
        meta = [part for part in (footer, f"-# {model}" if model else "") if part]
        if meta:
            answer = answer.rstrip() + "\n" + "\n".join(meta)
        # El pie va dentro del texto antes de trocear: así ningún chunk
        # supera el límite de Discord al añadirlo después.
        chunks = _split_message(answer)
        if not chunks:
            chunks = [_EMPTY_ANSWER_MESSAGE]
        try:
            for i, chunk in enumerate(chunks):
                file = None
                if chart_path is not None and i == len(chunks) - 1:
                    file = discord.File(str(chart_path), filename="grafica.png")
                await send(chunk, file)
        finally:
            if chart_path is not None:
                try:
                    chart_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _cooldown_remaining(user_id: int) -> int:
        cooldown = settings.chat_cooldown_seconds
        if cooldown <= 0:
            return 0
        last = _last_ask.get(user_id, 0.0)
        elapsed = time.monotonic() - last
        if elapsed >= cooldown:
            return 0
        return int(cooldown - elapsed) + 1

    # --- Grupo /chat ------------------------------------------------------

    chat_group = app_commands.Group(
        name="chat", description="Gestiona el chatbot"
    )

    @chat_group.command(name="activar", description="Activa el chatbot")
    async def activar(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await store.set_enabled(True)
        await interaction.response.send_message(
            "Chatbot **activado**.", ephemeral=True
        )

    @chat_group.command(name="desactivar", description="Desactiva el chatbot")
    async def desactivar(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await store.set_enabled(False)
        await interaction.response.send_message(
            "Chatbot **desactivado**.", ephemeral=True
        )

    @chat_group.command(
        name="costo", description="Costo estimado de hoy (solo admins)"
    )
    async def costo(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        usage = daily_usage()
        if not usage:
            await interaction.response.send_message(
                "Sin uso registrado hoy.", ephemeral=True
            )
            return
        lines = [f"**Uso de hoy ({_today()})**"]
        total_cost = 0.0
        for provider, data in sorted(usage.items()):
            cost = data.get("cost_usd", 0.0)
            total_cost += cost
            lines.append(
                f"• **{provider}**: {int(data['calls'])} llamadas · "
                f"{int(data['prompt_tokens'])} in / "
                f"{int(data['completion_tokens'])} out · ~${cost:.6f}"
            )
        lines.append(f"\n**Total estimado: ~${total_cost:.6f}**")
        await interaction.response.send_message(
            "\n".join(lines), ephemeral=True
        )

    @chat_group.command(
        name="limpiar",
        description="(Obsoleto) El chatbot ya no guarda memoria de conversación",
    )
    async def limpiar(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            "El chatbot ya no guarda memoria de conversación: cada mensaje "
            "se responde de forma independiente.",
            ephemeral=True,
        )

    @app_commands.command(
        name="wiki",
        description="Busca un tema en Wikipedia en español",
    )
    @app_commands.describe(tema="Tema a buscar en Wikipedia")
    async def wiki(
        self, interaction: discord.Interaction, tema: str
    ) -> None:
        if not _guild_allowed(interaction.guild):
            await interaction.response.send_message(
                "Este bot solo funciona en servidores autorizados.",
                ephemeral=True,
            )
            return
        tema = tema.strip()
        if not tema:
            await interaction.response.send_message(
                "Escribe un tema para buscar en Wikipedia.", ephemeral=True
            )
            return
        await interaction.response.defer()
        _, respuesta = await fetch_wiki_article(tema)
        await interaction.followup.send(
            respuesta,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(
        name="fecha",
        description="Muestra la fecha y hora actual del sistema",
    )
    async def fecha(self, interaction: discord.Interaction) -> None:
        now = time.localtime()
        fecha = current_date_es()
        hora = time.strftime("%H:%M:%S", now)
        zona = time.strftime("%Z", now) or "hora local"
        await interaction.response.send_message(
            f"**Fecha del sistema:** {fecha}\n"
            f"**Hora:** {hora} ({zona})",
            ephemeral=True,
        )

    # --- Grupo /tavily ----------------------------------------------------

    tavily_group = app_commands.Group(
        name="tavily", description="Búsqueda, extracción e investigación con Tavily"
    )

    @tavily_group.command(name="buscar", description="Busca en la web con Tavily")
    async def tavily_buscar(
        self, interaction: discord.Interaction, query: str
    ) -> None:
        from ai.web_search.tavily import TavilyError, tavily_search

        await interaction.response.defer(ephemeral=True)
        try:
            results = await tavily_search(query)
        except TavilyError as exc:
            await interaction.followup.send(
                f"Tavily falló: {exc}", ephemeral=True
            )
            return
        if not results:
            await interaction.followup.send(
                "Sin resultados.", ephemeral=True
            )
            return
        lines = []
        for r in results[:5]:
            title = r.get("title") or "(sin título)"
            href = r.get("href") or ""
            body = (r.get("body") or "")[:200]
            lines.append(f"**{title}**\n{href}\n{body}") if False else lines.append(f"**{title}**\n{href}\n{body}")
        await interaction.followup.send(
            "\n\n".join(lines)[:1900], ephemeral=True
        )

    @tavily_group.command(
        name="extraer", description="Extrae contenido de URLs con Tavily"
    )
    async def tavily_extraer(
        self, interaction: discord.Interaction, urls: str
    ) -> None:
        from ai.web_search.tavily import TavilyError, tavily_extract

        url_list = [u.strip() for u in urls.split() if u.strip()][:20]
        if not url_list:
            await interaction.response.send_message(
                "Pasa al menos una URL.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            data = await tavily_extract(url_list)
        except TavilyError as exc:
            await interaction.followup.send(
                f"Tavily falló: {exc}", ephemeral=True
            )
            return
        results = data.get("results") or []
        if not results:
            await interaction.followup.send(
                "Sin contenido extraído.", ephemeral=True
            )
            return
        lines = []
        for r in results[:5]:
            url = r.get("url") or ""
            content = (r.get("raw_content") or "")[:400]
            lines.append(f"**{url}**\n{content}")
        await interaction.followup.send(
            "\n\n".join(lines)[:1900], ephemeral=True
        )

    @tavily_group.command(
        name="rastrear", description="Rastrea un sitio con Tavily (solo admins)"
    )
    async def tavily_rastrear(
        self,
        interaction: discord.Interaction,
        url: str,
        limit: int = 10,
        depth: int = 2,
    ) -> None:
        from ai.web_search.tavily import TavilyError, tavily_crawl

        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            data = await tavily_crawl(url, limit=limit, max_depth=depth)
        except TavilyError as exc:
            await interaction.followup.send(
                f"Tavily falló: {exc}", ephemeral=True
            )
            return
        results = data.get("results") or []
        await interaction.followup.send(
            f"Rastreadas {len(results)} páginas desde {url}.",
            ephemeral=True,
        )

    @tavily_group.command(
        name="investigar",
        description="Investigación profunda con streaming (solo admins)",
    )
    async def tavily_investigar(
        self, interaction: discord.Interaction, query: str
    ) -> None:
        from ai.web_search.tavily import (
            TavilyError,
            TavilyRateLimitError,
            tavily_research,
        )

        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        buffer = ""
        last_edit = 0.0
        try:
            stream = await tavily_research(query, stream=True)
            async for chunk in stream:  # type: ignore[union-attr]
                text = ""
                if isinstance(chunk, dict):
                    text = (
                        chunk.get("content")
                        or chunk.get("delta")
                        or chunk.get("text")
                        or ""
                    )
                if not text:
                    continue
                buffer += text
                now = time.monotonic()
                if now - last_edit >= 1.5:
                    last_edit = now
                    try:
                        await interaction.edit_original_response(
                            content=buffer[:1900]
                        )
                    except discord.HTTPException:
                        pass
            if buffer:
                await interaction.edit_original_response(
                    content=buffer[:1900]
                )
            else:
                await interaction.edit_original_response(
                    content="Investigación completada sin contenido."
                )
        except TavilyRateLimitError:
            await interaction.edit_original_response(
                content="Cuota de Tavily agotada (429)."
            )
        except TavilyError as exc:
            await interaction.edit_original_response(
                content=f"Tavily falló: {exc}"
            )
        except Exception as exc:
            logger.exception("Error en /tavily investigar")
            await interaction.edit_original_response(
                content=f"Error inesperado: {type(exc).__name__}"
            )

    @chat_group.command(name="estado", description="Estado del chatbot")
    async def estado(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
            )
            return
        if self.chain is None:
            await interaction.response.send_message(
                "El chatbot no está inicializado.", ephemeral=True
            )
            return
        status = self.chain.status()
        estado_global = "activado" if store.enabled else "desactivado"
        last = (
            f"{status['last_provider']}:{status['last_model']}"
            if status["last_provider"]
            else "ninguno todavía"
        )
        paused = ", ".join(status["paused"]) or "ninguno"
        disabled = ", ".join(status["disabled"]) or "ninguno"
        await interaction.response.send_message(
            f"Interruptor global: **{estado_global}**\n"
            f"Último proveedor que respondió: **{last}**\n"
            f"En pausa: {paused}\n"
            f"Desactivados: {disabled}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Chat(bot))
