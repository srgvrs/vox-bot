"""Descarga de video con yt-dlp (+ ffmpeg).

Fase 2: una sola extracción con `yt-dlp -J --no-playlist` (CLI, matable) y
elección de formato ANTES de descargar, con escalones de calidad.

Tras el split (ver docs/refactor_downloader.md §4), este módulo conserva la
orquestación (`_download_sync`, `_download_largo`, `_download_video_base`,
`download_video`) y re-exporta los símbolos movidos a `media/types.py`,
`media/errors.py`, `media/urls.py`, `media/formats.py`, `media/ytdlp.py` y
`media/recompress.py`.
"""
import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

from config import settings
from media.errors import (  # re-export
    LargoRequerido,
    RecompressError,
    VideoError,
    VideoLoginRequiredError,
    VideoNetworkError,
    VideoRestrictedError,
    VideoTooLongError,
    VideoUnavailableError,
    VideoUnsupportedError,
)
from media.formats import (  # re-export
    _GENERIC_TITLES,
    _SIZE_MARGIN,
    _Candidate,
    _build_candidates,
    _build_format,
    _build_short_side_format,
    _estimate_size,
    _is_m4a_audio,
    _is_mp4_video,
    _is_single_mp4,
    _pick_host_formats,
    _pick_instagram_short_side,
    _pick_title,
    _short_side,
)
from media.recompress import (  # re-export
    _RECOMPRESS_AUDIO_KBPS,
    _RECOMPRESS_MIN_VIDEO_KBPS,
    _has_qsv,
    _pick_height,
    _qsv_available,
    _qsv_failed_runtime,
    _recompress_sync,
    _should_use_qsv,
    ffmpeg_available,
    recompress_video,
)
from media.types import DownloadResult, ProgressCallback  # re-export
from media.urls import (  # re-export
    _YT_HOSTS,
    _YT_ID_RE,
    _YT_PATH_RE,
    _YT_SHORT_RE,
    _host_allowed,
    _is_safe_url,
    extract_youtube_id,
)
from media.ytdlp import (  # re-export
    _EXTRACT_TIMEOUT_S,
    _download_with_format,
    _emit_progress,
    _extract_info_cli,
    _map_ytdlp_error,
    _normalize_thumbnail,
    _probe_duration,
    extract_info,
)

logger = logging.getLogger(__name__)

# Margen de seguridad sobre el límite de adjunto (97%).
_ATTACHMENT_SAFETY_MARGIN = 0.97


def _notify(
    loop: asyncio.AbstractEventLoop | None,
    on_status: Callable[[str], Awaitable[None]] | None,
    text: str,
) -> None:
    """Programa el callback de estado en el loop (desde un hilo)."""
    if loop is None or on_status is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(on_status(text), loop)
    except Exception:
        logger.debug("No se pudo programar el estado: %s", text)


