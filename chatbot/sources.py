"""Detección de peticiones de fuentes, extracción y formateo de fuentes."""
from __future__ import annotations

from typing import Any

# Últimas URLs de búsqueda por (channel_id, user_id).
_last_search_urls: dict[tuple[int, int], list[tuple[str, str]]] = {}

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


def _collect_fuentes(
    tool_output: str, fuentes: list[tuple[str, str]]
) -> None:
    """Extrae (título, url) de los resultados devueltos por web_search_tool.

    El formato de la herramienta es:
        [1] Título (fecha)
        snippet
        https://...
    Se ignoran los bloques que no tengan URL http(s).
    """
    if not tool_output or tool_output.startswith("ERROR:"):
        return
    blocks = tool_output.split("\n\n")
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        header = lines[0]
        if not header.startswith("["):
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
        if url:
            fuentes.append((title or url, url))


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
    """Construye la sección "**Fuentes**" sin duplicados. Devuelve "" si vacía."""
    if not fuentes:
        return ""
    seen: set[str] = set()
    lines: list[str] = []
    for title, url in fuentes:
        if url in seen:
            continue
        seen.add(url)
        safe_title = title.replace("[", "(").replace("]", ")")
        lines.append(f"- [{safe_title}](<{url}>)")
    if not lines:
        return ""
    return "**Fuentes**\n" + "\n".join(lines)


def _format_search_fallback(items: list[dict[str, Any]]) -> str:
    lines = ["No pude responder directamente, pero encontré esto:"]
    for i, it in enumerate(items[:5], start=1):
        title = it.get("title") or "(sin título)"
        href = it.get("href") or ""
        lines.append(f"{i}. [{title}]({href})")
    return "\n".join(lines)
