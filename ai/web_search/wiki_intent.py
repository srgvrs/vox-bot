"""Detección de intención "busca en wikipedia <tema>" y formateo de respuesta.

- `detect_wiki_intent(texto)` devuelve el tema si el mensaje pide buscar en
  Wikipedia (sin distinguir mayúsculas), o None.
- `format_wiki_response(tema)` consulta Wikipedia y devuelve el texto final
  para enviar al usuario (resumen + enlace, opciones si es ambiguo, o aviso
  si no existe).
"""
from __future__ import annotations

import logging
import re

from ai.web_search.wikipedia import (
    WikipediaError,
    get_summary,
    search_titles,
)

logger = logging.getLogger(__name__)

# "busca en wikipedia <tema>" (sin distinguir mayúsculas). Acepta variantes
# con o sin "en", y espacios múltiples.
_WIKI_PATTERN = re.compile(
    r"^\s*busca(?:r)?\s+(?:en\s+)?wikipedia\s+(.+?)\s*$",
    re.IGNORECASE,
)

_MAX_OPTIONS = 3


def detect_wiki_intent(texto: str) -> str | None:
    """Devuelve el tema si el texto pide buscar en Wikipedia, si no None."""
    if not texto:
        return None
    match = _WIKI_PATTERN.match(texto)
    if not match:
        return None
    tema = match.group(1).strip()
    return tema or None


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _looks_ambiguous(query: str, hits: list) -> bool:
    """Heurística: ambiguo si el top no coincide con la consulta o hay varios."""
    if len(hits) <= 1:
        return False
    top = _normalize(hits[0].title)
    q = _normalize(query)
    # Si el título del top contiene la consulta (o viceversa), es directo.
    if q and (q in top or top in q):
        return False
    return True


async def fetch_wiki_article(tema: str) -> tuple[bool, str]:
    """Consulta Wikipedia y devuelve `(encontrado, texto)`.

    - `encontrado=True` si se obtuvo un artículo (resumen + enlace) o una
      lista de opciones para un término ambiguo.
    - `encontrado=False` si no hay artículo, si la búsqueda falló o si el
      tema está vacío. En ese caso `texto` es un mensaje explicativo.
    """
    tema = (tema or "").strip()
    if not tema:
        return False, "Dime qué tema quieres buscar en Wikipedia."
    try:
        hits = await search_titles(tema, limit=_MAX_OPTIONS + 2)
    except WikipediaError as exc:
        logger.warning("Wikipedia search falló para %r: %s", tema, exc)
        return False, "No pude buscar en Wikipedia en este momento. Intenta más tarde."

    if not hits:
        return False, (
            f"No encontré un artículo en Wikipedia para **{tema}**. "
            "Prueba con otra palabra o usa `investiga` para una búsqueda más amplia."
        )

    if _looks_ambiguous(tema, hits):
        lines = [f"**{tema}** es ambiguo. Elige una opción:"]
        for hit in hits[:_MAX_OPTIONS]:
            url = f"https://es.wikipedia.org/wiki/{hit.title.replace(' ', '_')}"
            lines.append(f"• [{hit.title}]({url})")
        return True, "\n".join(lines)

    top = hits[0]
    try:
        summary = await get_summary(top.title)
    except WikipediaError as exc:
        logger.warning("Wikipedia summary falló para %r: %s", top.title, exc)
        return False, "No pude obtener el resumen de Wikipedia en este momento."

    if summary is None:
        return False, (
            f"No encontré un artículo en Wikipedia para **{tema}**. "
            "Prueba con otra palabra o usa `investiga` para una búsqueda más amplia."
        )

    extract = summary.extract.strip()
    if len(extract) > 1500:
        extract = extract[:1500].rstrip() + "…"
    return True, f"{extract}\n\n🔗 {summary.url}"


async def format_wiki_response(tema: str) -> str:
    """Consulta Wikipedia y devuelve el texto final para el usuario."""
    _, texto = await fetch_wiki_article(tema)
    return texto
