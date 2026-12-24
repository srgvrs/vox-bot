"""Recompresión de video con ffmpeg (libx264 / h264_qsv)."""
import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from config import settings
from media.errors import RecompressError
from media.types import DownloadResult
from services.proc import ProcError, ProcTimeout, run_ffmpeg

logger = logging.getLogger(__name__)

# Bitrate de audio objetivo al recompresar (kbps).
_RECOMPRESS_AUDIO_KBPS = 64
# Bitrate mínimo de video para que la recompresión tenga sentido (kbps).
_RECOMPRESS_MIN_VIDEO_KBPS = 150

_qsv_available: bool | None = None
# Recuerda si h264_qsv falló en tiempo de ejecución para no reintentarlo.
_qsv_failed_runtime: bool = False


async def _has_qsv() -> bool:
    """Detecta h264_qsv una sola vez y lo cachea."""
    global _qsv_available
    if _qsv_available is not None:
        return _qsv_available
    if shutil.which("ffmpeg") is None:
        _qsv_available = False
        return False
    try:
        result = await run_ffmpeg(["-hide_banner", "-encoders"], timeout=10)
        _qsv_available = "h264_qsv" in (result.stdout or "")
    except (ProcError, ProcTimeout):
        _qsv_available = False
    return _qsv_available


async def _should_use_qsv() -> bool:
    """Decide si usar h264_qsv según ENCODER y el historial de fallos."""
    encoder = settings.encoder
    if encoder == "libx264":
        return False
    if encoder == "h264_qsv":
        return True
    # auto: usar QSV solo si está disponible y no ha fallado antes.
    if _qsv_failed_runtime:
        return False
    return await _has_qsv()


def _pick_height(video_kbps: int, original_height: int | None) -> int:
    """Elige la altura objetivo según el bitrate de video calculado."""
    if video_kbps < 400:
        height = 360
    elif video_kbps < 800:
        height = 480
    else:
        height = 720
    if original_height and original_height > 0:
        height = min(height, original_height)
    return height


async def _recompress_sync(
    src: Path,
    dst: Path,
    target_bytes: int,
    duration: float,
    original_height: int | None = None,
    force_encoder: str | None = None,
    force_video_kbps: int | None = None,
) -> int:
    """Recomprime a un bitrate objetivo (una sola pasada).

    Devuelve el bitrate de video usado (kbps). Si force_encoder es "libx264",
    se salta la detección de QSV y se usa libx264 con el bitrate indicado.
    """
    if shutil.which("ffmpeg") is None:
        raise RecompressError("ffmpeg no está disponible.")

    # Margen de seguridad: 20% con QSV (menos preciso), 10% con libx264.
    use_qsv = force_encoder is None and await _should_use_qsv()
    margin = 0.80 if use_qsv else 0.90

    audio_kbps = _RECOMPRESS_AUDIO_KBPS
    if force_video_kbps is not None:
        video_kbps = max(int(force_video_kbps), 50)
        total_kbps = video_kbps + audio_kbps
    else:
        total_kbps = max(
            int((target_bytes * 8 * margin) / duration / 1000), audio_kbps + 50
        )
        video_kbps = total_kbps - audio_kbps
    if video_kbps >= 400:
        audio_kbps = 96
        total_kbps = max(total_kbps, audio_kbps + 50)
        video_kbps = total_kbps - audio_kbps

    height = _pick_height(video_kbps, original_height)
    logger.info(
        "Recompresión: bitrate video=%d kbps, audio=%d kbps, altura=%dp, margen=%.0f%%",
        video_kbps,
        audio_kbps,
        height,
        margin * 100,
    )

    timeout_s = settings.recompress_timeout_s

    async def _run(encoder: str, extra: list[str]) -> bool:
        args = [
            "-y",
            "-i",
            str(src),
            "-vf",
            f"scale=-2:{height}",
            "-c:v",
            encoder,
            *extra,
            "-b:v",
            f"{video_kbps}k",
            "-maxrate",
            f"{video_kbps}k",
            "-bufsize",
            f"{video_kbps * 2}k",
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_kbps}k",
            "-movflags",
            "+faststart",
            str(dst),
        ]
        try:
            result = await run_ffmpeg(args, timeout=timeout_s)
        except ProcTimeout:
            logger.warning(
                "Recompresión con %s excedió RECOMPRESS_TIMEOUT_S=%d; "
                "árbol de procesos terminado.",
                encoder,
                timeout_s,
            )
            dst.unlink(missing_ok=True)
            raise RecompressError(
                f"Recompresión excedió el tiempo máximo ({timeout_s} s)."
            )
        except ProcError as exc:
            logger.warning("Recompresión con %s falló: %s", encoder, exc)
            dst.unlink(missing_ok=True)
            return False
        if result.returncode != 0:
            tail = (result.stderr or "").strip().splitlines()[-1:] or ["error desconocido"]
            logger.warning("Encoder %s falló: %s", encoder, tail[0][:200])
            dst.unlink(missing_ok=True)
            return False
        if not dst.exists() or dst.stat().st_size <= 0:
            dst.unlink(missing_ok=True)
            return False
        return True

    global _qsv_failed_runtime
    if use_qsv:
        logger.info("Recompresión usando encoder h264_qsv")
        if await _run("h264_qsv", []):
            return video_kbps
        _qsv_failed_runtime = True
        logger.warning(
            "h264_qsv falló; se usará libx264 en los próximos videos (hasta reiniciar)."
        )

    logger.info("Recompresión usando encoder libx264 (preset veryfast)")
    if not await _run("libx264", ["-preset", "veryfast"]):
        raise RecompressError("Falló la recompresión con libx264.")
    return video_kbps