async def _download_sync(
    url: str,
    out_path: Path,
    max_bytes: int | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    on_status: Callable[[str], Awaitable[None]] | None = None,
    on_progress: ProgressCallback | None = None,
    info: dict | None = None,
) -> tuple[Path, str, float | None, int, str | None, str | None, str | None, str | None, str]:
    """Descarga el video con escalones de formato (Fase 2).

    Devuelve (ruta, título, duración, altura, thumbnail, aviso, extractor,
    video_id, mode). mode ∈ {"attachment", "recompress", "host"}.

    Si `info` se pasa, se reutiliza (evita repetir `yt-dlp -J`).
    """
    _notify(loop, on_status, "Obteniendo información del video...")
    _emit_progress(on_progress, "analizado", "Analizando video")
    work_dir = out_path.parent
    if info is None:
        info = await _extract_info_cli(url, work_dir)

    # Carrusel de Instagram: tomar solo la primera entrada.
    notice: str | None = None
    entries = info.get("entries")
    if entries:
        entries = [e for e in entries if isinstance(e, dict)]
        if entries:
            if len(entries) > 1:
                notice = (
                    f"El enlace contiene {len(entries)} elementos; "
                    "se descarga solo el primero."
                )
                logger.info(
                    "Carrusel detectado (%d entradas); se usa la primera.",
                    len(entries),
                )
            info = entries[0]

    duration = info.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        duration = None
    title = _pick_title(info, out_path.stem)
    thumbnail = _normalize_thumbnail(info.get("thumbnail"))
    extractor = info.get("extractor_key") or info.get("extractor")
    video_id = info.get("id")
    if duration is not None and duration > settings.video_max_largo_min * 60:
        raise VideoTooLongError(
            f"El video dura más de {settings.video_max_largo_min} minutos."
        )
    if duration is not None and duration > settings.video_largo_umbral_min * 60:
        raise LargoRequerido(duration, info)

    webpage = (info.get("webpage_url") or url or "").lower()
    is_instagram = "instagram.com" in webpage
    is_long_instagram = (
        is_instagram
        and duration is not None
        and duration > settings.instagram_long_reel_seconds
    )
    logger.info(
        "Extracción: extractor=%s id=%s dominio=%s duración=%s instagram=%s long_reel=%s",
        extractor,
        video_id,
        urlparse(url).hostname,
        f"{duration:.1f}s" if duration is not None else "desconocida",
        is_instagram,
        is_long_instagram,
    )

    # Instagram reel largo: flujo dedicado (lado corto <= 480).
    if is_long_instagram:
        picked_ig = _pick_instagram_short_side(info, duration, max_bytes or 0)
        if picked_ig is not None:
            video_fmt, audio_fmt, short_side, est_size = picked_ig
            logger.info(
                "Instagram reel largo: lado corto=%dp, tamaño estimado ~%d bytes "
                "(límite adjunto %d bytes)",
                short_side,
                est_size,
                max_bytes or 0,
            )
            if audio_fmt is not None:
                fmt = f"{video_fmt['format_id']}+{audio_fmt['format_id']}"
            else:
                fmt = video_fmt["format_id"]
            height = short_side
        else:
            height = 480
            logger.info(
                "Instagram reel largo sin formatos con lado corto; se usa %dp",
                height,
            )
            fmt = _build_short_side_format(height)
        _notify(loop, on_status, f"Descargando video ({height}p)...")
        _emit_progress(on_progress, "formato", f"Formato elegido: {height}p")
        _emit_progress(on_progress, "descargando", f"Descargando video ({height}p)")
        final_path = await _download_with_format(
            url, out_path, fmt, on_progress=on_progress
        )
        if final_path is None:
            raise VideoUnavailableError("No se pudo descargar el video.")
        if duration is None:
            probed = await _probe_duration(final_path)
            if probed is not None:
                duration = probed
        logger.info(
            "Tamaño real final: %d bytes (lado corto %dp, dominio=%s, duración=%s)",
            final_path.stat().st_size,
            height,
            urlparse(url).hostname,
            f"{duration:.1f}s" if duration is not None else "desconocida",
        )
        return (
            final_path,
            title,
            duration,
            height,
            thumbnail,
            notice,
            extractor,
            video_id,
            "attachment",
        )

    # Escalones de formato: elegir ANTES de descargar.
    limit_bytes = max_bytes or (settings.upload_limit_mb * 1024 * 1024)
    candidates = _build_candidates(info, duration, limit_bytes)

    chosen: _Candidate | None = None
    for cand in candidates:
        if cand.est_size <= limit_bytes:
            chosen = cand
            logger.info(
                "Candidato elegido: %s (estimado %.1f MB <= LIM %.1f MB)",
                cand.label,
                cand.est_size / (1024 * 1024),
                limit_bytes / (1024 * 1024),
            )
            break
        logger.info(
            "Candidato descartado: %s (estimado %.1f MB > LIM %.1f MB)",
            cand.label,
            cand.est_size / (1024 * 1024),
            limit_bytes / (1024 * 1024),
        )

    # Descargar el elegido; si el tamaño real excede LIM, probar el siguiente.
    if chosen is not None:
        idx = candidates.index(chosen)
        for cand in candidates[idx:]:
            _notify(loop, on_status, f"Descargando video ({cand.height}p)...")
            _emit_progress(
                on_progress, "formato", f"Formato elegido: {cand.height}p"
            )
            _emit_progress(
                on_progress, "descargando", f"Descargando video ({cand.height}p)"
            )
            final_path = await _download_with_format(
                url,
                out_path,
                cand.format_spec,
                max_filesize=limit_bytes,
                on_progress=on_progress,
            )
            if final_path is None:
                logger.info(
                    "Descarte por --max-filesize: %s", cand.label
                )
                continue
            real = final_path.stat().st_size
            if real > limit_bytes:
                logger.info(
                    "Descarte por tamaño real: %s (%.1f MB > LIM %.1f MB)",
                    cand.label,
                    real / (1024 * 1024),
                    limit_bytes / (1024 * 1024),
                )
                final_path.unlink(missing_ok=True)
                continue
            logger.info(
                "Descarga OK: %s, real %.1f MB (LIM %.1f MB)",
                cand.label,
                real / (1024 * 1024),
                limit_bytes / (1024 * 1024),
            )
            if duration is None:
                probed = await _probe_duration(final_path)
                if probed is not None:
                    duration = probed
            return (
                final_path,
                title,
                duration,
                cand.height,
                thumbnail,
                notice,
                extractor,
                video_id,
                "attachment",
            )

    # Ningún candidato cabe: decidir recompresión vs host.
    smallest = min(candidates, key=lambda c: c.est_size) if candidates else None
    duration_known = duration is not None and duration > 0
    duration_min = (duration or 0) / 60
    recompress_allowed = (
        settings.recompress_enabled
        and settings.recompress_max_minutes > 0
        and duration_known
        and duration_min <= settings.recompress_max_minutes
    )
    kbps = 0
    if duration_known and duration and duration > 0:
        kbps = int((limit_bytes * 8 / 1000 / duration) - _RECOMPRESS_AUDIO_KBPS)
    can_recompress = (
        recompress_allowed
        and smallest is not None
        and kbps >= _RECOMPRESS_MIN_VIDEO_KBPS
    )

    if can_recompress and smallest is not None:
        source_mb = smallest.est_size / (1024 * 1024)
        max_source_mb = settings.recompress_max_source_mb
        if max_source_mb > 0 and source_mb > max_source_mb:
            logger.info(
                "Recompresión descartada: candidato más pequeño %.1f MB > "
                "RECOMPRESS_MAX_SOURCE_MB=%d",
                source_mb,
                max_source_mb,
            )
            can_recompress = False
        else:
            logger.info(
                "Recompresión elegida: candidato %s (%.1f MB), kbps=%d",
                smallest.label,
                source_mb,
                kbps,
            )

    if can_recompress and smallest is not None:
        _notify(loop, on_status, f"Descargando video ({smallest.height}p)...")
        _emit_progress(
            on_progress, "formato", f"Formato elegido: {smallest.height}p"
        )
        _emit_progress(
            on_progress, "descargando", f"Descargando video ({smallest.height}p)"
        )
        final_path = await _download_with_format(
            url,
            out_path,
            smallest.format_spec,
            max_filesize=None,
            on_progress=on_progress,
        )
        if final_path is None:
            raise VideoUnavailableError("No se pudo descargar el video.")
        if duration is None:
            probed = await _probe_duration(final_path)
            if probed is not None:
                duration = probed
        logger.info(
            "Descarga para recompresión OK: %s, real %.1f MB",
            smallest.label,
            final_path.stat().st_size / (1024 * 1024),
        )
        return (
            final_path,
            title,
            duration,
            smallest.height,
            thumbnail,
            notice,
            extractor,
            video_id,
            "recompress",
        )

    # Host externo: descargar a HOST_VIDEO_HEIGHT (nunca 720p).
    host_height = settings.host_video_height
    logger.info(
        "Ningún candidato cabe y no se recompone; se descarga a %dp para host externo",
        host_height,
    )
    _notify(loop, on_status, f"Descargando video ({host_height}p)...")
    _emit_progress(on_progress, "formato", f"Formato elegido: {host_height}p")
    _emit_progress(
        on_progress, "descargando", f"Descargando video ({host_height}p)"
    )
    fmt = _build_format(host_height)
    final_path = await _download_with_format(
        url, out_path, fmt, on_progress=on_progress
    )
    if final_path is None:
        raise VideoUnavailableError("No se pudo descargar el video.")
    if duration is None:
        probed = await _probe_duration(final_path)
        if probed is not None:
            duration = probed
    logger.info(
        "Descarga para host OK: %dp, real %.1f MB",
        host_height,
        final_path.stat().st_size / (1024 * 1024),
    )
    return (
        final_path,
        title,
        duration,
        host_height,
        thumbnail,
        notice,
        extractor,
        video_id,
        "host",
    )


