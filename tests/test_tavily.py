"""Tests de los endpoints nuevos de Tavily y del executor de tools.

Se usa un mock mínimo de `aiohttp.ClientSession` en lugar de `aioresponses`
porque `aioresponses 0.7.9` es incompatible con `aiohttp >= 3.12`
(`ClientResponse.__init__` exige `stream_writer`).
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from ai.tools.tavily_tools import execute_tavily_tool
from ai.web_search.tavily import (
    TavilyAuthError,
    TavilyRateLimitError,
    tavily_crawl,
    tavily_extract,
    tavily_research,
)


class _FakeResponse:
    """Respuesta mínima compatible con lo que usa `_post_tavily`."""

    def __init__(self, status: int, payload: dict[str, Any] | None = None) -> None:
        self.status = status
        self._payload = payload or {}

    async def json(self) -> dict[str, Any]:
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)

    def release(self) -> None:
        pass


class _FakeSession:
    """Sesión falsa que devuelve una respuesta predefinida."""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def post(self, url: str, **kwargs: Any) -> "_FakePost":
        return _FakePost(self._response)


class _FakePost:
    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeResponse:
        return self._response

    async def __aexit__(self, *exc: Any) -> None:
        return None


def _patch_session(response: _FakeResponse):
    """Parchea `aiohttp.ClientSession` en `ai.web_search.tavily`."""
    return patch(
        "ai.web_search.tavily.aiohttp.ClientSession",
        side_effect=lambda *a, **kw: _FakeSession(response),
    )


@pytest.mark.asyncio
async def test_tavily_extract_ok():
    resp = _FakeResponse(
        200, {"results": [{"url": "https://x.com", "raw_content": "hola"}]}
    )
    with _patch_session(resp):
        data = await tavily_extract(["https://x.com"])
    assert data["results"][0]["url"] == "https://x.com"


@pytest.mark.asyncio
async def test_tavily_extract_429():
    with _patch_session(_FakeResponse(429)):
        with pytest.raises(TavilyRateLimitError):
            await tavily_extract(["https://x.com"])


@pytest.mark.asyncio
async def test_tavily_extract_401():
    with _patch_session(_FakeResponse(401)):
        with pytest.raises(TavilyAuthError):
            await tavily_extract(["https://x.com"])


@pytest.mark.asyncio
async def test_tavily_crawl_ok():
    resp = _FakeResponse(200, {"results": [{"url": "https://x.com/a"}]})
    with _patch_session(resp):
        data = await tavily_crawl("https://x.com", limit=5, max_depth=1)
    assert data["results"][0]["url"] == "https://x.com/a"


@pytest.mark.asyncio
async def test_tavily_research_non_stream():
    resp = _FakeResponse(200, {"report": "informe", "sources": []})
    with _patch_session(resp):
        data = await tavily_research("tema", stream=False)
    assert data["report"] == "informe"


@pytest.mark.asyncio
async def test_execute_tavily_tool_search_ok():
    with patch(
        "ai.tools.tavily_tools.tavily_search",
        new=AsyncMock(return_value=[{"title": "t", "href": "u", "body": "b"}]),
    ):
        out = await execute_tavily_tool(
            "tavily_search", {"query": "hola"}, user_id=1
        )
    data = json.loads(out)
    assert data["results"][0]["title"] == "t"


@pytest.mark.asyncio
async def test_execute_tavily_tool_unknown():
    out = await execute_tavily_tool("nope", {}, user_id=1)
    assert "error" in json.loads(out)


@pytest.mark.asyncio
async def test_execute_tavily_tool_research_non_admin():
    out = await execute_tavily_tool(
        "tavily_research", {"query": "x"}, user_id=999999
    )
    assert "admins" in json.loads(out)["error"]
