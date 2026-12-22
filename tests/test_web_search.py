"""Pruebas de la herramienta web_search (function calling)."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ai import web_search
from ai.web_search import fetch as fetch_mod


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