async def download_video(
    url: str,
    max_bytes: int | None = None,
    on_status: Callable[[str], Awaitable[None]] | None = None,
    on_progress: ProgressCallback | None = None,
    info: dict | None = None,
) -> DownloadResult:
    """Descarga normal; si el video es largo, usa el modo largo."""
    try:
        return await _download_video_base(
            url, max_bytes, on_status, on_progress, info
        )
    except LargoRequerido as exc:
        return await _download_largo(url, exc, on_status, on_progress)


async def _download_largo(url, exc, on_status, on_progress) -> DownloadResult:
    from media.modo_largo import ModoLargoError, descargar_largo

    info = exc.info
    if not info:
        raise VideoUnavailableError("No se pudo preparar el video largo.")
    if on_status is not None:
        await on_status(
            f"⏳ Video largo ({int(exc.duration // 60)} min): se baja a 240p y se sube a un host"
        )
    from services.video_queue import extend_timeout
    extend_timeout(settings.video_timeout_largo_s)
    from utils.limpieza_temp import limpiar_temp

    await asyncio.to_thread(limpiar_temp)
    carpeta = settings.temp_dir / uuid.uuid4().hex
    try:
        path = await descargar_largo(url, info, carpeta, on_progress)
    except ModoLargoError as err:
        raise VideoUnavailableError(str(err)) from err
    return DownloadResult(
        path=path,
        title=_pick_title(info, path.stem),
        recompressed=False,
        duration=exc.duration,
        size=path.stat().st_size,
        thumbnail=_normalize_thumbnail(info.get("thumbnail")),
        extractor=info.get("extractor_key") or info.get("extractor"),
        video_id=info.get("id"),
        mode="host",
    )


