"""Detección de peticiones de fuentes, extracción y formateo de fuentes."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

# Últimas URLs de búsqueda por (channel_id, user_id).
_last_search_urls: dict[tuple[int, int], list[tuple[str, str]]] = {}

# Tope de entradas en `_last_search_urls` para acotar la memoria.
_MAX_STORED_SEARCHES = 500

# Palabras que indican que el usuario pide fuentes/links.
_FUENTES_KEYWORDS = (
    "fuentes",
    "links",
    "enlaces",
    "de dónde sacaste",
    "de donde sacaste",
    "de dónde lo sacaste",
    "de donde lo sacaste",
    "de dónde salió",
    "de donde salio",
    "de dónde viene",
    "de donde viene",
    "de dónde sacaste eso",
    "de donde sacaste eso",
    "de dónde sacaste esto",
    "de donde sacaste esto",
    "de dónde viene eso",
    "de donde viene eso",
    "de dónde viene esto",
    "de donde viene esto",
    "cita las fuentes",
    "muestra las fuentes",
    "muestrame las fuentes",
    "muéstrame las fuentes",
    "pásame las fuentes",
    "pasame las fuentes",
    "dame las fuentes",
    "dame los links",
    "pásame los links",
    "pasame los links",
    "muestra los links",
    "muestrame los links",
    "muéstrame los links",
    "dame los enlaces",
    "pásame los enlaces",
    "pasame los enlaces",
    "muestra los enlaces",
    "muestrame los enlaces",
    "muéstrame los enlaces",
)

# Palabras que indican intención de búsqueda (no solo pedir fuentes).
_SEARCH_INTENT_KEYWORDS = (
    "busca",
    "buscar",
    "búscame",
    "buscame",
    "investiga",
    "investigar",
    "noticias",
    "noticia",
    "qué pasó",
    "que paso",
    "qué pasa",
    "que pasa",
    "cuéntame",
    "cuentame",
    "dime",
    "información",
    "informacion",
    "actualidad",
    "reciente",
    "última",
    "ultima",
    "hoy",
    "ayer",
    "precio",
    "clima",
    "resultado",
    "quién",
    "quien",
    "cuándo",
    "cuando",
    "dónde",
    "donde",
    "cómo",
    "como",
    "por qué",
    "porque",
    "cuál",
    "cual",
)

_URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
_SOCIAL_LINE_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}\]\s+\([^)]+\)\s+(.*?)\s+-\s+(https?://\S+)$"
)

# Tope de fuentes que se muestran en la sección "**Fuentes**".
_MAX_FUENTES_MOSTRADAS = 8


def guardar_fuentes(
    channel_id: int, user_id: int, fuentes: list[tuple[str, str]]
) -> None:
    """Guarda las fuentes de la última búsqueda, acotando el tamaño del dict."""
    key = (channel_id, user_id)
    if key in _last_search_urls:
        _last_search_urls.pop(key, None)
    _last_search_urls[key] = list(fuentes)
    while len(_last_search_urls) > _MAX_STORED_SEARCHES:
        oldest = next(iter(_last_search_urls))
        _last_search_urls.pop(oldest, None)


def obtener_fuentes(channel_id: int, user_id: int) -> list[tuple[str, str]]:
    """Devuelve las fuentes guardadas para ese canal/usuario (o lista vacía)."""
    return list(_last_search_urls.get((channel_id, user_id)) or [])


def _pide_fuentes(text: str) -> bool:
    """True si el usuario pide explícitamente fuentes/links."""
    low = text.lower().strip()
    if not low:
        return False
    return any(k in low for k in _FUENTES_KEYWORDS)


def _es_peticion_fuentes_pura(text: str) -> bool:
    """True si el texto es solo una petición de fuentes (sin otra intención)."""
    low = text.lower().strip()
    if not low or not _pide_fuentes(low):
        return False
    if any(k in low for k in _SEARCH_INTENT_KEYWORDS):
        return False
    if len(low.split()) > 6:
        return False
    return True


def _clean_url(url: str) -> str:
    return (url or "").strip().rstrip(".,;:)]}'\"")


def _extract_url(text: str) -> str:
    match = _URL_RE.search(text or "")
    return _clean_url(match.group(0)) if match else ""


def _collect_fuentes(
    tool_output: str, fuentes: list[tuple[str, str]]
) -> None:
    """Extrae (título, url) de resultados de búsqueda, feeds y extractos.

    Formatos soportados:
    - web_search / tavily / parallel / wikipedia / read_url: bloques
      separados por línea en blanco, con cabecera `[n] Título` y URL al final.
    - fuentes_sociales: una línea por publicación
      `[fecha] (fuente) título - url`.
    Se ignoran bloques sin URL http(s).
    """
    if not tool_output or tool_output.startswith("ERROR:"):
        return

    # 1) Feeds sociales: una línea por publicación.
    for raw_line in tool_output.splitlines():
        match = _SOCIAL_LINE_RE.match(raw_line.strip())
        if match:
            title = match.group(1).strip() or match.group(2)
            fuentes.append((title, _clean_url(match.group(2))))

    # 2) Bloques tipo web_search.
    for block in tool_output.split("\n\n"):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        header = lines[0]
        if not header.startswith("["):
            continue
        if _SOCIAL_LINE_RE.match(header):
            continue
        # Título: quitar el prefijo "[n] " y el sufijo " (fecha)" si existe.
        title = header.split("]", 1)[-1].strip()
        if title.endswith(")") and " (" in title:
            title = title.rsplit(" (", 1)[0].strip()
        url = ""
        for ln in reversed(lines[1:]):
            if ln.startswith(("http://", "https://")):
                url = ln
                break
        if not url:
            url = _extract_url(header)
        if not url:
            url = _extract_url(lines[-1])
        if url:
            fuentes.append((title or url, _clean_url(url)))


def _format_fragment_ids(ids: list[str]) -> str:
    """Construye la línea 'Fuentes: Título #n, #m, ...' (máx. 3 ids).

    `ids` ya viene ordenado de mayor a menor score y con el título real del
    libro. Se agrupan por libro conservando el orden de aparición.
    """
    if not ids:
        return ""
    por_libro: dict[str, list[str]] = {}
    for fid in ids:
        libro, _, n = fid.rpartition(" #")
        por_libro.setdefault(libro, []).append(n)
    partes: list[str] = []
    total = 0
    for libro, nums in por_libro.items():
        if total >= 3:
            break
        nums_mostrados = nums[: 3 - total]
        total += len(nums_mostrados)
        partes.append(f"{libro} " + ", ".join(f"#{n}" for n in nums_mostrados))
    return "Fuentes: " + ", ".join(partes)


def _format_fuentes(fuentes: list[tuple[str, str]]) -> str:
    """Construye la sección "**Fuentes**" sin duplicados.

    - Deduplica por URL normalizada (sin barra final).
    - Limpia y acorta títulos; si el título es la propia URL, usa el dominio.
    - Muestra como máximo `_MAX_FUENTES_MOSTRADAS` y avisa si hay más.
    Devuelve "" si no hay fuentes válidas.
    """
    if not fuentes:
        return ""
    seen: set[str] = set()
    lines: list[str] = []
    total = len(fuentes)
    for title, url in fuentes:
        url = _clean_url(url)
        if not url:
            continue
        key = url.rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        if len(lines) >= _MAX_FUENTES_MOSTRADAS:
            break
        safe_title = " ".join((title or "").split())
        if not safe_title or safe_title.startswith(("http://", "https://")):
            safe_title = urlparse(url).netloc or url
        safe_title = (
            safe_title.replace("[", "(").replace("]", ")")
        )
        if len(safe_title) > 120:
            safe_title = safe_title[:117].rstrip() + "..."
        lines.append(f"- [{safe_title}](<{url}>)")
    if not lines:
        return ""
    restantes = total - len(lines)
    if restantes > 0:
        lines.append(f"- ... y {restantes} fuente(s) más")
    return "**Fuentes**\n" + "\n".join(lines)


def _format_search_fallback(items: list[dict[str, Any]]) -> str:
    lines = ["No pude responder directamente, pero encontré esto:"]
    for i, it in enumerate(items[:5], start=1):
        title = it.get("title") or "(sin título)"
        href = it.get("href") or ""
        lines.append(f"{i}. [{title}]({href})")
    return "\n".join(lines)
