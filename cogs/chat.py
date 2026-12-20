"""Cog del chatbot: /preguntar y respuestas a menciones."""
import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from ai.client import (
    AIChain,
    AIError,
    AI_UNAVAILABLE_MESSAGE,
    daily_usage,
)
from ai.charts import extract_chart_spec, needs_chart, render_chart
from ai.web_search import (
    fetch_url_context,
    needs_web_search,
    search_context,
    search_results,
)
```

cogs/chat.py
```python
<<<<<<< SEARCH
def _has_video_url(text: str) -> bool:
from config import settings
from media.downloader import _host_allowed
from utils.chat_store import store
from utils.errors import UNEXPECTED_ERROR_MESSAGE, new_error_ref, report_error
from utils.menciones import clasificar_mencion

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
_MAX_OUTPUT_CHARS = 3900
_MEMORY_TURNS = 6
_MEMORY_TTL_S = 15 * 60

# Mensaje mostrado si la respuesta llega vacía o no se puede mostrar.
_EMPTY_ANSWER_MESSAGE = (
    "⚠️ La respuesta llegó vacía o no se pudo mostrar. Intenta de nuevo."
)

# Mensaje corto cuando el chat falla o está desactivado.
_CHAT_FAILED_MESSAGE = "No pude responder ahora, intenta de nuevo."

# Frases que indican que el modelo no supo responder y conviene buscar en web.
_NO_ANSWER_HINTS = (
    "no tengo información",
    "no tengo informacion",
    "no cuento con información",
    "no cuento con informacion",
    "no dispongo de información",
    "no dispongo de informacion",
    "no puedo acceder a internet",
    "no tengo acceso a internet",
    "no tengo datos",
    "no sé",
    "no se",
    "no estoy seguro",
    "no puedo responder",
    "no puedo ayudarte con eso",
    "no tengo conocimiento",
    "mi conocimiento llega hasta",
    "mi información llega hasta",
    "mi informacion llega hasta",
    "hasta mi última actualización",
    "hasta mi ultima actualizacion",
    "no puedo verificar",
    "no puedo confirmar",
    "no tengo noticias",
    "no tengo información sobre",
    "no tengo informacion sobre",
)


def _looks_like_no_answer(text: str) -> bool:
    """True si la respuesta del modelo sugiere que no supo contestar."""
    lowered = (text or "").lower()
    return any(hint in lowered for hint in _NO_ANSWER_HINTS)


def _format_search_fallback(items: list[dict[str, str]]) -> str:
    """Construye el mensaje 'no entendí tu pregunta pero buscando encontré esto'."""
    lines = ["No entendí tu pregunta, pero buscando en internet encontré esto:"]
    for i, item in enumerate(items[:5], start=1):
        title = item.get("title") or "(sin título)"
        href = item.get("href") or ""
        source = item.get("source") or ""
        date = item.get("date") or ""
        meta = " · ".join(p for p in (source, date) if p)
        line = f"**{i}.** {title}"
        if meta:
            line += f" _({meta})_"
        if href:
            line += f"\n{href}"
        lines.append(line)
    return "\n".join(lines)

# Tamaño máximo por mensaje al dividir respuestas largas.
_CHUNK_SIZE = 1900

# Cooldown por usuario (monotonic).
_last_ask: dict[int, float] = {}
# Contador diario global (UTC).
_daily_count: dict[str, int] = {}


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _check_daily() -> bool:
    today = _today()
    if _daily_count.get("date") != today:
        _daily_count.clear()
        _daily_count["date"] = today
        _daily_count["count"] = 0
    return int(_daily_count.get("count", 0)) < settings.chat_daily_limit


def _bump_daily() -> None:
    _daily_count["count"] = int(_daily_count.get("count", 0)) + 1


def _is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id in settings.admin_user_ids:
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.manage_guild)


def _guild_allowed(guild: Optional[discord.Guild]) -> bool:
    if guild is None:
        return False
    if not settings.allowed_guild_ids:
        return True
    return guild.id in settings.allowed_guild_ids


def _channel_allowed(channel_id: int) -> bool:
    if not settings.chat_channel_ids:
        return True
    return channel_id in settings.chat_channel_ids


