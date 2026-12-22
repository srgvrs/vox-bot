"""Endpoints de Serper y normalización/combinación de resultados."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from config import settings

logger = logging.getLogger(__name__)

# Máximo de resultados combinados (Serper /search + /news).
_COMBINED_MAX_RESULTS = 6

# Endpoints de Serper.
_SERPER_SEARCH_URL = "https://google.serper.dev/search"
_SERPER_NEWS_URL = "https://google.serper.dev/news"
_SERPER_TIMEOUT_S = 8


async def _serper_post(
    url: str,
    query: str,
    tbs: str | None,
    num: int,
    gl: str = "us",
    hl: str = "en",
) -> list[dict[str, Any]]:
    """POST a un endpoint de Serper y devuelve la lista cruda de resultados.

    Lanza excepción si la petición falla o si no hay API key.
    `gl` y `hl` controlan país e idioma de los resultados.
    """
    api_key = settings.serper_api_key
    if not api_key:
        raise RuntimeError("SERPER_API_KEY no configurada")
    payload: dict[str, Any] = {"q": query, "num": num, "gl": gl, "hl": hl}
    if tbs:
        payload["tbs"] = tbs
    headers = {
        "X-API-KEY": api_key,
        "Content-Type": "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=_SERPER_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Serper {url} respondió {resp.status}")
            data = await resp.json()
    if url == _SERPER_NEWS_URL:
        return list(data.get("news") or [])
    return list(data.get("organic") or [])


def _clean_title(title: str) -> str:
    """Se queda con la primera línea no vacía del título.

    Algunos resultados traen varios títulos pegados separados por saltos de
    línea; solo el primero corresponde al enlace.
    """
    if not title:
        return ""
    for line in title.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _normalize_serper_news(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza resultados de Serper /news al formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        link = (r.get("link") or r.get("url") or "").strip()
        if not link:
            continue
        items.append(
            {
                "title": _clean_title(r.get("title") or ""),
                "body": (r.get("snippet") or "").strip(),
                "href": link,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


def _normalize_serper_search(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normaliza resultados de Serper /search al formato común."""
    items: list[dict[str, Any]] = []
    for r in raw or []:
        link = (r.get("link") or r.get("url") or "").strip()
        if not link:
            continue
        items.append(
            {
                "title": _clean_title(r.get("title") or ""),
                "body": (r.get("snippet") or "").strip(),
                "href": link,
                "source": (r.get("source") or "").strip(),
                "date": (r.get("date") or "").strip(),
            }
        )
    return items


def _parse_date_loose(value: str) -> datetime | None:
    """Intenta parsear fechas tipo '2 days ago', 'Dec 20, 2026', ISO, etc."""
    if not value:
        return None
    v = value.strip()
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in (
        "%b %d, %Y",
        "%B %d, %Y",
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(v, fmt)
        except ValueError:
            continue
    low = v.lower()
    m = re.match(r"(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago", low)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        now = datetime.now()
        if unit == "minute":
            return now - timedelta(minutes=n)
        if unit == "hour":
            return now - timedelta(hours=n)
        if unit == "day":
            return now - timedelta(days=n)
        if unit == "week":
            return now - timedelta(weeks=n)
        if unit == "month":
            return now - timedelta(days=30 * n)
        if unit == "year":
            return now - timedelta(days=365 * n)
    return None


def _combine_serper_results(
    search_items: list[dict[str, Any]],
    news_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Combina /search y /news: deduplica por URL, conserva fecha y fuente,
    ordena de más nuevo a más viejo y limita a `_COMBINED_MAX_RESULTS`."""
    by_url: dict[str, dict[str, Any]] = {}
    for it in news_items + search_items:
        href = it.get("href") or ""
        if not href:
            continue
        existing = by_url.get(href)
        if existing is None:
            by_url[href] = it
            continue
        if not existing.get("date") and it.get("date"):
            existing["date"] = it["date"]
        if not existing.get("source") and it.get("source"):
            existing["source"] = it["source"]
        if not existing.get("body") and it.get("body"):
            existing["body"] = it["body"]

    combined = list(by_url.values())

    def _sort_key(it: dict[str, Any]) -> tuple[int, float]:
        dt = _parse_date_loose(it.get("date") or "")
        if dt is None:
            return (1, 0.0)
        return (0, -dt.timestamp())

    combined.sort(key=_sort_key)
    return combined[:_COMBINED_MAX_RESULTS]
