"""Tests de los endpoints nuevos de Tavily y del executor de tools."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from aioresponses import aioresponses

from ai.tools.tavily_tools import execute_tavily_tool
from ai.web_search.tavily import (
    TavilyAuthError,
    TavilyRateLimitError,
    tavily_crawl,
    tavily_extract,
    tavily_research,
)


@pytest.mark.asyncio
async def test_tavily_extract_ok():
    with aioresponses() as m:
        m.post(
            "https://api.tavily.com/extract",
            payload={"results": [{"url": "https://x.com", "raw_content": "hola"}]},
        )
        data = await tavily_extract(["https://x.com"])
    assert data["results"][0]["url"] == "https://x.com"


@pytest.mark.asyncio
async def test_tavily_extract_429():
    with aioresponses() as m:
        m.post("https://api.tavily.com/extract", status=429)
        with pytest.raises(TavilyRateLimitError):
            await tavily_extract(["https://x.com"])


@pytest.mark.asyncio
async def test_tavily_extract_401():
    with aioresponses() as m:
        m.post("https://api.tavily.com/extract", status=401)
        with pytest.raises(TavilyAuthError):
            await tavily_extract(["https://x.com"])


@pytest.mark.asyncio
async def test_tavily_crawl_ok():
    with aioresponses() as m:
        m.post(
            "https://api.tavily.com/crawl",
            payload={"results": [{"url": "https://x.com/a"}]},
        )
        data = await tavily_crawl("https://x.com", limit=5, max_depth=1)
    assert data["results"][0]["url"] == "https://x.com/a"


@pytest.mark.asyncio
async def test_tavily_research_non_stream():
    with aioresponses() as m:
        m.post(
            "https://api.tavily.com/research",
            payload={"report": "informe", "sources": []},
        )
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
