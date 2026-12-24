"""Extracción de info y descarga con yt-dlp (CLI) + traducción de errores."""
import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

from config import settings
from media.errors import (
    VideoError,
    VideoLoginRequiredError,
    VideoNetworkError,
    VideoRestrictedError,
    VideoUnavailableError,
    VideoUnsupportedError,
)
from media.types import ProgressCallback
from services.proc import ProcError, ProcTimeout, run_ffprobe, run_ytdlp

logger = logging.getLogger(__name__)

# Timeout de la extracción con yt-dlp -J (segundos).
_EXTRACT_TIMEOUT_S = 60


def _js_runtime_args() -> list[str]:
    """Argumentos --js-runtimes según la configuración (evita el solver deno roto)."""
    runtimes = (settings.ytdlp_js_runtimes or "").strip()
    if not runtimes:
        return []
    return ["--js-runtimes", runtimes]


def _cookies_args() -> list[str]:
    """Argumentos --cookies si hay un cookies.txt configurado o autodetectado."""
    from config import _effective_cookies_file

    path = (_effective_cookies_file or "").strip()
    if not path:
        return []
    if not Path(path).is_file():
        logger.warning(
            "Cookies de yt-dlp %r no existe; se ignora.", path
        )
        return []
    return ["--cookies", path]


async def _extract_info_cli(url: str, work_dir: Path) -> dict:
    """Extrae la info con `yt-dlp -J --no-playlist` (CLI, matable).

    Devuelve el dict parseado desde stdout (no escribe info.json en disco).
    work_dir se conserva por compatibilidad de firma.
    """
    args = [
        "-J",
        "--no-playlist",
        "--no-warnings",
        "--skip-download",
        *_js_runtime_args(),
        *_cookies_args(),
        url,
    ]
    try:
        result = await run_ytdlp(args, timeout=_EXTRACT_TIMEOUT_S)
    except ProcTimeout as exc:
        raise VideoNetworkError(
            "El origen del video tardó demasiado en responder; intenta de nuevo."
        ) from exc
    except ProcError as exc:
        raise VideoUnavailableError(
            "No se pudo leer la información del video."
        ) from exc
    if result.returncode != 0:
        # yt-dlp escribe el error en stderr; se traduce con el mapeador.
        raise _map_ytdlp_error(
            yt_dlp.utils.DownloadError(result.stderr or "yt-dlp falló"), url
        )
    raw = (result.stdout or "").strip()
    if not raw:
        raise VideoUnavailableError("No se pudo leer la información del video.")
    try:
        info = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise VideoUnavailableError(
            "La información del video no es válida."
        ) from exc
    if not isinstance(info, dict):
        raise VideoUnavailableError("No se pudo leer la información del video.")
    return info


async def extract_info(url: str, work_dir: Path) -> dict:
    """Extrae la info del video con `yt-dlp -J` (paso público para la caché)."""
    return await _extract_info_cli(url, work_dir)


async def _probe_duration(path: Path) -> float | None:
    """Mide la duración del archivo con ffprobe; None si no se puede."""
    if shutil.which("ffprobe") is None:
        logger.warning("ffprobe no está disponible; no se puede medir la duración.")
        return None
    try:
        result = await run_ffprobe(
            [
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(path),
            ],
            timeout=15,
        )
    except ProcTimeout:
        logger.warning("ffprobe excedió el timeout al medir la duración.")
        return None
    except ProcError as exc:
        logger.warning("ffprobe falló al medir la duración: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning(
            "ffprobe devolvió código %d al medir la duración", result.returncode
        )
        return None
    raw = (result.stdout or "").strip().splitlines()
    if not raw:
        return None
    try:
        value = float(raw[0])
    except ValueError:
        return None
    if value <= 0:
        return None
    return value


def _normalize_thumbnail(url: str | None) -> str | None:
    """Normaliza la miniatura: YouTube .webp -> .jpg."""
    if not url:
        return None
    if "ytimg.com" in url or "youtube.com" in url or "youtu.be" in url:
        if url.endswith(".webp"):
            return url[:-5] + ".jpg"
    return url


def _emit_progress(
    on_progress: ProgressCallback | None, event: str, text: str
) -> None:
    """Invoca el callback de progreso (síncrono, tolerante a fallos)."""
    if on_progress is None:
        return
    try:
        on_progress(event, text)
    except Exception:
        logger.debug("on_progress falló (event=%s)", event)


def _cleanup_partials(out_path: Path) -> None:
    """Borra restos de una descarga fallida con el prefijo único de out_path."""
    for leftover in out_path.parent.glob(f"{out_path.name}.*"):
        try:
            if leftover.is_file():
                leftover.unlink(missing_ok=True)
        except OSError:
            pass


