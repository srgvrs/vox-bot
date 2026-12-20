"""Cog de enlaces: modo mención y modo automático para /video."""
import asyncio
import logging
import re
import time
import unicodedata

import discord
from discord.ext import commands

from cogs.video import MessageResponder, check_cooldown, run_video_flow
from config import settings
from media.downloader import _host_allowed
from utils.errors import UNEXPECTED_ERROR_MESSAGE, new_error_ref, report_error
from utils.menciones import clasificar_mencion
from utils.mensajes_store import store as mensajes_store
from utils.permisos import es_admin

logger = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

# Patrón de petición de ficha por mención:
# "ficha" / "stats" + opcional "de"/"del"/"pokemon" + nombre.
_FICHA_RE = re.compile(
    r"^\s*(?:ficha|stats)\s+(?:(?:de|del|pokemon)\s+)?(.+?)\s*$",
    re.IGNORECASE,
)

# Cooldown de fichas por mención (5 s por usuario).
_FICHA_COOLDOWN_SECONDS = 5
_ficha_cooldowns: dict[int, float] = {}


def _ficha_cooldown_restante(user_id: int) -> int:
    """Devuelve los segundos restantes de cooldown de ficha por mención."""
    ahora = time.monotonic()
    ultimo = _ficha_cooldowns.get(user_id)
    if ultimo is None:
        return 0
    restante = _FICHA_COOLDOWN_SECONDS - (ahora - ultimo)
    return int(restante) if restante > 0 else 0


def _marcar_ficha_cooldown(user_id: int) -> None:
    """Registra el uso de ficha por mención para el usuario."""
    _ficha_cooldowns[user_id] = time.monotonic()


def _extraer_peticion_ficha(texto: str) -> str | None:
    """Devuelve el nombre del Pokémon si el texto es una petición de ficha."""
    match = _FICHA_RE.match(texto)
    if not match:
        return None
    nombre = match.group(1).strip()
    return nombre or None

# Verbos de activar/desactivar mensajes (sin acentos, minúsculas).
_ACTIVAR_VERBS = ("activa", "activar", "enciende")
_DESACTIVAR_VERBS = ("desactiva", "desactivar", "apaga")


