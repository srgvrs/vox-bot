"""Descarga y extracción de texto de páginas web, con circuit breaker."""
from __future__ import annotations

import asyncio
import logging
import re
import ssl
import time
from urllib.parse import urlparse

import aiohttp
import certifi

from config import settings
from utils.cache import TTLCache

try:  # trafilatura es opcional; si falta, se usa el extractor de respaldo.
    import trafilatura  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - depende del entorno
    trafilatura = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# --- Configuración interna -------------------------------------------------

_FETCH_RETRIES = 2
_FETCH_BACKOFF_S = 0.5
_FETCH_MAX_BYTES = 512 * 1024  # 512 KB por página
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Caché de texto extraído de páginas (por URL).
_page_cache: TTLCache[str] = TTLCache(ttl_seconds=600)

# Circuit breaker por host.
_host_failures: dict[str, int] = {}
_host_skip_until: dict[str, float] = {}

# Regex para extraer texto del HTML (respaldo cuando trafilatura no está).
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEADING_RE = re.compile(r"<h[1-3][^>]*>(.*?)</h[1-3]>", re.IGNORECASE | re.DOTALL)
_ARTICLE_RE = re.compile(r"<article[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL)
_MAIN_RE = re.compile(r"<main[^>]*>(.*?)</main>", re.IGNORECASE | re.DOTALL)
# Etiquetas cuyo contenido nunca es texto visible para el usuario.
_DROP_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "head")
_DROP_RE = re.compile(
    r"<(" + "|".join(_DROP_TAGS) + r")\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
# También se eliminan etiquetas de apertura sueltas (p. ej. <script src=...>).
_DROP_OPEN_RE = re.compile(
    r"<(" + "|".join(_DROP_TAGS) + r")\b[^>]*/?>",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Heurística para detectar bloques que son código (JS/CSS) y no prosa.
_CODE_MARKERS = (
    "function(",
    "function (",
    "=>",
    "var ",
    "let ",
    "const ",
    "document.",
    "window.",
    "addEventListener",
    "querySelector",
    "@media",
    "!important",
    "px;",
    "px }",
    "px}",
    "margin:",
    "padding:",
    "font-size:",
    "background:",
    "color:",
    "display:",
    "position:",
    "z-index:",
)
_CODE_CHARS = set("{};=<>")

# Frases de boilerplate que se eliminan del texto extraído de páginas.
_BOILERPLATE_PHRASES = (
    "aceptar cookies",
    "aceptar todas",
    "política de cookies",
    "politica de cookies",
    "suscríbete",
    "suscribete",
    "inicia sesión",
    "inicia sesion",
    "regístrate",
    "registrate",
    "compartir en",
    "síguenos",
    "siguenos",
    "todos los derechos reservados",
    "all rights reserved",
    "privacy policy",
    "terms of service",
    "cookie policy",
    "skip to content",
    "saltar al contenido",
    "menú principal",
    "menu principal",
)


async def fetch_page_text(
    url: str,
    query: str = "",
    max_chars: int | None = None,
) -> str:
    """Descarga una URL y devuelve texto plano (título + cuerpo) o '' si falla.

    - Respeta el circuit breaker por host.
    - Usa caché TTL por URL (la caché guarda el texto ya extraído y filtrado
      por relevancia; si se pide con otra `query`, se re-extrae del HTML).
    - Timeout y reintentos cortos.
    - `query` se usa para seleccionar los fragmentos más relevantes.
    - `max_chars` limita el tamaño del texto devuelto (por fuente).
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""

    limit = max_chars if max_chars is not None else settings.web_fetch_max_chars

    # La caché guarda el texto ya filtrado; solo se reutiliza si no hay query
    # (o si la query coincide con la que se usó al guardar).
    cache_key = f"{url}|{query}|{limit}"
    cached = _page_cache.get(cache_key)
    if cached is not None:
        return cached

    host = (urlparse(url).hostname or "").lower()
    if host and _is_host_skipped(host):
        return ""

    text = await _fetch_with_retries(url, query=query, max_chars=limit)
    if text:
        _page_cache.set(cache_key, text)
        if host:
            _record_host_success(host)
    elif host:
        _record_host_failure(host)
    return text


async def _fetch_with_retries(
    url: str, query: str = "", max_chars: int | None = None
) -> str:
    timeout = aiohttp.ClientTimeout(total=settings.web_fetch_timeout_s)
    headers = {
        "User-Agent": _FETCH_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    last_exc: Exception | None = None
    for attempt in range(_FETCH_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(
                timeout=timeout, connector=aiohttp.TCPConnector(ssl=ssl_ctx)
            ) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status >= 400:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                        )
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "html" not in ctype and "text" not in ctype:
                        return ""
                    raw = await resp.content.read(_FETCH_MAX_BYTES)
                    html = raw.decode("utf-8", errors="ignore")
                    return _extract_text(html, query=query, max_chars=max_chars)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < _FETCH_RETRIES:
                await asyncio.sleep(_FETCH_BACKOFF_S * (attempt + 1))
                continue
    logger.info("Fetch falló para %s: %s", url, last_exc)
    return ""


def _extract_text(
    html: str, query: str = "", max_chars: int | None = None
) -> str:
    """Extrae título + titulares + texto principal del HTML.

    - Usa `trafilatura` para extraer el contenido principal (sin scripts,
      estilos, menús ni boilerplate). Si no está disponible o falla, cae a
      un extractor de respaldo basado en regex que elimina explícitamente
      `script`, `style`, `noscript`, `template`, `svg`, `iframe` y `head`.
    - Descarta bloques que parezcan código (JS/CSS).
    - Si se pasa `query`, selecciona los fragmentos más relevantes.
    - Trunca a `max_chars` (o `settings.web_fetch_max_chars`).
    """
    limit = max_chars if max_chars is not None else settings.web_fetch_max_chars

    title = _extract_title(html)
    headings = _extract_headings(html)
    body = _extract_main_body(html)

    body = _strip_boilerplate(body)
    body = _drop_code_blocks(body)

    if query:
        body = _select_relevant(body, query, limit)

    parts: list[str] = []
    if title:
        parts.append(title)
    if headings:
        head_block = "\n".join(f"• {h}" for h in headings[:15])
        parts.append(head_block)
    if body:
        parts.append(body)

    text = "\n".join(parts).strip()
    return text[:limit]


def _extract_title(html: str) -> str:
    """Devuelve el <title> del documento, o '' si no hay."""
    match = _TITLE_RE.search(html)
    if not match:
        return ""
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", match.group(1))).strip()


def _extract_headings(html: str) -> list[str]:
    """Devuelve los encabezados h1-h3 únicos, sin HTML ni código."""
    # Se eliminan primero los bloques que nunca son texto visible.
    cleaned_html = _DROP_RE.sub(" ", html)
    cleaned_html = _DROP_OPEN_RE.sub(" ", cleaned_html)
    headings: list[str] = []
    for m in _HEADING_RE.finditer(cleaned_html):
        h = _WS_RE.sub(" ", _TAG_RE.sub(" ", m.group(1))).strip()
        if h and h not in headings and not _looks_like_code(h):
            headings.append(h)
    return headings


def _extract_main_body(html: str) -> str:
    """Extrae el texto principal del HTML.

    Intenta `trafilatura` primero; si no está o devuelve vacío, usa el
    extractor de respaldo (article/main o documento completo, con las
    etiquetas de script/style/noscript/template/svg/iframe/head eliminadas).
    """
    if trafilatura is not None:
        try:
            extracted = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=False,
                include_images=False,
                include_links=False,
                favor_precision=True,
            )
            if extracted and extracted.strip():
                return _WS_RE.sub(" ", extracted).strip()
        except Exception:
            logger.exception("trafilatura falló; se usa el extractor de respaldo")

    # Respaldo: eliminar etiquetas no visibles y quedarse con article/main.
    cleaned_html = _DROP_RE.sub(" ", html)
    cleaned_html = _DROP_OPEN_RE.sub(" ", cleaned_html)

    body_html = cleaned_html
    article_match = _ARTICLE_RE.search(cleaned_html)
    if article_match:
        body_html = article_match.group(1)
    else:
        main_match = _MAIN_RE.search(cleaned_html)
        if main_match:
            body_html = main_match.group(1)

    cleaned = _TAG_RE.sub(" ", body_html)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return cleaned


def _looks_like_code(text: str) -> bool:
    """Heurística: True si el texto parece código JS/CSS y no prosa."""
    if not text:
        return False
    lowered = text.lower()
    if any(marker in lowered for marker in _CODE_MARKERS):
        return True
    # Densidad de caracteres típicos de código.
    code_chars = sum(1 for ch in text if ch in _CODE_CHARS)
    if len(text) >= 20 and code_chars / len(text) > 0.15:
        return True
    return False


def _drop_code_blocks(text: str) -> str:
    """Elimina oraciones/bloques que parezcan código JS/CSS."""
    if not text:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", text)
    kept = [p for p in parts if p.strip() and not _looks_like_code(p)]
    result = " ".join(kept).strip()
    return result if result else text


def _select_relevant(text: str, query: str, max_chars: int) -> str:
    """Selecciona los fragmentos más relevantes a `query`, en orden original.

    Puntúa cada oración por solapamiento con los tokens de la consulta y
    conserva las mejores hasta agotar `max_chars`. Si no hay solapamiento,
    devuelve el texto truncado.
    """
    tokens = [t for t in re.findall(r"\w+", query.lower()) if len(t) >= 3]
    if not tokens or not text:
        return text[:max_chars]

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    if not sentences:
        return text[:max_chars]

    def score(sentence: str) -> int:
        low = sentence.lower()
        return sum(len(t) for t in tokens if t in low)

    scored = [(i, score(s), s) for i, s in enumerate(sentences)]
    # Ordenar por puntaje descendente, luego por posición original.
    scored.sort(key=lambda x: (-x[1], x[0]))

    selected: list[tuple[int, str]] = []
    used = 0
    for idx, sc, sentence in scored:
        if sc == 0 and selected:
            break
        if used + len(sentence) + 1 > max_chars:
            continue
        selected.append((idx, sentence))
        used += len(sentence) + 1
        if used >= max_chars:
            break

    if not selected:
        return text[:max_chars]

    selected.sort(key=lambda x: x[0])
    return " ".join(s for _, s in selected)[:max_chars]


def _strip_boilerplate(text: str) -> str:
    """Elimina frases comunes de navegación/cookies/footers del texto."""
    lowered = text.lower()
    # Si el texto es corto, no vale la pena procesarlo.
    if len(text) < 200:
        return text
    # Cortar en oraciones aproximadas y descartar las que son boilerplate.
    parts = re.split(r"(?<=[.!?])\s+", text)
    kept: list[str] = []
    for part in parts:
        low = part.lower().strip()
        if not low:
            continue
        if any(phrase in low for phrase in _BOILERPLATE_PHRASES):
            continue
        # Descartar fragmentos muy cortos que suelen ser menús.
        if len(low) < 25 and not low.endswith((".", "!", "?")):
            continue
        kept.append(part)
    result = " ".join(kept).strip()
    return result if result else text


def _url_specificity(url: str) -> int:
    """Heurística: URLs de artículo (ruta larga) puntúan más que portadas."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return 0
    path = (parsed.path or "").strip("/")
    if not path:
        return 0
    # Más segmentos y más longitud => más probable que sea un artículo.
    return len(path) + path.count("/") * 10


# --- Circuit breaker por host ----------------------------------------------

def _is_host_skipped(host: str) -> bool:
    return time.monotonic() < _host_skip_until.get(host, 0.0)


def _record_host_failure(host: str) -> None:
    count = _host_failures.get(host, 0) + 1
    _host_failures[host] = count
    if count >= _CIRCUIT_FAILURES:
        _host_skip_until[host] = time.monotonic() + _CIRCUIT_SECONDS
        logger.warning(
            "Fetch: host %s en pausa %ss tras %d fallos",
            host,
            _CIRCUIT_SECONDS,
            count,
        )


def _record_host_success(host: str) -> None:
    _host_failures.pop(host, None)
    _host_skip_until.pop(host, None)
