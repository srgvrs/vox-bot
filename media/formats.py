"""Selección de formatos de yt-dlp y metadatos de título."""
import logging
from dataclasses import dataclass

from config import settings

logger = logging.getLogger(__name__)

# Margen sobre el tamaño estimado de cada candidato (5%).
_SIZE_MARGIN = 1.05


def _short_side(fmt: dict) -> int | None:
    """Lado corto del formato (min(width, height)); en vertical height es el largo."""
    w = fmt.get("width")
    h = fmt.get("height")
    if isinstance(w, int) and w > 0 and isinstance(h, int) and h > 0:
        return min(w, h)
    if isinstance(h, int) and h > 0:
        return h
    return None


def _build_format(height: int | None = None) -> str:
    height = height or settings.max_video_height
    return (
        f"bv*[height<={height}][vcodec^=avc1]+ba[acodec^=mp4a]"
        f"/bv*[height<={height}]+ba"
        f"/b[height<={height}]"
        f"/bv*+ba"
        f"/b"
    )


def _build_short_side_format(short_side: int) -> str:
    """Formato limitado por el lado corto (para verticales de Instagram)."""
    return _build_format(short_side)


def _estimate_size(fmt: dict, duration: float | None) -> int | None:
    """Estima el tamaño de un formato en bytes (filesize, approx o bitrate*duración)."""
    size = fmt.get("filesize")
    if isinstance(size, (int, float)) and size > 0:
        return int(size)
    approx = fmt.get("filesize_approx")
    if isinstance(approx, (int, float)) and approx > 0:
        return int(approx)
    if duration and duration > 0:
        for key in ("tbr", "abr"):
            rate = fmt.get(key)
            if isinstance(rate, (int, float)) and rate > 0:
                return int(rate * duration * 125)
    return None


@dataclass
class _Candidate:
    """Candidato de descarga: selector por atributos y tamaño estimado."""

    format_spec: str
    height: int
    est_size: int
    label: str




def _is_mp4_video(fmt: dict) -> bool:
    """Video mp4 (avc1) con altura conocida."""
    if fmt.get("vcodec") in (None, "none"):
        return False
    if not str(fmt.get("vcodec", "")).startswith("avc1"):
        return False
    ext = (fmt.get("ext") or "").lower()
    if ext and ext != "mp4":
        return False
    return isinstance(fmt.get("height"), int) and fmt["height"] > 0


def _is_m4a_audio(fmt: dict) -> bool:
    """Audio m4a (mp4a) sin video."""
    if fmt.get("acodec") in (None, "none"):
        return False
    if fmt.get("vcodec") not in (None, "none"):
        return False
    ext = (fmt.get("ext") or "").lower()
    return ext in ("m4a", "mp4")


def _is_single_mp4(fmt: dict) -> bool:
    """Formato único mp4 con video y audio."""
    if fmt.get("vcodec") in (None, "none"):
        return False
    if fmt.get("acodec") in (None, "none"):
        return False
    ext = (fmt.get("ext") or "").lower()
    if ext and ext != "mp4":
        return False
    return isinstance(fmt.get("height"), int) and fmt["height"] > 0


def _video_selector(height: int) -> str:
    """Selector por atributos para el video a cierta altura (sin IDs exactos)."""
    return (
        f"bv[height={height}][vcodec^=avc1][ext=mp4]"
        f"/bv[height={height}][vcodec^=avc1]"
        f"/bv[height={height}]"
        f"/bv[height<={height}]"
    )


def _audio_selector(kind: str) -> str:
    """Selector de audio m4a: 'best' (mayor abr) o 'min' (menor abr)."""
    prefix = "ba" if kind == "best" else "wa"
    return f"{prefix}[acodec^=mp4a][ext=m4a]/{prefix}[acodec^=mp4a]/{prefix}"


def _merge_selector(height: int, audio_kind: str) -> str:
    """Selector video+audio con respaldos para no depender de IDs exactos."""
    video = _video_selector(height)
    audio = _audio_selector(audio_kind)
    return f"({video})+({audio})/({video})/b[height<={height}]/b"


