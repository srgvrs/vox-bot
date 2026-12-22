"""Excepciones del módulo de descarga de video."""


class VideoError(Exception):
    """Error de descarga de video con mensaje apto para el usuario."""


class VideoTooLongError(VideoError):
    """El video supera la duración máxima permitida."""


class LargoRequerido(VideoError):
    """El video supera el umbral de modo largo y debe procesarse como largo."""

    def __init__(self, duration: float, info: dict | None = None) -> None:
        super().__init__("modo largo")
        self.duration = duration
        self.info = info


class VideoUnavailableError(VideoError):
    """El video es privado, no está disponible o la URL no es válida."""


class VideoRestrictedError(VideoError):
    """El video está restringido por edad o por región."""


class VideoUnsupportedError(VideoError):
    """La URL no es soportada por yt-dlp."""


class VideoNetworkError(VideoError):
    """Fallo de red al contactar con el origen del video."""


class VideoLoginRequiredError(VideoError):
    """El origen exige iniciar sesión (p. ej. Instagram)."""


class RecompressError(VideoError):
    """Falló la recompresión con ffmpeg."""
