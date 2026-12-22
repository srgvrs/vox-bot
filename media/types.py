"""Tipos compartidos del módulo de descarga de video."""
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# Tipo del callback de progreso: recibe un evento corto y el texto de estado.
ProgressCallback = Callable[[str, str], None]


@dataclass
class DownloadResult:
    """Resultado de una descarga: ruta, metadatos y si fue recomprimido."""

    path: Path
    title: str
    recompressed: bool
    duration: float | None
    size: int
    height: int | None = None
    thumbnail: str | None = None
    notice: str | None = None
    extractor: str | None = None
    video_id: str | None = None
    # "attachment" | "recompress" | "host"
    mode: str | None = None
