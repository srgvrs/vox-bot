"""Cog de administración: /estado (solo ADMIN_USER_IDS)."""
import asyncio
import logging
import platform
import re
import shutil
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from ai.client import deepseek_activo, set_deepseek
from ai.knowledge import biblioteca_activa, construir_indice, set_biblioteca
from config import settings
from utils.errors import count_last_hour

logger = logging.getLogger(__name__)

_START_TIME = time.monotonic()

_LIBROS_DIR = Path("data/knowledge/libros")
_EXTENSIONES_PERMITIDAS = (".txt", ".epub")
_MAX_LIBRO_BYTES = 15 * 1024 * 1024  # 15 MB
_NOMBRE_LIBRO_RE = re.compile(r"[^a-z0-9_-]+")


def _sanitizar_nombre_libro(nombre: str) -> str:
    """Normaliza el nombre de un libro: minúsculas, sin espacios ni caracteres raros.

    Conserva la extensión (.txt o .epub). Si el resultado queda vacío,
    devuelve una cadena vacía para que el llamador lo rechace.
    """
    base = Path(nombre).name  # evita rutas tipo ../../etc/passwd
    ext = Path(base).suffix.lower()
    if ext not in _EXTENSIONES_PERMITIDAS:
        return ""
    stem = Path(base).stem.lower()
    stem = _NOMBRE_LIBRO_RE.sub("-", stem).strip("-")
    if not stem:
        return ""
    return f"{stem}{ext}"


def _is_admin(user_id: int) -> bool:
    allowed = settings.admin_user_ids
    logger.debug(
        "Comprobando admin: user_id=%s, admin_user_ids=%s",
        user_id,
        allowed,
    )
    return user_id in allowed


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for entry in path.rglob("*"):
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:
            continue
    return total


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _format_uptime(seconds: float) -> str:
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


class _ConfirmarBorrarLibroView(discord.ui.View):
    """Confirmación en dos pasos para borrar un libro."""

    def __init__(self, nombre: str, author_id: int) -> None:
        super().__init__(timeout=60)
        self.nombre = nombre
        self.author_id = author_id
        self.confirmado = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede confirmar.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Borrar", style=discord.ButtonStyle.danger)
    async def borrar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.confirmado = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=f"Borrando `{self.nombre}`…", view=self
        )
        self.stop()

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancelar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content="Operación cancelada.", view=self
        )
        self.stop()

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True


