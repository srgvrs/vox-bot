"""Búsqueda web ligera para el chatbot (ddgs, sin clave)."""
import asyncio
import logging

from ddgs import DDGS

logger = logging.getLogger(__name__)

_MAX_RESULTS = 5
_TIMEOUT_S = 15

# Palabras clave que sugieren que la pregunta necesita información fresca.
# Heurística simple: si aparece alguna, se dispara la búsqueda web.
_FRESH_KEYWORDS = (
    "hoy",
    "ahora",
    "actual",
    "actualmente",
    "último",
    "ultimo",
    "última",
    "ultima",
    "reciente",
    "recientes",
    "noticia",
    "noticias",
    "precio",
    "precios",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "temperatura",
    "versión",
    "version",
    "lanzamiento",
    "estreno",
    "2024",
    "2025",
    "2026",
    "quién ganó",
    "quien gano",
    "resultado",
    "resultados",
    "marcador",
    "elecciones",
    "dólar",
    "dolar",
    "euro",
    "bitcoin",
    "bolsa",
    "acción",
    "accion",
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si el texto parece requerir información actual."""
    lowered = text.lower()
    return any(kw in lowered for kw in _FRESH_KEYWORDS)


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    raw = await asyncio.wait_for(
        asyncio.to_thread(_search_sync, query, max_results),
        timeout=_TIMEOUT_S,
    )
    if not raw:
        return ""
    lines: list[str] = []
    for i, item in enumerate(raw, start=1):
        title = (item.get("title") or "").strip()
        body = (item.get("body") or "").strip()
        href = (item.get("href") or "").strip()
        if not title and not body:
            continue
        lines.append(f"[{i}] {title}\n{body}\n{href}".strip())
    return "\n\n".join(lines)


def _search_sync(query: str, max_results: int) -> list[dict]:
    # ddgs es bloqueante: se ejecuta en un hilo aparte.
    return DDGS().text(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )
