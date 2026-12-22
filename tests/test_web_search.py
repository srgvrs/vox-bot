"""Pruebas de la herramienta web_search (function calling)."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ai import web_search


def test_web_search_tool_acepta_periodo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """web_search_tool debe aceptar el argumento `periodo` del schema."""

    async def fake_results(
        query: str, periodo: str
    ) -> tuple[list[dict[str, Any]], bool]:
        return (
            [
                {
                    "title": "Título de prueba",
                    "body": "Resumen de prueba",
                    "href": "https://example.com/a",
                    "source": "example",
                    "date": "2026-12-20",
                }
            ],
            False,
        )

    monkeypatch.setattr(
        web_search, "_web_search_tool_results", fake_results
    )

    texto = asyncio.run(
        web_search.web_search_tool(query="arknights", periodo="w")
    )

    assert isinstance(texto, str)
    assert "Título de prueba" in texto
    assert "https://example.com/a" in texto