async def recompress_video(
    result: DownloadResult,
    target_bytes: int,
    original_height: int | None = None,
    on_status: Callable[[str], Awaitable[None]] | None = None,
) -> DownloadResult:
    """Recomprime el video para intentar que quepa en target_bytes.

    Si el primer intento se pasa del límite por menos del 25%, reintenta una
    vez con libx264 -preset veryfast y un bitrate ajustado al tamaño real.
    """
    if not result.duration or result.duration <= 0:
        raise RecompressError("No se conoce la duración; no se puede recomprimir.")

    if on_status is not None:
        await on_status("Comprimiendo video para que quepa en Discord...")

    dst = result.path.with_name(f"{result.path.stem}_rc.mp4")
    start = time.perf_counter()
    try:
        video_kbps = await _recompress_sync(
            result.path,
            dst,
            target_bytes,
            result.duration,
            original_height,
        )
    except RecompressError:
        raise
    except asyncio.CancelledError:
        # Cierre ordenado: borrar el temporal parcial y propagar.
        dst.unlink(missing_ok=True)
        raise
    except Exception as exc:
        dst.unlink(missing_ok=True)
        raise RecompressError(f"Falló la recompresión: {exc}") from exc

    if not dst.exists():
        raise RecompressError("Falló la recompresión: no se generó el archivo.")

    real_size = dst.stat().st_size
    logger.info(
        "Recompresión intento 1: estimado<=%d bytes, real=%d bytes (encoder inicial)",
        target_bytes,
        real_size,
    )
    logger.info(
        "Recompresión: bitrate objetivo=%d kbps, resultado=%.1f MB (límite %.1f MB)",
        video_kbps,
        real_size / (1024 * 1024),
        target_bytes / (1024 * 1024),
    )
    if real_size > target_bytes:
        logger.info(
            "Recompresión: sigue siendo demasiado grande (%.1f MB > %.1f MB)",
            real_size / (1024 * 1024),
            target_bytes / (1024 * 1024),
        )
    else:
        logger.info(
            "Recompresión: quedó en %.1f MB (cabe en el límite)",
            real_size / (1024 * 1024),
        )

    # Reintento si se pasa por menos del 25% del límite.
    if real_size > target_bytes and real_size <= target_bytes * 1.25:
        new_kbps = max(int(video_kbps * (target_bytes * 0.93 / real_size)), 50)
        logger.info(
            "Recompresión intento 2 con libx264: bitrate %d -> %d kbps "
            "(real %d > límite %d, dentro del 25%%)",
            video_kbps,
            new_kbps,
            real_size,
            target_bytes,
        )
        # El reintento escribe a un archivo aparte para no perder el intento 1
        # si ffmpeg falla o excede el timeout.
        retry_dst = dst.with_name(f"{dst.stem}_r2.mp4")
        try:
            await _recompress_sync(
                result.path,
                retry_dst,
                target_bytes,
                result.duration,
                original_height,
                "libx264",
                new_kbps,
            )
        except RecompressError as exc:
            logger.warning("Reintento de recompresión falló: %s", exc)
            retry_dst.unlink(missing_ok=True)
        else:
            if retry_dst.exists() and retry_dst.stat().st_size > 0:
                dst.unlink(missing_ok=True)
                retry_dst.replace(dst)
                real_size = dst.stat().st_size
                logger.info(
                    "Recompresión intento 2: estimado<=%d bytes, real=%d bytes "
                    "(encoder libx264, bitrate %d kbps)",
                    target_bytes,
                    real_size,
                    new_kbps,
                )
            else:
                retry_dst.unlink(missing_ok=True)

    logger.info("Recompresión completada en %.2f s", time.perf_counter() - start)

    final_size = dst.stat().st_size
    if final_size > target_bytes:
        logger.info(
            "Sigue pesando %.1f MB; se subirá a un host externo (límite %.1f MB)",
            final_size / (1024 * 1024),
            target_bytes / (1024 * 1024),
        )

    return DownloadResult(
        path=dst,
        title=result.title,
        recompressed=True,
        duration=result.duration,
        size=final_size,
        height=result.height,
        thumbnail=result.thumbnail,
        extractor=result.extractor,
        video_id=result.video_id,
        mode="recompress",
    )


def ffmpeg_available() -> bool:
    """Indica si el binario ffmpeg está disponible en el PATH."""
    return shutil.which("ffmpeg") is not None
