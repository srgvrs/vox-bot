"""Feeds sociales públicos (Reddit, YouTube RSS) para el chatbot.

Expone `fuentes_sociales(tema)` que devuelve texto compacto con las
publicaciones más recientes de las fuentes configuradas para ese tema.
Nunca lanza excepciones: en caso de fallo devuelve "ERROR: <motivo>".
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from xml.etree import ElementTree as ET

import aiohttp

from config import settings

logger = logging.getLogger(__name__)

_MAX_ITEMS = 10
_CACHE_TTL_S = settings.social_feeds_cache_minutes * 60
_TIMEOUT_S = settings.social_feeds_timeout_s

# Caché en memoria: tema -> (timestamp, texto)
_cache: dict[str, tuple[float, str]] = {}


@dataclass
class _Item:
    """Publicación normalizada de cualquier fuente."""

    published: datetime
    title: str
    url: str
    source: str


def _parse_iso(value: str) -> datetime | None:
    """Parsea fechas ISO 8601 (Reddit) o RFC 822 (RSS)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (TypeError, ValueError):
        return None


async def _fetch_reddit(
    session: aiohttp.ClientSession, sub: str
) -> list[_Item]:
    """Consulta /r/<sub>/new.json y devuelve items normalizados."""
    url = f"https://www.reddit.com/r/{sub}/new.json?limit={_MAX_ITEMS}"
    headers = {"User-Agent": settings.reddit_user_agent}
    async with session.get(
        url, headers=headers, timeout=aiohttp.ClientTimeout(total=_TIMEOUT_S)
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Reddit r/{sub} respondió {resp.status}")
        data: dict[str, Any] = await resp.json()
    items: list[_Item] = []
    for child in data.get("data", {}).get("children", []):
        post = child.get("data", {})
        published = _parse_iso(str(post.get("created_utc", "")))
        if published is None:
            try:
                published = datetime.fromtimestamp(
                    float(post.get("created_utc", 0)), tz=timezone.utc
                )
            except (TypeError, ValueError):
                continue
        title = str(post.get("title", "")).strip()
        permalink = str(post.get("permalink", ""))
        if not title or not permalink:
            continue
        items.append(
            _Item(
                published=published,
                title=title,
                url=f"https://www.reddit.com{permalink}",
                source=f"r/{sub}",
            )
        )
    return items


async def _fetch_youtube_rss(
    session: aiohttp.ClientSession, channel_id: str
) -> list[_Item]:
    """Consulta el feed RSS de un canal de YouTube."""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    async with session.get(
        url, timeout=aiohttp.ClientTimeout(total=_TIMEOUT_S)
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"YouTube {channel_id} respondió {resp.status}")
        raw = await resp.text()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise RuntimeError(
            f"RSS inválido de YouTube {channel_id}: {exc}"
        ) from exc
    ns = {
        "atom": "http://www.w3.org/2005/Atom",
        "yt": "http://www.youtube.com/xml/schemas/2015",
    }
    items: list[_Item] = []
    for entry in root.findall("atom:entry", ns):
        title_el = entry.find("atom:title", ns)
        link_el = entry.find("atom:link", ns)
        pub_el = entry.find("atom:published", ns)
        if title_el is None or link_el is None or pub_el is None:
            continue
        published = _parse_iso(pub_el.text or "")
        if published is None:
            continue
        items.append(
            _Item(
                published=published,
                title=(title_el.text or "").strip(),
                url=link_el.attrib.get("href", ""),
                source="YouTube",
            )
        )
    return items


async def _fetch_x(
    session: aiohttp.ClientSession, query: str
) -> list[_Item]:
    """TODO: implementar X (Twitter) API v2 como fuente opcional.

    Solo se activa si `settings.x_bearer_token` está definido. Endpoint
    sugerido: GET https://api.twitter.com/2/tweets/search/recent con
    Authorization: Bearer <token> y query=<tema>.
    """
    if not settings.x_bearer_token:
        return []
    # TODO: implementar cuando se decida activar X.
    return []


async def _gather_topic(tema: str) -> str:
    """Consulta todas las fuentes del tema y devuelve texto compacto."""
    key = tema.strip().lower()
    sources = settings.social_feeds.get(key)
    if not sources:
        return f"ERROR: tema '{tema}' no tiene fuentes configuradas."

    subreddits = sources.get("subreddits", ())
    channels = sources.get("youtube_channels", ())

    items: list[_Item] = []
    errors: list[str] = []

    async with aiohttp.ClientSession() as session:
        tasks: list[asyncio.Future[list[_Item]]] = []
        for sub in subreddits:
            tasks.append(asyncio.ensure_future(_fetch_reddit(session, sub)))
        for ch in channels:
            tasks.append(
                asyncio.ensure_future(_fetch_youtube_rss(session, ch))
            )
        # TODO: añadir _fetch_x(session, key) cuando X esté activo.
        results = await asyncio.gather(*tasks, return_exceptions=True)

    for res in results:
        if isinstance(res, Exception):
            errors.append(str(res))
        else:
            items.extend(res)

    if not items:
        motivo = "; ".join(errors) if errors else "sin resultados"
        return f"ERROR: no se obtuvieron publicaciones ({motivo})."

    items.sort(key=lambda it: it.published, reverse=True)
    items = items[:_MAX_ITEMS]

    lines: list[str] = []
    for it in items:
        fecha = it.published.astimezone(timezone.utc).strftime("%Y-%m-%d")
        titulo = it.title.replace("\n", " ").strip()
        if len(titulo) > 140:
            titulo = titulo[:137] + "..."
        lines.append(f"[{fecha}] ({it.source}) {titulo} — {it.url}")
    return "\n".join(lines)


async def fuentes_sociales(tema: str) -> str:
    """Devuelve publicaciones recientes de un tema (Reddit + YouTube RSS).

    - Caché en memoria de 30 minutos por tema.
    - Nunca lanza excepciones: devuelve "ERROR: <motivo>" si algo falla.
    """
    key = tema.strip().lower()
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < _CACHE_TTL_S:
        return cached[1]
    try:
        texto = await _gather_topic(tema)
    except Exception as exc:  # noqa: BLE001 - contrato: nunca lanzar
        logger.exception("Error en fuentes_sociales(%r)", tema)
        texto = f"ERROR: {exc}"
    _cache[key] = (now, texto)
    return texto
