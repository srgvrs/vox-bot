"""Búsqueda directa en Wikipedia en español (sin IA).

Dos pasos:
1. `action=query&list=search` para encontrar títulos candidatos.
2. REST `page/summary/{título}` para obtener el resumen del artículo.

Reglas:
- User-Agent identificable con contacto leído de `.env` (WIKI_CONTACT).
- Timeout explícito (8 s) y un solo intento por petición.
- Nunca registra el contacto ni datos sensibles.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import aiohttp

from config import settings

logger = logging.getLogger(__name__)

_API_URL = "https://es.wikipedia.org/w/api.php"
_SUMMARY_URL = "https://es.wikipedia.org/api/rest_v1/page/summary/{title}"
_ARTICLE_URL = "https://es.wikipedia.org/wiki/{title}"


class WikipediaError(Exception):
    """Error de la API de Wikipedia (red, timeout o respuesta inválida)."""


@dataclass
class WikiSearchHit:
    """Un resultado de `list=search`."""

    title: str
    snippet: str


@dataclass
class WikiSummary:
    """Resumen de un artículo de Wikipedia."""

    title: str
    extract: str
    url: str
    description: str = ""


def _user_agent() -> str:
    """User-Agent identificable con contacto (si está configurado)."""
    contact = settings.wiki_contact
    base = "discord-bot/1.0 (Wikipedia search)"
    if contact:
        return f"{base} (contact: {contact})"
    return base


def _timeout() -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(total=settings.wiki_timeout_s)


async def search_titles(query: str, limit: int = 5) -> list[WikiSearchHit]:
    """Busca títulos en Wikipedia en español.

    Devuelve hasta `limit` resultados. Lanza `WikipediaError` si falla.
    """
    query = (query or "").strip()
    if not query:
        return []
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": str(limit),
        "format": "json",
        "formatversion": "2",
    }
    headers = {"User-Agent": _user_agent()}
    try:
        async with aiohttp.ClientSession(timeout=_timeout()) as session:
            async with session.get(_API_URL, params=params, headers=headers) as resp:
                if resp.status != 200:
                    raise WikipediaError(f"Wikipedia respondió {resp.status}")
                data = await resp.json()
    except WikipediaError:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise WikipediaError(f"Wikipedia falló: {type(exc).__name__}") from exc

    raw = (data.get("query") or {}).get("search") or []
    hits: list[WikiSearchHit] = []
    for item in raw:
        title = (item.get("title") or "").strip()
        if not title:
            continue
        snippet = (item.get("snippet") or "").strip()
        hits.append(WikiSearchHit(title=title, snippet=snippet))
    return hits


async def get_summary(title: str) -> WikiSummary | None:
    """Obtiene el resumen de un artículo. Devuelve None si no existe."""
    title = (title or "").strip()
    if not title:
        return None
    url = _SUMMARY_URL.format(title=quote(title, safe=""))
    headers = {"User-Agent": _user_agent()}
    try:
        async with aiohttp.ClientSession(timeout=_timeout()) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 404:
                    return None
                if resp.status != 200:
                    raise WikipediaError(f"Wikipedia respondió {resp.status}")
                data: dict[str, Any] = await resp.json()
    except WikipediaError:
        raise
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise WikipediaError(f"Wikipedia falló: {type(exc).__name__}") from exc

    extract = (data.get("extract") or "").strip()
    if not extract:
        return None
    resolved_title = (data.get("title") or title).strip()
    article_url = _ARTICLE_URL.format(
        title=quote(resolved_title.replace(" ", "_"), safe="")
    )
    return WikiSummary(
        title=resolved_title,
        extract=extract,
        url=article_url,
        description=(data.get("description") or "").strip(),
    )