def _build_candidates(
    info: dict, duration: float | None, limit_bytes: int
) -> list[_Candidate]:
    """Construye candidatos de mayor a menor calidad (altura <= MAX_VIDEO_HEIGHT).

    Para cada altura: primero el mejor audio m4a, luego el de menor bitrate.
    Los selectores usan atributos (altura/códec/formato), no IDs exactos, porque
    yt-dlp puede renombrar o cambiar los IDs entre extracciones.
    Devuelve la lista ordenada por altura descendente (sin filtrar por tamaño).
    """
    formats = info.get("formats") or []
    max_height = settings.max_video_height

    videos = [
        f
        for f in formats
        if _is_mp4_video(f) and f["height"] <= max_height and f.get("format_id")
    ]
    audios = [f for f in formats if _is_m4a_audio(f) and f.get("format_id")]
    singles = [
        f
        for f in formats
        if _is_single_mp4(f) and f["height"] <= max_height and f.get("format_id")
    ]

    # Audio: mejor (mayor abr) y menor (menor abr).
    def _abr(f: dict) -> float:
        v = f.get("abr")
        return float(v) if isinstance(v, (int, float)) and v > 0 else 0.0

    best_audio = max(audios, key=_abr) if audios else None
    worst_audio = min(audios, key=_abr) if audios else None

    # Agrupar videos por altura; dentro de cada altura, el de mayor tbr.
    by_height: dict[int, list[dict]] = {}
    for f in videos:
        by_height.setdefault(int(f["height"]), []).append(f)

    candidates: list[_Candidate] = []
    for height in sorted(by_height.keys(), reverse=True):
        group = sorted(
            by_height[height],
            key=lambda f: float(f.get("tbr") or 0),
            reverse=True,
        )
        video = group[0]
        v_size = _estimate_size(video, duration)
        if v_size is None:
            continue
        # 1) mejor audio m4a
        if best_audio is not None:
            a_size = _estimate_size(best_audio, duration) or 0
            total = int((v_size + a_size) * _SIZE_MARGIN)
            candidates.append(
                _Candidate(
                    format_spec=_merge_selector(height, "best"),
                    height=height,
                    est_size=total,
                    label=f"{height}p+audio_best",
                )
            )
        # 2) audio de menor bitrate (si es distinto)
        if worst_audio is not None and (
            best_audio is None
            or worst_audio["format_id"] != best_audio["format_id"]
        ):
            a_size = _estimate_size(worst_audio, duration) or 0
            total = int((v_size + a_size) * _SIZE_MARGIN)
            candidates.append(
                _Candidate(
                    format_spec=_merge_selector(height, "min"),
                    height=height,
                    est_size=total,
                    label=f"{height}p+audio_min",
                )
            )
        # 3) video sin audio (por si no hay pista m4a)
        if best_audio is None:
            candidates.append(
                _Candidate(
                    format_spec=f"{_video_selector(height)}/b[height<={height}]/b",
                    height=height,
                    est_size=int(v_size * _SIZE_MARGIN),
                    label=f"{height}p+no_audio",
                )
            )

    # Formatos únicos mp4 (con audio) como respaldo.
    for f in sorted(singles, key=lambda x: int(x["height"]), reverse=True):
        size = _estimate_size(f, duration)
        if size is None:
            continue
        height = int(f["height"])
        candidates.append(
            _Candidate(
                format_spec=(
                    f"b[height={height}][ext=mp4]"
                    f"/b[height={height}]"
                    f"/b[height<={height}]/b"
                ),
                height=height,
                est_size=int(size * _SIZE_MARGIN),
                label=f"{height}p+single",
            )
        )

    # Orden final: por altura descendente, luego por tamaño ascendente.
    candidates.sort(key=lambda c: (-c.height, c.est_size))
    logger.info(
        "Candidatos considerados (LIM=%d bytes): %s",
        limit_bytes,
        ", ".join(
            f"{c.label}={c.est_size / (1024 * 1024):.1f}MB" for c in candidates
        )
        or "(ninguno)",
    )
    return candidates