async def _resolve_reply_context(message: discord.Message) -> str:
    """Si el mensaje es una respuesta a otro, devuelve un bloque con su texto.

    Se usa para que el modelo tenga contexto cuando el usuario responde a un
    mensaje previo (típicamente del propio bot).
    """
    ref = message.reference
    if ref is None:
        return ""
    target: discord.Message | None = None
    if isinstance(ref.resolved, discord.Message):
        target = ref.resolved
    elif ref.message_id is not None:
        try:
            target = await message.channel.fetch_message(ref.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return ""
    if target is None:
        return ""
    content = (target.content or "").strip()
    if not content:
        return ""
    author = target.author.display_name if target.author else "desconocido"
    # Recorta para no inflar el prompt.
    if len(content) > 1500:
        content = content[:1500] + "…"
    return f"[Mensaje al que respondes — {author}]\n{content}"


def _has_video_url(text: str) -> bool:
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:!?)]}\"'")
        try:
            from urllib.parse import urlparse

            host = urlparse(url).hostname
        except ValueError:
            continue
        if host and _host_allowed(host):
            return True
    return False


@dataclass
class _Turn:
    role: str
    content: str


@dataclass
class _Memory:
    turns: deque[_Turn] = field(default_factory=lambda: deque(maxlen=_MEMORY_TURNS * 2))
    last_used: float = field(default_factory=time.monotonic)


_memories: dict[tuple[int, int], _Memory] = {}


def _get_memory(channel_id: int, user_id: int) -> _Memory:
    key = (channel_id, user_id)
    mem = _memories.get(key)
    now = time.monotonic()
    if mem is not None and now - mem.last_used > _MEMORY_TTL_S:
        _memories.pop(key, None)
        mem = None
    if mem is None:
        mem = _Memory()
        _memories[key] = mem
    mem.last_used = now
    return mem


def _prune_memories() -> None:
    now = time.monotonic()
    expired = [k for k, m in _memories.items() if now - m.last_used > _MEMORY_TTL_S]
    for k in expired:
        _memories.pop(k, None)


_CHART_PROMPT = (
    "\n\nSi el usuario pide una gráfica, responde con un bloque de código "
    "```chart``` que contenga SOLO un objeto JSON con esta forma:\n"
    '{"type": "bar|line|pie", "title": "...", "xlabel": "...", '
    '"ylabel": "...", "labels": ["..."], "values": [1, 2, 3]}\n'
    "Reglas: labels y values con la misma longitud (máx. 50 puntos), "
    "values numéricos finitos, en 'pie' sin negativos. "
    "Puedes acompañar el bloque con una breve explicación en texto."
)


def _build_messages(
    memory: _Memory,
    user_text: str,
    web_context: str = "",
    chart_prompt: bool = False,
) -> list[dict[str, str]]:
    system = settings.chat_system_prompt
    if web_context:
        system = (
            system
            + "\n\nResultados de búsqueda web (tiempo real):\n\n"
            + web_context
            + "\n\nUsa estos resultados para responder. Cita con [n]. "
            "Los resultados numerados [n] con título, fuente y fecha son "
            "noticias concretas: úsalas directamente como titulares. "
            "Si los extractos incluyen líneas con •, son titulares "
            "extraídos de la página: úsalos también. "
            "No digas que no puedes buscar en internet: ya lo hiciste. "
            "Solo si de verdad no hay ningún titular concreto, dilo en una "
            "frase y ofrece buscar un tema más específico; nunca rellenes "
            "con descripciones de portales."
        )
    else:
        system = (
            system
            + "\n\nNo se ejecutó búsqueda web para esta pregunta. Si el "
            "usuario pide información actual, sugiérele el prefijo 'busca' "
            "o /preguntar con buscar activado."
        )
    if chart_prompt:
        system = system + _CHART_PROMPT
    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    for turn in memory.turns:
        messages.append({"role": turn.role, "content": turn.content})
    messages.append({"role": "user", "content": user_text})
    return messages


_BUSCA_PREFIX_RE = re.compile(r"^\s*busca(?:r)?\s*[:,-]?\s*", re.IGNORECASE)


def _extract_search_query(text: str) -> str | None:
    """Devuelve la consulta si el texto empieza con 'busca'/'buscar'; si no, None.

    Se conserva el texto completo (sin el prefijo) como consulta: recortar
    demasiado produce consultas vagas que DDG no resuelve bien.
    """
    match = _BUSCA_PREFIX_RE.match(text)
    if not match:
        return None
    rest = text[match.end():].strip()
    return rest or None


