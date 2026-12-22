"""Validación de URLs y extracción de IDs de YouTube (sin red)."""
import ipaddress
import re
import socket
from urllib.parse import parse_qs, urlparse

from config import settings

# Regex para extraer el ID de YouTube sin red.
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_PATH_RE = re.compile(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})")
_YT_SHORT_RE = re.compile(r"^youtu\.be$")
_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def _host_allowed(host: str) -> bool:
    """Comprueba si el host (o un subdominio) está en ALLOWED_VIDEO_DOMAINS."""
    host = host.lower().rstrip(".")
    for domain in settings.allowed_video_domains:
        if host == domain or host.endswith("." + domain):
            return True
    return False


def _is_safe_url(url: str) -> bool:
    """Solo permite http/https, dominios permitidos y rechaza hosts internos."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    if host.lower() in ("localhost", "127.0.0.1", "::1"):
        return False
    if not _host_allowed(host):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    return True


def extract_youtube_id(url: str) -> str | None:
    """Extrae el ID de un video de YouTube sin hacer red.

    Soporta watch?v=, youtu.be/<id>, /shorts/<id>, /embed/<id>, /live/<id>.
    Devuelve None si no es YouTube o el ID no es válido.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    if _YT_SHORT_RE.match(host):
        candidate = parsed.path.lstrip("/").split("/")[0]
        return candidate if _YT_ID_RE.match(candidate) else None
    if host not in _YT_HOSTS:
        return None
    if parsed.path == "/watch":
        values = parse_qs(parsed.query).get("v") or []
        if values and _YT_ID_RE.match(values[0]):
            return values[0]
        return None
    match = _YT_PATH_RE.match(parsed.path)
    if match:
        return match.group(1)
    return None
