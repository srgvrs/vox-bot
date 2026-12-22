"""Tests de la Search API de Parallel con el SDK simulado."""
from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from ai.tools.parallel_tools import execute_parallel_tool
from ai.web_search.parallel import ParallelError, search_web
from config import settings as _settings


def _fake_search_response():
    return SimpleNamespace(
        results=[
            SimpleNamespace(
                url="https://example.com/a",
                title="Ejemplo A",
                excerpts=["Extracto uno", "Extracto dos"],
            ),
            SimpleNamespace(
                url="https://example.com/b",
                title="Ejemplo B",
                excerpts=["Otro extracto"],
            ),
        ]
    )


@pytest.mark.asyncio
async def test_search_web_ok():
    fake_client = AsyncMock()
    fake_client.search = AsyncMock(return_value=_fake_search_response())
    with patch(
        "ai.web_search.parallel.AsyncParallel",
        return_value=fake_client,
    ), patch(
        "ai.web_search.parallel.settings",
        dataclasses.replace(_settings, parallel_api_key="test-key"),
    ):
        results = await search_web(
            "Buscar ejemplos", ["ejemplo a", "ejemplo b"]
        )
    assert len(results) == 2
    assert results[0].url == "https://example.com/a"
    assert results[0].excerpts[0] == "Extracto uno"


@pytest.mark.asyncio
async def test_search_web_sin_api_key():
    with patch(
        "ai.web_search.parallel.settings",
        dataclasses.replace(_settings, parallel_api_key=""),
    ):
        with pytest.raises(ParallelError):
            await search_web("obj", ["q"])


@pytest.mark.asyncio
async def test_search_web_sin_queries():
    with patch(
        "ai.web_search.parallel.settings",
        dataclasses.replace(_settings, parallel_api_key="k"),
    ):
        with pytest.raises(ParallelError):
            await search_web("obj", [])


@pytest.mark.asyncio
async def test_execute_parallel_tool_ok():
    fake_client = AsyncMock()
    fake_client.search = AsyncMock(return_value=_fake_search_response())
    with patch(
        "ai.web_search.parallel.AsyncParallel",
        return_value=fake_client,
    ), patch(
        "ai.web_search.parallel.settings",
        dataclasses.replace(_settings, parallel_api_key="test-key"),
    ):
        out = await execute_parallel_tool(
            "parallel_search",
            {"objective": "obj", "search_queries": ["q1"]},
            user_id=1,
        )
    data = json.loads(out)
    assert data["results"][0]["url"] == "https://example.com/a"


@pytest.mark.asyncio
async def test_execute_parallel_tool_unknown():
    out = await execute_parallel_tool("nope", {}, user_id=1)
    assert "error" in json.loads(out)


@pytest.mark.asyncio
async def test_execute_parallel_tool_missing_args():
    out = await execute_parallel_tool(
        "parallel_search", {"objective": "obj"}, user_id=1
    )
    assert "error" in json.loads(out)