def _cost_footer(result) -> str:
    """Línea corta con tokens y costo estimado, o vacío si no hay tarifa."""
    if result.cost_usd is None:
        return ""
    return (
        f"\n\n-# {result.provider_label or result.provider} · "
        f"{result.prompt_tokens} in / {result.completion_tokens} out · "
        f"~${result.cost_usd:.6f}"
    )


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _split_message(text: str, limit: int = _CHUNK_SIZE) -> list[str]:
    """Divide un texto en trozos <= limit, cortando por saltos de línea o espacios."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class Chat(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None
        self.chain = AIChain()

    async def cog_load(self) -> None:
        await store.load()
        self.session = aiohttp.ClientSession()

    async def cog_unload(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None

    # --- Listener de menciones -------------------------------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        try:
            await self._handle_mention(message)
        except Exception:
            logger.exception(
                "Error procesando mención para el chatbot (canal=%s autor=%s)",
                message.channel.id if message.channel else "?",
                message.author.id if message.author else "?",
            )

    async def handle_mention(self, message: discord.Message) -> None:
        """Punto de entrada público para el flujo de mención (chat).

        Lo invoca el cog de enlaces cuando la mención no contiene URLs.
        """
        await self._handle_mention(message)

    async def _handle_mention(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if message.guild is None:
            return
        if not _guild_allowed(message.guild):
            return
        if not _channel_allowed(message.channel.id):
            return
        if self.bot.user is None or self.bot.user not in message.mentions:
            return

        ruta = clasificar_mencion(message, self.bot.user)
        logger.info(
            "Mención (chat) usuario=%s canal=%s ruta=%s",
            message.author.id,
            message.channel.id,
            ruta,
        )
        if ruta != "chat":
            return

        text = message.content
        for mention in (f"<@{self.bot.user.id}>", f"<@!{self.bot.user.id}>"):
            text = text.replace(mention, " ")
        text = text.strip()
        if not text:
            return

        reply_context = await _resolve_reply_context(message)
        if reply_context:
            text = f"{reply_context}\n\n{text}"

        if not store.enabled:
            logger.info(
                "Chat desactivado; mención ignorada (usuario=%s canal=%s)",
                message.author.id,
                message.channel.id,
            )
            await message.reply(
                _CHAT_FAILED_MESSAGE,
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
        _prune_memories()

        logger.info(
            "Pregunta (mención) usuario=%s canal=%s: %s",
            message.author.id,
            message.channel.id,
            text,
        )

        memory = _get_memory(message.channel.id, message.author.id)
        web_context = ""
        # Si el mensaje contiene URLs, leer su contenido para dárselo al modelo.
        url_context = await _fetch_urls_context(text)
        if url_context:
            web_context = url_context
        search_query = _extract_search_query(text)
        if search_query is None and needs_web_search(text):
            search_query = text
        if search_query and not web_context:
            try:
                web_context = await search_context(search_query)
            except Exception:
                logger.exception(
                    "Búsqueda web falló (mención) usuario=%s consulta=%r",
                    message.author.id,
                    search_query,
                )
            if not web_context:
                logger.info(
                    "Búsqueda web sin resultados (mención) usuario=%s consulta=%r",
                    message.author.id,
                    search_query,
                )
        chart_prompt = settings.chat_charts_enabled and needs_chart(text)
```

cogs/chat.py
```python
<<<<<<< SEARCH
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
        messages = _build_messages(memory, text, web_context, chart_prompt)
        try:
            async with message.channel.typing():
                result = await self._ask(messages)
                # Si el modelo no supo responder y no se buscó aún, buscar y reintentar.
                if (
                    not web_context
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
                await message.reply(
                    chunk,
                    file=file,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        finally:
            if chart_path is not None:
                try:
                    chart_path.unlink(missing_ok=True)
                except OSError:
                    pass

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
                await interaction.followup.send(
                    chunk,
                    file=file,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        finally:
            if chart_path is not None:
                try:
                    chart_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _ask(self, messages: list[dict[str, str]]):
        if self.session is None:
            raise AIError("Sesión no inicializada")
        return await asyncio.wait_for(
            self.chain.ask(messages, self.session),
            timeout=settings.ai_timeout_seconds * 2 + 5,
        )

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