class Admin(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="estado", description="Estado del bot (solo admins)")
    async def estado(self, interaction: discord.Interaction) -> None:
        logger.info(
            "Comando /estado invocado por %s en guild %s",
            interaction.user.id,
            interaction.guild_id,
        )
        try:
            if not _is_admin(interaction.user.id):
                logger.info(
                    "/estado rechazado: user_id=%s no está en ADMIN_USER_IDS=%s",
                    interaction.user.id,
                    list(settings.admin_user_ids),
                )
                await interaction.response.send_message(
                    "No tienes permiso para usar este comando.", ephemeral=True
                )
                return

            await interaction.response.defer(ephemeral=True)
        except Exception:
            logger.exception("Error en /estado antes de responder")
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        "Error interno al procesar el comando.", ephemeral=True
                    )
            except Exception:
                logger.exception("No se pudo enviar el mensaje de error")
            return

        try:
            import yt_dlp

            ytdlp_version = getattr(yt_dlp.version, "__version__", "desconocida")
        except Exception:
            ytdlp_version = "no disponible"

        uptime = _format_uptime(time.monotonic() - _START_TIME)
        latency_ms = int(self.bot.latency * 1000) if self.bot.latency else -1

        try:
            from services.video_queue import video_queue

            active = video_queue.active_count()
            queued = video_queue.queue_size()
        except Exception:
            active = -1
            queued = -1

        try:
            from services.video_cache import video_cache

            cache_stats = video_cache.stats()
        except Exception:
            cache_stats = {"entries": -1, "bytes": -1, "hits": -1, "misses": -1}

        errors_last_hour = count_last_hour()

        temp_dir = settings.temp_dir
        temp_size = _dir_size(temp_dir)
        try:
            disk = shutil.disk_usage(temp_dir if temp_dir.exists() else Path("."))
            disk_free = _human_bytes(disk.free)
            disk_total = _human_bytes(disk.total)
        except OSError:
            disk_free = "?"
            disk_total = "?"

        embed = discord.Embed(title="Estado del bot", color=discord.Color.blurple())
        embed.add_field(
            name="Versiones",
            value=(
                f"yt-dlp: `{ytdlp_version}`\n"
                f"discord.py: `{discord.__version__}`\n"
                f"Python: `{platform.python_version()}`"
            ),
            inline=False,
        )
        embed.add_field(name="Uptime", value=uptime, inline=True)
        embed.add_field(
            name="Latencia",
            value=f"{latency_ms} ms" if latency_ms >= 0 else "desconocida",
            inline=True,
        )
        embed.add_field(
            name="Descargas en curso",
            value=str(active) if active >= 0 else "desconocido",
            inline=True,
        )
        embed.add_field(
            name="En cola",
            value=str(queued) if queued >= 0 else "desconocido",
            inline=True,
        )
        embed.add_field(
            name="Errores (última hora)", value=str(errors_last_hour), inline=True
        )
        embed.add_field(
            name="Caché",
            value=(
                f"{_human_bytes(cache_stats['bytes'])} · "
                f"{cache_stats['entries']} entradas\n"
                f"Aciertos: {cache_stats['hits']} · "
                f"Fallos: {cache_stats['misses']}"
            ),
            inline=False,
        )
        embed.add_field(
            name="TEMP_DIR",
            value=f"{_human_bytes(temp_size)} en `{temp_dir}`",
            inline=False,
        )
        embed.add_field(
            name="Disco",
            value=f"{disk_free} libres de {disk_total}",
            inline=False,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="biblioteca",
        description="Activa, desactiva o consulta la biblioteca local (solo admins)",
    )
    @app_commands.describe(accion="on, off o estado")
    @app_commands.choices(
        accion=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
            app_commands.Choice(name="estado", value="estado"),
        ]
    )
    async def biblioteca(
        self,
        interaction: discord.Interaction,
        accion: app_commands.Choice[str],
    ) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return
        valor = accion.value
        if valor == "on":
            set_biblioteca(True)
            await interaction.response.defer(ephemeral=True)
            try:
                total = await asyncio.to_thread(construir_indice)
                await interaction.followup.send(
                    f"Biblioteca **activada**. Índice: {total} fragmentos.",
                    ephemeral=True,
                )
            except Exception as exc:
                logger.exception("Error indexando tras activar biblioteca: %s", exc)
                await interaction.followup.send(
                    f"Biblioteca activada, pero falló el índice: {exc}",
                    ephemeral=True,
                )
            return
        if valor == "off":
            set_biblioteca(False)
            await interaction.response.send_message(
                "Biblioteca **desactivada**.", ephemeral=True
            )
            return
        estado = "activada" if biblioteca_activa() else "desactivada"
        await interaction.response.send_message(
            f"Biblioteca local: **{estado}**.", ephemeral=True
        )

    @app_commands.command(
        name="deepseek",
        description="Activa, desactiva o consulta el proveedor DeepSeek (solo admins)",
    )
    @app_commands.describe(accion="on, off o estado")
    @app_commands.choices(
        accion=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
            app_commands.Choice(name="estado", value="estado"),
        ]
    )
    async def deepseek(
        self,
        interaction: discord.Interaction,
        accion: app_commands.Choice[str],
    ) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return
        valor = accion.value
        chain = getattr(self.bot, "ai_chain", None)
        if valor == "on":
            set_deepseek(True)
            if chain is not None:
                chain.clear_disabled("deepseek")
            await interaction.response.send_message(
                "DeepSeek **activado**.", ephemeral=True
            )
            return
        if valor == "off":
            set_deepseek(False)
            await interaction.response.send_message(
                "DeepSeek **desactivado**.", ephemeral=True
            )
            return
        activo = "activado" if deepseek_activo() else "desactivado"
        bloqueado = (
            "sí (401)" if chain is not None and chain.is_disabled("deepseek")
            else "no"
        )
        await interaction.response.send_message(
            f"DeepSeek: **{activo}** por comando\n"
            f"Bloqueado por error: **{bloqueado}**\n"
            f"Modelo de Groq en uso: `{settings.groq_chat_model}`",
            ephemeral=True,
        )

    @app_commands.command(
        name="reindexar",
        description="Reconstruye el índice de libros locales (solo admins)",
    )
    async def reindexar(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            total = await asyncio.to_thread(construir_indice)
            await interaction.followup.send(
                f"Índice reconstruido: {total} fragmentos.", ephemeral=True
            )
        except Exception as exc:
            logger.exception("Error en /reindexar: %s", exc)
            await interaction.followup.send(
                f"No se pudo reconstruir el índice: {exc}", ephemeral=True
            )

    @app_commands.command(
        name="libro_subir",
        description="Sube un libro (.txt o .epub) a la biblioteca (solo admins)",
    )
    @app_commands.describe(archivo="Archivo .txt o .epub (máx. 15 MB)")
    async def libro_subir(
        self,
        interaction: discord.Interaction,
        archivo: discord.Attachment,
    ) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return

        nombre = _sanitizar_nombre_libro(archivo.filename or "")
        if not nombre:
            await interaction.response.send_message(
                "Extensión no permitida. Solo se aceptan `.txt` o `.epub`.",
                ephemeral=True,
            )
            return
        if archivo.size > _MAX_LIBRO_BYTES:
            await interaction.response.send_message(
                f"El archivo pesa {_human_bytes(archivo.size)} y supera el "
                f"máximo de {_human_bytes(_MAX_LIBRO_BYTES)}.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        try:
            _LIBROS_DIR.mkdir(parents=True, exist_ok=True)
            destino = _LIBROS_DIR / nombre
            data = await archivo.read()
            if len(data) > _MAX_LIBRO_BYTES:
                await interaction.followup.send(
                    f"El archivo supera el máximo de "
                    f"{_human_bytes(_MAX_LIBRO_BYTES)}.",
                    ephemeral=True,
                )
                return
            await asyncio.to_thread(destino.write_bytes, data)
            logger.info(
                "Libro subido por %s: %s (%s)",
                interaction.user.id,
                nombre,
                _human_bytes(len(data)),
            )
            total = await asyncio.to_thread(construir_indice)
            await interaction.followup.send(
                f"Libro guardado como `{nombre}` "
                f"({_human_bytes(len(data))}).\n"
                f"Índice reconstruido: **{total}** fragmentos en total.",
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Error en /libro_subir: %s", exc)
            await interaction.followup.send(
                f"No se pudo guardar el libro: {exc}", ephemeral=True
            )

    @app_commands.command(
        name="libro_lista",
        description="Lista los libros de la biblioteca local (solo admins)",
    )
    async def libro_lista(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return
        try:
            if not _LIBROS_DIR.is_dir():
                await interaction.response.send_message(
                    "La carpeta de libros no existe todavía.", ephemeral=True
                )
                return
            libros = sorted(
                p
                for p in _LIBROS_DIR.iterdir()
                if p.is_file() and p.suffix.lower() in _EXTENSIONES_PERMITIDAS
            )
            if not libros:
                await interaction.response.send_message(
                    "No hay libros en la biblioteca.", ephemeral=True
                )
                return
            lineas = ["**Libros en la biblioteca:**"]
            total_bytes = 0
            for p in libros:
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                total_bytes += size
                lineas.append(f"• `{p.name}` — {_human_bytes(size)}")
            lineas.append(
                f"\n**Total:** {len(libros)} libros · "
                f"{_human_bytes(total_bytes)}"
            )
            texto = "\n".join(lineas)
            if len(texto) > 1900:
                texto = texto[:1900] + "\n…(lista recortada)"
            await interaction.response.send_message(texto, ephemeral=True)
        except Exception as exc:
            logger.exception("Error en /libro_lista: %s", exc)
            await interaction.response.send_message(
                f"No se pudo listar la biblioteca: {exc}", ephemeral=True
            )

    @app_commands.command(
        name="libro_borrar",
        description="Borra un libro de la biblioteca (solo admins)",
    )
    @app_commands.describe(nombre="Nombre del archivo (p. ej. paradise-lost.txt)")
    async def libro_borrar(
        self, interaction: discord.Interaction, nombre: str
    ) -> None:
        if not _is_admin(interaction.user.id):
            await interaction.response.send_message(
                "No tienes permiso para usar este comando.", ephemeral=True
            )
            return
        nombre_limpio = _sanitizar_nombre_libro(nombre)
        if not nombre_limpio:
            await interaction.response.send_message(
                "Nombre inválido. Debe terminar en `.txt` o `.epub`.",
                ephemeral=True,
            )
            return
        destino = _LIBROS_DIR / nombre_limpio
        if not destino.is_file():
            await interaction.response.send_message(
                f"No existe `{nombre_limpio}` en la biblioteca.",
                ephemeral=True,
            )
            return

        view = _ConfirmarBorrarLibroView(nombre_limpio, interaction.user.id)
        await interaction.response.send_message(
            f"¿Seguro que quieres borrar `{nombre_limpio}`?",
            view=view,
            ephemeral=True,
        )
        await view.wait()
        if not view.confirmado:
            return
        try:
            await asyncio.to_thread(destino.unlink, True)
            logger.info(
                "Libro borrado por %s: %s",
                interaction.user.id,
                nombre_limpio,
            )
            total = await asyncio.to_thread(construir_indice)
            await interaction.followup.send(
                f"Libro `{nombre_limpio}` borrado.\n"
                f"Índice reconstruido: **{total}** fragmentos en total.",
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Error en /libro_borrar: %s", exc)
            await interaction.followup.send(
                f"No se pudo borrar el libro: {exc}", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Admin(bot))
