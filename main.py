"""Punto de entrada del bot."""
import asyncio
import logging
import os
import platform
import shutil
import signal
import stat
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

import showdown.datos as datos_module
import meta as meta_module
from ai.knowledge import construir_indice
from config import settings
from services.video_cache import video_cache
from services.video_queue import video_queue
from utils.errors import UNEXPECTED_ERROR_MESSAGE, new_error_ref, report_error
from utils.permisos import admin_only

COGS = [
    "cogs.imagenes",
    "cogs.video",
    "cogs.enlaces",
    "cogs.admin",
    "cogs.mensajes",
    "cogs.chat",
    "cogs.ficha",
    "cogs.equipo",
    "cogs.modelo",
]

_SHUTDOWN_TIMEOUT_SECONDS = 30


class MediaBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        if settings.auto_link_enabled:
            intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        for cog in COGS:
            try:
                await self.load_extension(cog)
            except Exception:
                logging.exception(
                    "Fallo al cargar el cog %s; se continúa con los demás.", cog
                )
                continue
            logging.info("cog cargado: %s", cog)
        await video_queue.start()
        video_cache.start()
        meta_module.cargar_meta()
        await datos_module.cargar_datos()
        try:
            Path("data/knowledge/libros").mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logging.warning("No se pudo crear data/knowledge/libros: %s", exc)
        await asyncio.to_thread(construir_indice)
        self._meta_task.start()
        _log_admin_ids()
        await _log_versions()
        self.tree.on_error = self._on_tree_error
        self.tree.error(self._on_app_command_error)
        _log_tree_commands(self.tree)
        if settings.dev_guild_id:
            guild = discord.Object(id=settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            try:
                synced = await self.tree.sync(guild=guild)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logging.error(
                    "No se pudieron sincronizar los comandos en el servidor de "
                    "desarrollo %s: %s. Causa probable: ID de servidor incorrecto "
                    "o el bot no fue invitado con el scope 'applications.commands'.",
                    settings.dev_guild_id,
                    exc,
                )
            else:
                _log_synced_commands(synced, scope=f"guild {settings.dev_guild_id}")
        elif settings.allowed_guild_ids:
            for guild_id in settings.allowed_guild_ids:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                try:
                    synced = await self.tree.sync(guild=guild)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    logging.error(
                        "No se pudieron sincronizar los comandos en el servidor %s: %s. "
                        "Causa probable: ID de servidor incorrecto o el bot no fue invitado "
                        "con el scope 'applications.commands'. Se continúa con el siguiente servidor.",
                        guild_id,
                        exc,
                    )
                    continue
                _log_synced_commands(synced, scope=f"guild {guild_id}")
        else:
            synced = await self.tree.sync()
            _log_synced_commands(synced, scope="global")

    async def _on_tree_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Manejador global (tree.on_error): log + mensaje genérico con ref."""
        if isinstance(error, app_commands.CheckFailure):
            logging.getLogger(__name__).info(
                "Comando %s rechazado por permisos (usuario=%s canal=%s)",
                getattr(interaction.command, "name", "?"),
                interaction.user.id if interaction.user else "?",
                interaction.channel_id,
            )
            mensaje = "Solo los administradores pueden usar este comando."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(mensaje, ephemeral=True)
                else:
                    await interaction.response.send_message(
                        mensaje, ephemeral=True
                    )
            except discord.HTTPException:
                logging.getLogger(__name__).debug(
                    "No se pudo responder al CheckFailure"
                )
            return
        ref = new_error_ref()
        logging.getLogger(__name__).exception(
            "Error no controlado en comando %s (ref=%s) usuario=%s canal=%s",
            getattr(interaction.command, "name", "?"),
            ref,
            interaction.user.id if interaction.user else "?",
            interaction.channel_id,
            exc_info=error,
        )
        await report_error(f"tree ref={ref}", error)
        mensaje = UNEXPECTED_ERROR_MESSAGE.format(ref=ref)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(mensaje, ephemeral=True)
            else:
                await interaction.response.send_message(mensaje, ephemeral=True)
        except discord.HTTPException:
            logging.getLogger(__name__).debug(
                "No se pudo responder al error del comando (ref=%s)", ref
            )

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Manejador global de errores de slash commands."""
        logging.getLogger(__name__).exception(
            "Error no controlado en comando %s",
            getattr(interaction.command, "name", "?"),
            exc_info=error,
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Ocurrió un error inesperado al procesar el comando.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "Ocurrió un error inesperado al procesar el comando.",
                    ephemeral=True,
                )
        except discord.HTTPException:
            logging.getLogger(__name__).exception(
                "No se pudo responder al error del comando"
            )

    @tasks.loop(hours=24)
    async def _meta_task(self) -> None:
        """Actualiza meta.json cada 24 h si está viejo o ausente."""
        try:
            if meta_module.meta_vieja():
                logging.info("meta.json viejo o ausente; actualizando...")
                await meta_module.actualizar_meta()
                meta_module.cargar_meta()
            else:
                logging.debug("meta.json vigente; no se actualiza.")
        except Exception as exc:
            logging.warning("No se pudo actualizar meta.json: %s", exc)

    @_meta_task.before_loop
    async def _before_meta_task(self) -> None:
        await self.wait_until_ready()

    @app_commands.command(
        name="actualizar_meta",
        description="Fuerza la actualización de meta.json (solo admins)",
    )
    @admin_only()
    async def actualizar_meta(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            await meta_module.actualizar_meta()
            meta_module.cargar_meta()
            diag = meta_module.diagnostico()
            await interaction.followup.send(
                f"meta.json actualizado ({diag.get('total', 0)} Pokémon).",
                ephemeral=True,
            )
        except Exception as exc:
            logging.exception("Error en /actualizar_meta: %s", exc)
            await interaction.followup.send(
                f"No se pudo actualizar meta.json: {exc}", ephemeral=True
            )

    @app_commands.command(
        name="admins",
        description="Muestra tu ID y si estás configurado como administrador",
    )
    async def admins(self, interaction: discord.Interaction) -> None:
        from utils.permisos import es_admin

        user_id = interaction.user.id
        is_admin = es_admin(interaction.user, interaction.guild)
        lineas = [
            f"Tu ID: `{user_id}`",
            f"Eres admin: **{'sí' if is_admin else 'no'}**",
        ]
        if is_admin:
            ids = list(settings.admin_user_ids)
            if ids:
                lineas.append(
                    "IDs configurados: " + ", ".join(f"<@{i}>" for i in ids)
                )
            else:
                lineas.append(
                    "IDs configurados: (ninguno; eres admin por permiso del servidor)"
                )
        else:
            lineas.append(
                f"IDs configurados: **{len(settings.admin_user_ids)}**"
            )
        await interaction.response.send_message(
            "\n".join(lineas), ephemeral=True
        )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if settings.allowed_guild_ids and guild.id not in settings.allowed_guild_ids:
            logging.warning(
                "Guild no permitido %s (%s); saliendo.", guild.id, guild.name
            )
            await guild.leave()
        else:
            logging.info("Unido a guild permitido %s (%s)", guild.id, guild.name)


def _log_admin_ids() -> None:
    """Registra los ADMIN_USER_IDS cargados para diagnóstico."""
    ids = list(settings.admin_user_ids)
    if ids:
        logging.info("ADMIN_USER_IDS cargados: %s", ids)
    else:
        logging.warning(
            "ADMIN_USER_IDS está vacío: ningún usuario podrá usar comandos de "
            "administrador (salvo quienes tengan permiso 'Administrator' en el "
            "servidor). Define ADMIN_USER_IDS en el .env."
        )


def _log_synced_commands(
    synced: list[app_commands.AppCommand], scope: str
) -> None:
    """Registra los comandos sincronizados para verificar que existen."""
    names = sorted(cmd.name for cmd in synced)
    logging.info(
        "Comandos sincronizados (%s): %d -> %s",
        scope,
        len(names),
        ", ".join(names) if names else "(ninguno)",
    )


def _log_tree_commands(tree: app_commands.CommandTree) -> None:
    """Registra todos los comandos y grupos del árbol antes de sincronizar."""
    lineas: list[str] = []
    for cmd in tree.get_commands():
        if isinstance(cmd, app_commands.Group):
            subs = ", ".join(sub.name for sub in cmd.commands)
            lineas.append(f"{cmd.name} [{subs}]")
        else:
            lineas.append(cmd.name)
    logging.info(
        "Comandos en el árbol antes de sincronizar: %d -> %s",
        len(lineas),
        ", ".join(lineas) if lineas else "(ninguno)",
    )


def _setup_logging() -> None:
    """Configura logging a consola y a logs/voxbot.log con rotación.

    No duplica handlers si ya existen (por ejemplo, al recargar el módulo).
    """
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

    logs_dir = Path("logs")
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "voxbot.log"
    if not any(
        isinstance(h, RotatingFileHandler)
        and getattr(h, "baseFilename", "") == str(log_path.resolve())
        for h in root.handlers
    ):
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)


def _prepare_path() -> None:
    """Prepara el PATH: antepone ./bin y, si falta ffmpeg, lo copia desde imageio_ffmpeg.

    No debe romper el arranque: cualquier fallo se registra como WARNING.
    """
    try:
        bin_dir = Path(__file__).resolve().parent / "bin"
        if bin_dir.is_dir():
            current = os.environ.get("PATH", "")
            bin_str = str(bin_dir)
            parts = current.split(os.pathsep) if current else []
            if bin_str not in parts:
                os.environ["PATH"] = bin_str + (os.pathsep + current if current else "")
                logging.info("PATH: se antepuso %s", bin_str)
    except Exception as exc:
        logging.warning("No se pudo anteponer ./bin al PATH: %s", exc)

    if shutil.which("ffmpeg"):
        return

    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if not exe:
            logging.warning("imageio_ffmpeg no devolvió una ruta de ffmpeg.")
            return
        bin_dir = Path(__file__).resolve().parent / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        target_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        target = bin_dir / target_name
        if not target.exists():
            shutil.copy2(exe, target)
            try:
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass
            logging.info("ffmpeg copiado desde imageio_ffmpeg a %s", target)
        current = os.environ.get("PATH", "")
        bin_str = str(bin_dir)
        parts = current.split(os.pathsep) if current else []
        if bin_str not in parts:
            os.environ["PATH"] = bin_str + (os.pathsep + current if current else "")
    except Exception as exc:
        logging.warning(
            "No se pudo preparar ffmpeg desde imageio_ffmpeg: %s", exc
        )

    try:
        bin_dir = Path(__file__).resolve().parent / "bin"
        deno_name = "deno.exe" if os.name == "nt" else "deno"
        deno_path = bin_dir / deno_name
        if deno_path.is_file():
            os.chmod(deno_path, 0o755)
            logging.info("Permisos de ejecución aplicados a %s", deno_path)
    except Exception as exc:
        logging.warning("No se pudo aplicar chmod a deno en ./bin: %s", exc)


def _cleanup_temp_dir() -> None:
    """Borra archivos de TEMP_DIR con más de 1 hora de antigüedad.

    Omite `.gitkeep` para conservar la carpeta en el repositorio.
    """
    temp_dir = settings.temp_dir
    if not temp_dir.exists():
        return
    cutoff = time.time() - 3600
    removed = 0
    for entry in temp_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name == ".gitkeep":
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError as exc:
            logging.warning("No se pudo borrar %s: %s", entry, exc)
    if removed:
        logging.info("Limpieza de TEMP_DIR: %d archivos eliminados", removed)


def _first_line(cmd: list[str]) -> str | None:
    """Ejecuta un comando y devuelve su primera línea de salida (o None)."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=5
        )
    except Exception:
        return None
    out = (proc.stdout or proc.stderr or "").strip().splitlines()
    return out[0] if out else None


async def _log_versions() -> None:
    """Registra versiones de dependencias y herramientas externas al iniciar."""
    try:
        import yt_dlp

        ytdlp_version = getattr(yt_dlp.version, "__version__", "desconocida")
    except Exception:
        ytdlp_version = "no disponible"

    logging.info(
        "Versiones: yt-dlp=%s discord.py=%s Python=%s (%s)",
        ytdlp_version,
        discord.__version__,
        platform.python_version(),
        platform.platform(),
    )

    ffmpeg_line = await asyncio.to_thread(_first_line, ["ffmpeg", "-version"])
    if ffmpeg_line:
        logging.info("ffmpeg: %s", ffmpeg_line)
    else:
        logging.warning(
            "ffmpeg no está disponible en el PATH; la descarga de video puede fallar."
        )

    deno_line = await asyncio.to_thread(_first_line, ["deno", "--version"])
    if deno_line:
        logging.info("deno: %s", deno_line)
    else:
        logging.warning(
            "deno no está disponible en el PATH; yt-dlp puede fallar en algunos sitios."
        )


async def _shutdown(bot: MediaBot) -> None:
    """Cierre limpio: cierra la cola, limpia TEMP_DIR y cierra el bot."""
    logging.info("Cierre solicitado; cerrando la cola de video...")
    try:
        await video_queue.stop()
    except Exception as exc:
        logging.warning("Error al cerrar la cola de video: %s", exc)
    try:
        await video_cache.stop()
    except Exception as exc:
        logging.warning("Error al cerrar la caché de video: %s", exc)
    _cleanup_temp_dir()
    from utils.limpieza_temp import limpiar_temp

    limpiar_temp()
    try:
        await bot.close()
    except Exception as exc:
        logging.debug("Error al cerrar el bot: %s", exc)


async def main() -> None:
    _setup_logging()
    _prepare_path()
    try:
        os.makedirs(settings.temp_dir, exist_ok=True)
    except OSError as exc:
        logging.warning(
            "No se pudo crear TEMP_DIR (%s): %s", settings.temp_dir, exc
        )
    try:
        os.makedirs(settings.cache_dir, exist_ok=True)
    except OSError as exc:
        logging.warning(
            "No se pudo crear CACHE_DIR (%s): %s", settings.cache_dir, exc
        )
    _cleanup_temp_dir()
    video_cache.wipe()
    if not settings.discord_token:
        raise SystemExit("Falta DISCORD_TOKEN en el archivo .env")

    bot = MediaBot()
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _request_shutdown(signame: str) -> None:
        if shutdown_event.is_set():
            return
        logging.info("Señal %s recibida; iniciando cierre.", signame)
        shutdown_event.set()

    for signame in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_shutdown, signame)
        except (NotImplementedError, RuntimeError):
            # Windows: add_signal_handler no está soportado; usar signal.signal.
            try:
                signal.signal(
                    sig, lambda *_, s=signame: loop.call_soon_threadsafe(_request_shutdown, s)
                )
            except (ValueError, OSError):
                pass

    try:
        async with bot:
            start_task = asyncio.create_task(bot.start(settings.discord_token))
            shutdown_task = asyncio.create_task(shutdown_event.wait())
            done, pending = await asyncio.wait(
                {start_task, shutdown_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if shutdown_task in done:
                await _shutdown(bot)
            else:
                # bot.start terminó por sí solo (error o cierre interno).
                exc = start_task.exception()
                if exc is not None:
                    raise exc
    except KeyboardInterrupt:
        logging.info("KeyboardInterrupt recibido; cerrando.")
        await _shutdown(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Evita traceback al cerrar con Ctrl+C.
        pass