def _normalize(text: str) -> str:
    """Minúsculas y sin acentos, para comparar frases."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _detect_toggle(text: str) -> bool | None:
    """Devuelve True (activar), False (desactivar) o None si no aplica."""
    norm = _normalize(text)
    for verb in _ACTIVAR_VERBS:
        if norm.startswith(verb):
            return True
    for verb in _DESACTIVAR_VERBS:
        if norm.startswith(verb):
            return False
    return None

# Anti-spam del aviso de error inesperado: máx. 1 por usuario cada 60 s.
_UNEXPECTED_NOTICE_INTERVAL_S = 60
_last_unexpected_notice: dict[int, float] = {}


def _extract_urls(text: str) -> list[str]:
    """Devuelve todas las URLs (http/https) del texto, sin puntuación final."""
    urls: list[str] = []
    for match in _URL_RE.finditer(text):
        urls.append(match.group(0).rstrip(".,;:!?)]}\"'"))
    return urls


def _extract_video_url(text: str) -> str | None:
    """Devuelve la primera URL con dominio permitido, o None."""
    for url in _extract_urls(text):
        try:
            from urllib.parse import urlparse

            host = urlparse(url).hostname
        except ValueError:
            continue
        if host and _host_allowed(host):
            return url
    return None


def _guild_allowed(guild: discord.Guild | None) -> bool:
    if guild is None:
        return False
    if not settings.allowed_guild_ids:
        return True
    return guild.id in settings.allowed_guild_ids


class _ElegirFichaView(discord.ui.View):
    """Menú para elegir entre varios candidatos de ficha por mención."""

    def __init__(self, candidatos: list[str], author_id: int) -> None:
        super().__init__(timeout=120)
        self.candidatos = candidatos
        self.author_id = author_id
        opciones = [
            discord.SelectOption(label=nombre[:100], value=nombre[:100])
            for nombre in candidatos[:3]
        ]
        self.selector = discord.ui.Select(
            placeholder="Elige un Pokémon…", options=opciones, row=0
        )
        self.selector.callback = self._on_select
        self.add_item(self.selector)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este menú.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Select):
                child.disabled = True

    async def _on_select(self, interaction: discord.Interaction) -> None:
        from cogs.ficha import construir_ficha

        pokemon = self.selector.values[0]
        await interaction.response.defer()
        embed, view, archivo, error = await construir_ficha(
            pokemon, self.author_id
        )
        if error is not None:
            await interaction.followup.send(error, ephemeral=True)
            return
        await interaction.edit_original_response(
            content=None, embed=embed, view=view, attachments=[]
        )
        if archivo is not None:
            await interaction.followup.send(file=archivo)


class Enlaces(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _handle_toggle(
        self, message: discord.Message, activar: bool
    ) -> None:
        """Aplica el interruptor global de mensajes desde una mención."""
        if not es_admin(message.author, message.guild):
            await message.reply(
                "Solo los administradores pueden hacer eso.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await mensajes_store.set_global_enabled(activar)
        estado = "activado" if activar else "desactivado"
        logger.info(
            "Interruptor de mensajes %s por mención (usuario=%s canal=%s)",
            estado,
            message.author.id,
            message.channel.id,
        )
        await message.reply(
            f"Interruptor de mensajes: {estado}.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _handle_ficha_mencion(
        self, message: discord.Message
    ) -> bool:
        """Intenta responder a una petición de ficha por mención.

        Devuelve True si respondió (el mensaje no debe seguir al chatbot ni
        al modo de enlaces), False si no aplica.
        """
        if self.bot.user is None:
            return False
        texto = message.content
        for mention in (
            f"<@{self.bot.user.id}>",
            f"<@!{self.bot.user.id}>",
        ):
            texto = texto.replace(mention, " ")
        texto = texto.strip()
        if not texto:
            return False
        nombre = _extraer_peticion_ficha(texto)
        if nombre is None:
            return False

        from cogs.ficha import construir_ficha, resolver_pokemon

        candidatos = await asyncio.to_thread(resolver_pokemon, nombre)
        if not candidatos:
            # No se reconoce con confianza: dejar pasar al chatbot.
            return False

        restante = _ficha_cooldown_restante(message.author.id)
        if restante > 0:
            await message.reply(
                f"Espera {restante} s antes de pedir otra ficha.",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        _marcar_ficha_cooldown(message.author.id)

        if len(candidatos) > 1:
            view = _ElegirFichaView(candidatos, message.author.id)
            await message.reply(
                "¿Cuál de estos Pokémon querías?",
                view=view,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True

        pokemon = candidatos[0]
        async with message.channel.typing():
            embed, view, archivo, error = await construir_ficha(
                pokemon, message.author.id
            )
        if error is not None:
            await message.reply(
                error,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        await message.reply(
            embed=embed,
            view=view,
            file=archivo,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not _guild_allowed(message.guild):
            return

        mentioned = self.bot.user is not None and self.bot.user in message.mentions
        auto_channel = (
            settings.auto_link_enabled
            and message.channel.id in settings.auto_link_channel_ids
        )
        if not mentioned and not auto_channel:
            return

        # --- Enrutado en modo mención -----------------------------------
        if mentioned:
            # Fuente única de verdad: clasificar la mención.
            categoria = clasificar_mencion(message, self.bot.user)
            logger.info(
                "Mención clasificada (enlaces) msg=%s categoria=%s",
                message.id,
                categoria,
            )
            if categoria == "ficha":
                # El manejador de fichas actúa solo si la categoría es "ficha".
                if await self._handle_ficha_mencion(message):
                    return
                # Si no se pudo responder (p. ej. cooldown), no seguir.
                return
            if categoria == "chat":
                # El cog Chat se encarga de esta mención.
                return
            if categoria == "toggle":
                text_only = message.content
                if self.bot.user is not None:
                    for mention in (
                        f"<@{self.bot.user.id}>",
                        f"<@!{self.bot.user.id}>",
                    ):
                        text_only = text_only.replace(mention, " ")
                toggle = _detect_toggle(text_only.strip())
                if toggle is None:
                    # No debería ocurrir; cae al chat como salvaguarda.
                    return
                await self._handle_toggle(message, toggle)
                return
            if categoria == "enlace":
                url = _extract_video_url(message.content)
                if url is None:
                    urls = _extract_urls(message.content)
                    logger.info(
                        "Mención con URL no soportada (usuario=%s canal=%s urls=%s)",
                        message.author.id,
                        message.channel.id,
                        urls,
                    )
                    await message.reply(
                        "Ese enlace no está soportado.",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                logger.info(
                    "Mención -> ruta=descarga (usuario=%s canal=%s url=%s)",
                    message.author.id,
                    message.channel.id,
                    url,
                )
            else:
                # None: no aplica (no debería ocurrir aquí).
                return

        # --- Modo automático (canal) ------------------------------------
        url = _extract_video_url(message.content)
        if url is None:
            return

        origin = "auto"
        remaining = check_cooldown(message.author.id)
        if remaining > 0:
            await message.reply(
                f"Espera {remaining} s para usar /video de nuevo",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        guild_limit = message.guild.filesize_limit if message.guild else 0
        env_limit_mb = settings.discord_upload_limit_mb
        # DISCORD_UPLOAD_LIMIT_MB definido en .env => override (gana siempre).
        # No definido => se usa el límite del servidor (guild.filesize_limit).
        if env_limit_mb is not None:
            max_bytes = env_limit_mb * 1024 * 1024
            origen_limite = ".env"
        elif guild_limit:
            max_bytes = guild_limit
            origen_limite = "servidor"
        else:
            max_bytes = settings.upload_limit_mb * 1024 * 1024
            origen_limite = "default"
        logger.info(
            "Límite de adjunto (enlaces): guild.filesize_limit=%d bytes, "
            "DISCORD_UPLOAD_LIMIT_MB=%s, final=%d bytes (origen=%s)",
            guild_limit,
            f"{env_limit_mb} MB" if env_limit_mb is not None else "no definido",
            max_bytes,
            origen_limite,
        )

        logger.info(
            "Ruta=descarga (auto) usuario=%s canal=%s url=%s",
            message.author.id,
            message.channel.id,
            url,
        )

        responder = MessageResponder(message)
        try:
            await run_video_flow(
                url,
                message.author.id,
                responder,
                max_bytes,
                origin=origin,
                channel_id=message.channel.id,
            )
        except Exception as exc:
            ref = new_error_ref()
            logger.exception(
                "Error inesperado en enlaces (ref=%s) usuario=%s canal=%s url=%s",
                ref,
                message.author.id,
                message.channel.id,
                url,
            )
            await report_error(f"enlaces ref={ref}", exc)
            await _notify_unexpected(message, responder, ref)
            await responder.close("error")


async def _notify_unexpected(
    message: discord.Message, responder: MessageResponder, ref: str
) -> None:
    """Avisa del error inesperado (máx. 1 por usuario cada 60 s).

    Si ya hay un mensaje de progreso, se edita para no dejarlo colgado.
    """
    now = time.monotonic()
    last = _last_unexpected_notice.get(message.author.id, 0.0)
    if now - last < _UNEXPECTED_NOTICE_INTERVAL_S:
        return
    _last_unexpected_notice[message.author.id] = now

    mensaje = UNEXPECTED_ERROR_MESSAGE.format(ref=ref)
    try:
        if responder.reply is not None:
            await responder.reply.edit(
                content=mensaje,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await message.reply(
                mensaje,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except discord.HTTPException:
        logger.debug(
            "No se pudo enviar el aviso de error inesperado (ref=%s)", ref
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Enlaces(bot))