def _pick_video_audio(
    formats: list[dict],
    duration: float | None,
    max_bytes: int,
    max_short_side: int,
    *,
    prefer_avc: bool = True,
) -> tuple[dict, dict | None, int, int] | None:
    """Elige (video, audio, lado_corto, tamaño_estimado) con lado corto <= max_short_side.

    - Audio: el más ligero con abr >= 96 (si no hay, el más ligero disponible).
    - Video: si prefer_avc, prioriza códec avc1; luego ordena por lado corto
      descendente. Elige el primero que quepa en max_bytes; si ninguno cabe,
      el de menor lado corto.
    - Devuelve None si no hay formatos de video utilizables.
    """
    videos: list[tuple[dict, int]] = []
    for f in formats:
        if f.get("vcodec") in (None, "none"):
            continue
        side = _short_side(f)
        if side is not None and side <= max_short_side:
            videos.append((f, side))
    if not videos:
        return None
    audios = [
        f
        for f in formats
        if f.get("acodec") not in (None, "none")
        and f.get("vcodec") in (None, "none")
    ]

    def _audio_size(f: dict) -> int:
        return _estimate_size(f, duration) or 0

    audio_candidates = [
        f for f in audios if isinstance(f.get("abr"), (int, float)) and f["abr"] >= 96
    ]
    if not audio_candidates:
        audio_candidates = audios
    audio = min(audio_candidates, key=_audio_size) if audio_candidates else None
    audio_size = _audio_size(audio) if audio else 0

    def _video_key(item: tuple[dict, int]) -> tuple[int, int]:
        f, side = item
        is_avc = 1 if str(f.get("vcodec", "")).startswith("avc1") else 0
        return (is_avc if prefer_avc else 0, side)

    videos_sorted = sorted(videos, key=_video_key, reverse=True)

    chosen: dict | None = None
    chosen_side = 0
    chosen_size = 0
    for f, side in videos_sorted:
        v_size = _estimate_size(f, duration)
        if v_size is None:
            continue
        total = int((v_size + audio_size) * _SIZE_MARGIN)
        if total <= max_bytes:
            chosen = f
            chosen_side = side
            chosen_size = total
            break

    if chosen is None:
        chosen, chosen_side = min(videos, key=lambda item: item[1])
        v_size = _estimate_size(chosen, duration) or 0
        chosen_size = int((v_size + audio_size) * _SIZE_MARGIN)

    return chosen, audio, chosen_side or 0, chosen_size


def _pick_host_formats(
    info: dict, duration: float | None, max_bytes: int
) -> tuple[dict, dict, int, int] | None:
    """Elige (video, audio, altura, tamaño_estimado) para host externo.

    Devuelve None si no hay formatos utilizables.
    """
    formats = info.get("formats") or []
    picked = _pick_video_audio(
        formats, duration, max_bytes, settings.host_video_height
    )
    if picked is None:
        # Sin formatos con altura (p. ej. Instagram): usar el mejor disponible.
        fallback = [
            f
            for f in formats
            if f.get("vcodec") not in (None, "none") and f.get("format_id")
        ]
        if not fallback:
            return None
        best = max(
            fallback,
            key=lambda f: _estimate_size(f, duration) or 0,
        )
        logger.info(
            "Sin formatos con altura; se usa el mejor disponible (%s)",
            best.get("format_id"),
        )
        return best, None, 0, _estimate_size(best, duration) or 0

    chosen, audio, short_side, chosen_size = picked
    if chosen_size > max_bytes:
        logger.warning(
            "Ningún formato cabe en HOST_MAX_MB=%d; se usa el de menor lado corto (%dp, ~%d bytes)",
            settings.host_max_mb,
            short_side,
            chosen_size,
        )
    return chosen, audio, short_side, chosen_size


_GENERIC_TITLES = {
    "",
    "instagram",
    "video",
    "reel",
    "post",
    "untitled",
    "tiktok",
    "x",
    "twitter",
}


def _pick_title(info: dict, fallback_stem: str) -> str:
    """Elige un título útil; usa @uploader si falta y recorta a 100 caracteres."""
    title = (info.get("title") or "").strip()
    if title and title.lower() not in _GENERIC_TITLES:
        return title[:100]
    uploader = (info.get("uploader") or info.get("uploader_id") or "").strip()
    if uploader:
        if not uploader.startswith("@"):
            uploader = "@" + uploader
        return f"Video de {uploader}"[:100]
    if "instagram.com" in (info.get("webpage_url") or ""):
        return "Video de Instagram"
    return fallback_stem[:100]


def _pick_instagram_short_side(
    info: dict, duration: float | None, max_bytes: int
) -> tuple[dict, dict | None, int, int] | None:
    """Elige formato para un reel largo de Instagram limitando el lado corto a 480.

    Devuelve (video, audio, lado_corto, tamaño_estimado) o None si no hay formatos.
    """
    return _pick_video_audio(
        info.get("formats") or [], duration, max_bytes, 480
    )