async def _download_with_format(
    url: str,
    out_path: Path,
    format_spec: str,
    max_filesize: int | None = None,
    extra_args: list[str] | None = None,
    on_progress: ProgressCallback | None = None,
) -> Path | None:
    """Descarga con IDs exactos vía CLI. Devuelve la ruta o None si no cabe."""
    args = [
        "-f",
        format_spec,
        "--merge-output-format",
        "mp4",
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        *_js_runtime_args(),
        *_cookies_args(),
        "-o",
        str(out_path.with_suffix(".%(ext)s")),
    ]
    if max_filesize is not None:
        args += ["--max-filesize", str(max_filesize)]
    if extra_args:
        args += extra_args
    args.append(url)

    try:
        result = await run_ytdlp(args, timeout=None)
    except ProcError as exc:
        _cleanup_partials(out_path)
        raise VideoNetworkError(
            "Fallo de red al descargar el video."
        ) from exc
    if result.returncode != 0:
        stderr = (result.stderr or "").lower()
        if "max-filesize" in stderr or "file is larger than max" in stderr:
            logger.info(
                "Descarga abortada por --max-filesize (%d bytes)", max_filesize or 0
            )
            _cleanup_partials(out_path)
            return None
        _cleanup_partials(out_path)
        raise _map_ytdlp_error(
            yt_dlp.utils.DownloadError(result.stderr or "yt-dlp falló"), url
        )

    candidates = [
        p
        for p in out_path.parent.glob(f"{out_path.name}.*")
        if p.is_file()
        and not p.suffix.lower().startswith(".part")
        and p.suffix.lower() != ".ytdl"
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    _emit_progress(on_progress, "descargado", "Video descargado")
    return candidates[0]


def _map_ytdlp_error(
    exc: yt_dlp.utils.DownloadError, url: str | None = None
) -> VideoError:
    """Traduce un DownloadError de yt-dlp a un error con mensaje claro."""
    msg = str(exc).lower()
    host = (urlparse(url).hostname or "").lower() if url else ""
    is_x = host == "x.com" or host.endswith(".x.com") or host == "twitter.com" or host.endswith(".twitter.com")
    is_tiktok = host == "tiktok.com" or host.endswith(".tiktok.com")
    logger.warning(
        "yt-dlp error original [%s]: %s",
        host or "?",
        (str(exc).strip().splitlines() or [""])[0][:300],
    )
    is_youtube = (
        host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")
    )
    if is_youtube and (
        "not a bot" in msg or "429" in msg or "too many requests" in msg
    ):
        from config import _effective_cookies_file

        if not (_effective_cookies_file or "").strip():
            return VideoLoginRequiredError(
                "YouTube bloqueó la descarga (verificación anti-bot). "
                "Coloca un cookies.txt en la raíz del bot o define "
                "YTDLP_COOKIES_FILE para evitarlo en servidores."
            )
        return VideoLoginRequiredError(
            "YouTube bloqueó la descarga (verificación anti-bot o límite de "
            "peticiones); intenta de nuevo más tarde."
        )

    if "timed out" in msg or "timeout" in msg:
        return VideoNetworkError(
            "El origen del video tardó demasiado en responder; intenta de nuevo."
        )
    if "403" in msg or "forbidden" in msg or "blocked" in msg or "captcha" in msg:
        return VideoUnavailableError(
            "El sitio bloqueó la descarga; intenta más tarde."
        )
    if (
        "login" in msg
        or "log in" in msg
        or "sign in" in msg
        or "cookies" in msg
        or "rate-limit" in msg
        or "rate limit" in msg
        or "sensitive" in msg
        or "age-restricted" in msg
    ):
        if is_x or is_tiktok:
            return VideoLoginRequiredError(
                "Requiere iniciar sesión; no se puede descargar."
            )
        if "instagram.com" in host:
            return VideoLoginRequiredError(
                "Instagram pide iniciar sesión para este contenido; no se puede descargar."
            )
        return VideoLoginRequiredError(
            "Requiere iniciar sesión; no se puede descargar."
        )
    if "requested format is not available" in msg:
        return VideoUnavailableError(
            "El formato del video no está disponible; intenta de nuevo."
        )
    if "no video" in msg or "no media" in msg or "no formats" in msg:
        if is_x:
            return VideoUnavailableError("Ese tweet no tiene video.")
        if is_tiktok:
            return VideoUnavailableError(
                "Esa publicación no tiene video; puede ser de fotos."
            )
    if "private" in msg or "unavailable" in msg or "not available" in msg:
        return VideoUnavailableError("El video es privado o no está disponible.")
    if "age" in msg and "restrict" in msg:
        return VideoRestrictedError("El video está restringido por edad.")
    if "region" in msg or "country" in msg or "geo" in msg:
        return VideoRestrictedError("El video está restringido en esta región.")
    if "unsupported url" in msg or "no suitable" in msg:
        return VideoUnsupportedError("La URL no es soportada.")
    if (
        "timed out" in msg
        or "connection" in msg
        or "network" in msg
        or "temporary failure" in msg
    ):
        return VideoNetworkError("Fallo de red al contactar con el origen del video.")
    return VideoUnavailableError("No se pudo descargar el video.")
