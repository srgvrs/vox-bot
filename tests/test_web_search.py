"""Pruebas de la herramienta web_search (function calling)."""
from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from ai import web_search
from ai.web_search import fetch as fetch_mod


def _patch_settings(
    monkeypatch: pytest.MonkeyPatch, module: Any, **overrides: Any
) -> None:
    """Sustituye `module.settings` por una copia con los campos indicados.

    `Settings` es un dataclass congelado, así que no se pueden asignar
    atributos directamente; se reemplaza el objeto completo en el módulo.
    """
    monkeypatch.setattr(
        module, "settings", dataclasses.replace(module.settings, **overrides)
    )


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


_HTML_CON_SCRIPTS = """
<!DOCTYPE html>
<html>
<head>
  <title>Noticia de prueba</title>
  <style>
    body { margin: 0; padding: 0; font-size: 14px; color: #333; }
    .hidden { display: none !important; }
  </style>
  <script>
    var tracking = { id: 123, name: "analytics" };
    function init() { document.addEventListener("load", function() { return 1 < 2; }); }
  </script>
</head>
<body>
  <noscript>Activa JavaScript para ver este contenido.</noscript>
  <template><div>Plantilla oculta</div></template>
  <article>
    <h1>Titular principal de la noticia</h1>
    <p>El gobierno anunció hoy una nueva medida económica que afectará a miles de personas.</p>
    <p>Los expertos señalan que la medida podría tener un impacto significativo en el mercado.</p>
    <script>
      window.__DATA__ = {"foo": "bar", "baz": [1, 2, 3]};
      function render() { return document.querySelector(".x"); }
    </script>
    <style>.inline { color: red; }</style>
  </article>
</body>
</html>
"""


def test_extract_text_descarta_scripts_y_estilos() -> None:
    """El texto extraído no debe contener JS ni CSS."""
    texto = fetch_mod._extract_text(_HTML_CON_SCRIPTS)

    # Contenido real presente.
    assert "Titular principal de la noticia" in texto
    assert "nueva medida económica" in texto

    # Nada de JS/CSS.
    for marcador in (
        "function",
        "document.",
        "addEventListener",
        "querySelector",
        "window.__DATA__",
        "margin:",
        "padding:",
        "font-size:",
        "display:",
        "!important",
        "var tracking",
        "return 1",
    ):
        assert marcador not in texto, f"marcador de código filtrado: {marcador}"


def test_extract_text_descarta_noscript_y_template() -> None:
    """<noscript> y <template> no deben aparecer en el texto."""
    texto = fetch_mod._extract_text(_HTML_CON_SCRIPTS)
    assert "Activa JavaScript" not in texto
    assert "Plantilla oculta" not in texto


def test_extract_text_selecciona_fragmentos_relevantes() -> None:
    """Con query, se priorizan las oraciones relevantes."""
    html = """
    <html><body><article>
      <p>El clima en la ciudad será soleado durante toda la semana.</p>
      <p>El precio del petróleo subió un 3% en los mercados internacionales.</p>
      <p>Los expertos recomiendan invertir en energía renovable.</p>
    </article></body></html>
    """
    texto = fetch_mod._extract_text(html, query="precio petróleo", max_chars=200)
    assert "petróleo" in texto
    assert "precio" in texto.lower()


def test_extract_text_respeta_max_chars() -> None:
    """El texto devuelto no debe exceder max_chars."""
    html = "<html><body><article><p>" + ("palabra " * 500) + "</p></article></body></html>"
    texto = fetch_mod._extract_text(html, max_chars=100)
    assert len(texto) <= 100


_HTML_JSON_AND_CSS_VARS = """
<html><head><title>Polygon</title>
<style>:root { --brand-color: #8247f5; --bg: #fff; }</style>
</head><body><article>
<h1>Polygon anuncia una actualización</h1>
<p>La compañía Polygon presentó hoy una nueva versión de su red.</p>
<script>window.__DATA__ = {"polygon": {"id": 1, "name": "Polygon"}};</script>
<p>Los usuarios podrán migrar sus fondos durante la próxima semana.</p>
</article></body></html>
"""


def test_extract_text_descarta_json_y_css_vars() -> None:
    """El texto extraído no debe contener JSON inline ni CSS custom properties."""
    texto = fetch_mod._extract_text(_HTML_JSON_AND_CSS_VARS)
    assert "Polygon anuncia una actualización" in texto
    for marcador in ("window.__DATA__", '"polygon"', "--brand-color", "--bg"):
        assert marcador not in texto, f"marcador filtrado: {marcador}"


def test_web_search_respaldo_a_serper_si_tavily_falla(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si Tavily falla, se usa Serper como respaldo."""
    from ai.web_search import tool as tool_mod
    from ai.web_search.tavily import TavilyError

    async def fake_tavily(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise TavilyError("cuota agotada")

    async def fake_serper_post(
        url: str, query: str, tbs: str | None, num: int,
        gl: str = "us", hl: str = "en",
    ) -> list[dict[str, Any]]:
        return [
            {
                "title": "Resultado Serper",
                "link": "https://example.com/serper",
                "snippet": "Contenido de respaldo con suficiente texto para "
                "considerarse útil en la prueba.",
            }
        ]

    monkeypatch.setattr(tool_mod, "tavily_search", fake_tavily)
    monkeypatch.setattr(tool_mod, "_serper_post", fake_serper_post)
    _patch_settings(
        monkeypatch,
        tool_mod,
        tavily_api_key="fake-key",
        serper_api_key="fake-key",
    )

    items, aviso = asyncio.run(
        tool_mod._web_search_tool_results("consulta", None)
    )
    assert items
    assert items[0]["href"] == "https://example.com/serper"
    assert aviso is False


def test_web_search_respaldo_a_serper_si_tavily_vacio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si Tavily no devuelve contenido útil, se usa Serper."""
    from ai.web_search import tool as tool_mod

    async def fake_tavily(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def fake_serper_post(
        url: str, query: str, tbs: str | None, num: int,
        gl: str = "us", hl: str = "en",
    ) -> list[dict[str, Any]]:
        return [
            {
                "title": "Resultado Serper",
                "link": "https://example.com/serper",
                "snippet": "Contenido de respaldo con suficiente texto para "
                "considerarse útil en la prueba.",
            }
        ]

    monkeypatch.setattr(tool_mod, "tavily_search", fake_tavily)
    monkeypatch.setattr(tool_mod, "_serper_post", fake_serper_post)
    _patch_settings(
        monkeypatch,
        tool_mod,
        tavily_api_key="fake-key",
        serper_api_key="fake-key",
    )

    items, _ = asyncio.run(
        tool_mod._web_search_tool_results("consulta", None)
    )
    assert items
    assert items[0]["href"] == "https://example.com/serper"