async def _download_video_base(
    url: str,
    max_bytes: int | None = None,
    on_status: Callable[[str], Awaitable[None]] | None = None,
    on_progress: ProgressCallback | None = None,
    info: dict | None = None,
) -> DownloadResult:
    """Descarga un video (máx. 720p) y devuelve el resultado con metadatos.

    Si `info` se pasa, se reutiliza (evita repetir `yt-dlp -J`).
    """
    if not _is_safe_url(url):
        raise VideoUnavailableError("La URL no es válida o apunta a un host no permitido.")

    logger.info("Solicitud /video para dominio: %s", urlparse(url).hostname)

    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.temp_dir / uuid.uuid4().hex

    if on_status is not None:
        await on_status("Buscando video...")

    start = time.perf_counter()
    loop = asyncio.get_running_loop()
    # La concurrencia la controla services/video_queue.py (Fase 1).
    try:
        (
            path,
            title,
            duration,
            height,
            thumbnail,
            notice,
            extractor,
            video_id,
            mode,
        ) = await _download_sync(
            url, out_path, max_bytes, loop, on_status, on_progress, info=info
        )
    except VideoError:
        raise
    except yt_dlp.utils.DownloadError as exc:
        raise _map_ytdlp_error(exc, url) from exc
    logger.info(
        "Descarga completada en %.2f s (mode=%s)", time.perf_counter() - start, mode
    )

    size = path.stat().st_size
    return DownloadResult(
        path=path,
        title=title,
        recompressed=False,
        duration=duration,
        size=size,
        height=height,
        thumbnail=thumbnail,
        notice=notice,
        extractor=extractor,
        video_id=video_id,
        mode=mode,
    )


