        memory = _get_memory(interaction.channel_id, interaction.user.id)
        web_context = ""
        if buscar or needs_web_search(texto):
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
        messages = _build_messages(memory, texto, web_context, chart_prompt)
        try:
            result = await self._ask(messages)
            # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
            if not web_context and _looks_like_no_answer(result.text):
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
                        memory, texto, web_context, chart_prompt
                    )
                    result = await self._ask(messages)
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
                "Chat no disponible (/preguntar) usuario=%s canal=%s: %s",
                interaction.user.id,
                interaction.channel_id,
                exc,
            )
            await interaction.followup.send(
                _CHAT_FAILED_MESSAGE, ephemeral=True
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

        memory.turns.append(_Turn(role="user", content=texto))
        memory.turns.append(_Turn(role="assistant", content=result.text))
        memory.last_used = time.monotonic()

        await self._send_answer(
            result,
            lambda chunk, file: interaction.followup.send(
                chunk,
                file=file,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )

    async def _ask(self, messages: list[dict[str, str]]):
        if self.session is None:
            raise AIError("Sesión no inicializada")
        return await asyncio.wait_for(
            self.chain.ask(messages, self.session),
            timeout=settings.ai_timeout_seconds * 2 + 5,
        )

    async def _send_answer(
        self,
        result,
        send: Callable[[str, discord.File | None], Awaitable[None]],
    ) -> None:
        """Envía la respuesta del modelo troceada, con gráfica opcional.

        `send` recibe (texto, archivo) y se encarga de publicarlo (reply o
        followup). La gráfica se adjunta al último trozo y se borra siempre.
        """
        answer = (result.text or "").strip() or _EMPTY_ANSWER_MESSAGE
        chart_path = None
        if settings.chat_charts_enabled:
            answer, spec = extract_chart_spec(answer)
            if spec is not None:
                chart_path = await render_chart(spec)
        chunks = _split_message(answer)
        if not chunks:
            chunks = [_EMPTY_ANSWER_MESSAGE]
        footer = _cost_footer(result)
        if footer:
            chunks[-1] = chunks[-1] + footer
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

    @chat_group.command(name="estado", description="Estado del chatbot")
    async def estado(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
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
"""Cog del chatbot: mención directa y comando /preguntar."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from ai.charts import extract_chart_spec, needs_chart, render_chart
from ai.client import AIError, daily_usage
from ai.web_search import needs_web_search, search_context, search_results
from config import settings
from utils.chat_store import ChatStore
from utils.errors import new_error_ref, report_error

logger = logging.getLogger(__name__)

store = ChatStore()

# --- Constantes ------------------------------------------------------------

_EMPTY_ANSWER_MESSAGE = "No tengo una respuesta para eso."
_CHAT_FAILED_MESSAGE = (
    "El chatbot no está disponible en este momento. Intenta más tarde."
)
_MAX_MESSAGE_CHARS = 1900  # margen bajo el límite de 2000 de Discord
_MEMORY_TTL_S = 1800  # 30 min
_MEMORY_MAX_TURNS = 12
_MEMORY_MAX_CHANNELS = 200

# --- Estado en memoria -----------------------------------------------------

@dataclass
class _Turn:
    role: str
    content: str


@dataclass
class _Memory:
    turns: list[_Turn] = field(default_factory=list)
    last_used: float = 0.0


_memories: dict[tuple[int, int], _Memory] = {}
_last_ask: dict[int, float] = {}
_daily_count: dict[str, int] = {}


# --- Helpers ---------------------------------------------------------------

def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _get_memory(channel_id: int, user_id: int) -> _Memory:
    key = (channel_id, user_id)
    mem = _memories.get(key)
    if mem is None:
        mem = _Memory()
        _memories[key] = mem
    mem.last_used = time.monotonic()
    return mem


def _prune_memories() -> None:
    now = time.monotonic()
    expired = [
        k for k, m in _memories.items() if now - m.last_used > _MEMORY_TTL_S
    ]
    for k in expired:
        _memories.pop(k, None)
    if len(_memories) > _MEMORY_MAX_CHANNELS:
        ordered = sorted(_memories.items(), key=lambda kv: kv[1].last_used)
        for k, _ in ordered[: len(_memories) - _MEMORY_MAX_CHANNELS]:
            _memories.pop(k, None)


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


def _is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id in settings.admin_user_ids:
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _split_message(text: str) -> list[str]:
    """Trocea un texto largo en chunks que caben en un mensaje de Discord."""
    if len(text) <= _MAX_MESSAGE_CHARS:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= _MAX_MESSAGE_CHARS:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, _MAX_MESSAGE_CHARS)
        if cut <= 0:
            cut = remaining.rfind(" ", 0, _MAX_MESSAGE_CHARS)
        if cut <= 0:
            cut = _MAX_MESSAGE_CHARS
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


def _cost_footer(result: Any) -> str:
    if result.cost_usd is None:
        return ""
    return f"\n\n*~${result.cost_usd:.6f} · {result.provider}:{result.model}*"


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


def _format_search_fallback(items: list[dict[str, Any]]) -> str:
    lines = ["No pude responder directamente, pero encontré esto:"]
    for i, it in enumerate(items[:5], start=1):
        title = it.get("title") or "(sin título)"
        href = it.get("href") or ""
        lines.append(f"{i}. [{title}]({href})")
    return "\n".join(lines)


def _build_messages(
    memory: _Memory,
    user_text: str,
    web_context: str,
    chart_prompt: bool,
) -> list[dict[str, str]]:
    system_parts = [settings.chat_system_prompt]
    if web_context:
        system_parts.append(
            "Contexto de búsqueda web (úsalo si es relevante):\n" + web_context
        )
    if chart_prompt:
        system_parts.append(
            "Si la respuesta se beneficia de una gráfica, incluye un bloque "
            "```chart ... ``` con la especificación."
        )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": "\n\n".join(system_parts)}
    ]
    for turn in memory.turns[-_MEMORY_MAX_TURNS:]:
        messages.append({"role": turn.role, "content": turn.content})
    messages.append({"role": "user", "content": user_text})
    return messages


# --- Cog -------------------------------------------------------------------

class Chat(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.session: Any = None
        self.chain: Any = None

    async def cog_load(self) -> None:
        # La sesión y la cadena se inicializan en el bot; aquí solo se guardan.
        self.session = getattr(self.bot, "http_session", None)
        self.chain = getattr(self.bot, "ai_chain", None)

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

        text = message.content
        for mention in message.mentions:
            text = text.replace(f"<@{mention.id}>", "")
            text = text.replace(f"<@!{mention.id}>", "")
        text = text.strip()
        if not text:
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
        _prune_memories()

        logger.info(
            "Pregunta (mención) usuario=%s canal=%s: %s",
            message.author.id,
            message.channel.id,
            text,
        )

        memory = _get_memory(message.channel.id, message.author.id)
        web_context = ""
        if needs_web_search(text):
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
        messages = _build_messages(memory, text, web_context, chart_prompt)
        try:
            async with message.channel.typing():
                result = await self._ask(messages)
                # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
                if not web_context and _looks_like_no_answer(result.text):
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
                            memory, text, web_context, chart_prompt
                        )
                        result = await self._ask(messages)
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
                "Chat no disponible (mención) usuario=%s canal=%s: %s",
                message.author.id,
                message.channel.id,
                exc,
            )
            await message.reply(
                _CHAT_FAILED_MESSAGE,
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

        memory.turns.append(_Turn(role="user", content=text))
        memory.turns.append(_Turn(role="assistant", content=result.text))
        memory.last_used = time.monotonic()

        await self._send_answer(
            result,
            lambda chunk, file: message.reply(
                chunk,
                file=file,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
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
        _prune_memories()

        logger.info(
            "Pregunta (/preguntar) usuario=%s canal=%s: %s",
            interaction.user.id,
            interaction.channel_id,
            texto,
        )

        memory = _get_memory(interaction.channel_id, interaction.user.id)
        web_context = ""
        if buscar or needs_web_search(texto):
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
        messages = _build_messages(memory, texto, web_context, chart_prompt)
        try:
            result = await self._ask(messages)
            # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
            if not web_context and _looks_like_no_answer(result.text):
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
                        memory, texto, web_context, chart_prompt
                    )
                    result = await self._ask(messages)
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
                "Chat no disponible (/preguntar) usuario=%s canal=%s: %s",
                interaction.user.id,
                interaction.channel_id,
                exc,
            )
            await interaction.followup.send(
                _CHAT_FAILED_MESSAGE, ephemeral=True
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

        memory.turns.append(_Turn(role="user", content=texto))
        memory.turns.append(_Turn(role="assistant", content=result.text))
        memory.last_used = time.monotonic()

        await self._send_answer(
            result,
            lambda chunk, file: interaction.followup.send(
                chunk,
                file=file,
                allowed_mentions=discord.AllowedMentions.none(),
            ),
        )

    async def _ask(self, messages: list[dict[str, str]]) -> Any:
        if self.session is None:
            raise AIError("Sesión no inicializada")
        return await asyncio.wait_for(
            self.chain.ask(messages, self.session),
            timeout=settings.ai_timeout_seconds * 2 + 5,
        )

    async def _send_answer(
        self,
        result: Any,
        send: Callable[[str, discord.File | None], Awaitable[None]],
    ) -> None:
        """Envía la respuesta del modelo troceada, con gráfica opcional.

        `send` recibe (texto, archivo) y se encarga de publicarlo (reply o
        followup). La gráfica se adjunta al último trozo y se borra siempre.
        """
        answer = (result.text or "").strip() or _EMPTY_ANSWER_MESSAGE
        chart_path = None
        if settings.chat_charts_enabled:
            answer, spec = extract_chart_spec(answer)
            if spec is not None:
                chart_path = await render_chart(spec)
        chunks = _split_message(answer)
        if not chunks:
            chunks = [_EMPTY_ANSWER_MESSAGE]
        footer = _cost_footer(result)
        if footer:
            chunks[-1] = chunks[-1] + footer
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

    @chat_group.command(name="estado", description="Estado del chatbot")
    async def estado(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(
                "Solo administradores pueden usar este comando.",
                ephemeral=True,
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
