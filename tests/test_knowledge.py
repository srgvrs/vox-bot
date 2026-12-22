"""Pruebas de ai.knowledge.buscar_libros y del bucle de herramientas."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from ai import knowledge as K
from ai.client import AIError, AIResult
from chatbot import tool_loop


# --- Fixture: índice BM25 con dos "libros" sintéticos ----------------------

def _construir_indice_falso(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sustituye el índice global por uno con chunks controlados."""
    chunks = [
        ("paraiso", 1, "Satan and Beelzebub discuss the war in Heaven."),
        ("paraiso", 2, "Satan addresses his legions after the fall."),
        ("paraiso", 3, "Beelzebub answers Satan with a long speech."),
        ("paraiso", 4, "The council in Pandemonium debates the future."),
        ("paraiso", 5, "Sin and Death guard the gates of Hell."),
        ("paraiso", 6, "Adam and Eve live in the Garden of Eden."),
        ("otro", 1, "Un libro sobre jardinería y plantas de interior."),
        ("otro", 2, "Consejos para regar cactus y suculentas."),
    ]
    corpus = [K._tokenizar(texto) for _, _, texto in chunks]
    from rank_bm25 import BM25Okapi

    monkeypatch.setattr(K, "_chunks", chunks)
    monkeypatch.setattr(K, "_chunks_norm", [K.norm(t) for _, _, t in chunks])
    monkeypatch.setattr(K, "_bm25", BM25Okapi(corpus))


def test_buscar_libros_sin_coincidencias_devuelve_vacio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Una consulta sin tokens en ningún chunk devuelve ('', [])."""
    _construir_indice_falso(monkeypatch)
    texto, ids = K.buscar_libros("Eevee evolutions", k=6)
    assert texto == ""
    assert ids == []


def test_buscar_libros_maximo_fragmentos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """k=2 devuelve como máximo 2 hits + sus vecinos, con tope global."""
    _construir_indice_falso(monkeypatch)
    texto, ids = K.buscar_libros("Satan Beelzebub", k=2)
    assert texto != ""
    # Cada hit arrastra hasta 2 vecinos; con k=2 => hasta 6 fragmentos.
    # El tope global _MAX_FRAGMENTOS_DEVUELTOS también aplica.
    fragmentos = [p for p in texto.split("\n\n") if p.strip()]
    assert len(fragmentos) <= K._MAX_FRAGMENTOS_DEVUELTOS
    assert len(fragmentos) <= 2 * 3
    # Los ids principales son como máximo 3.
    assert len(ids) <= 3


def test_buscar_libros_umbral_rechaza_score_cero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un token que no aparece en ningún chunk no debe devolver nada."""
    _construir_indice_falso(monkeypatch)
    texto, ids = K.buscar_libros("videojuego pokemon", k=6)
    assert texto == ""
    assert ids == []


# --- Bucle de herramientas: dedup y 429 ------------------------------------

class _FakeChain:
    """Cadena falsa que devuelve respuestas predefinidas en orden."""

    def __init__(self, respuestas: list[Any]) -> None:
        self._respuestas = list(respuestas)
        self.llamadas = 0

    async def ask(
        self,
        messages: list[dict[str, Any]],
        session: Any,
        preferred_provider: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        model_override: str | None = None,
    ) -> AIResult:
        self.llamadas += 1
        if not self._respuestas:
            raise AIError("sin respuestas")
        r = self._respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _resultado_con_tool_call(
    name: str, args: dict[str, Any], call_id: str = "c1"
) -> AIResult:
    import json as _json

    return AIResult(
        text="",
        provider="fake",
        model="fake",
        elapsed_s=0.0,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": _json.dumps(args),
                },
            }
        ],
    )


def test_tool_loop_llamada_duplicada_no_reejecuta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dos tool_calls idénticos en la misma ronda: el handler corre una vez."""
    ejecuciones: list[dict[str, Any]] = []

    async def fake_handler(**kwargs: Any) -> str:
        ejecuciones.append(kwargs)
        return "resultado"

    monkeypatch.setitem(tool_loop.HANDLERS, "buscar_libros", fake_handler)
    # Evitar que _buscar_libros_con_ids se use (no es el handler real aquí).
    monkeypatch.setattr(
        tool_loop,
        "_buscar_libros_con_ids",
        fake_handler,
    )

    chain = _FakeChain(
        [
            # Ronda 1: dos llamadas idénticas.
            AIResult(
                text="",
                provider="fake",
                model="fake",
                elapsed_s=0.0,
                tool_calls=[
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "buscar_libros",
                            "arguments": '{"consulta": "Satan"}',
                        },
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "buscar_libros",
                            "arguments": '{"consulta": "Satan"}',
                        },
                    },
                ],
            ),
            # Ronda 2: respuesta final.
            AIResult(
                text="respuesta final",
                provider="fake",
                model="fake",
                elapsed_s=0.0,
            ),
        ]
    )

    messages: list[dict[str, Any]] = [{"role": "user", "content": "hola"}]
    resultado = asyncio.run(
        tool_loop._run_tool_loop(
            chain,  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            messages,
            preferred_provider=None,
        )
    )
    assert resultado.text == "respuesta final"
    # El handler se ejecutó una sola vez, no dos.
    assert len(ejecuciones) == 1


def test_tool_loop_429_conserva_resultados(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Si _ask falla tras obtener resultados, se devuelve aviso claro."""

    async def fake_handler(**kwargs: Any) -> str:
        return "resultado de la herramienta"

    monkeypatch.setitem(tool_loop.HANDLERS, "buscar_libros", fake_handler)
    monkeypatch.setattr(tool_loop, "_buscar_libros_con_ids", fake_handler)

    chain = _FakeChain(
        [
            # Ronda 1: el modelo pide una herramienta.
            _resultado_con_tool_call("buscar_libros", {"consulta": "Satan"}),
            # Ronda 2: todos los proveedores fallan (429).
            AIError("rate limited"),
            # Reintento de resumen: también falla.
            AIError("rate limited"),
        ]
    )

    messages: list[dict[str, Any]] = [{"role": "user", "content": "hola"}]
    resultado = asyncio.run(
        tool_loop._run_tool_loop(
            chain,  # type: ignore[arg-type]
            object(),  # type: ignore[arg-type]
            messages,
            preferred_provider=None,
        )
    )
    # Se devuelve un aviso claro, no una respuesta inventada.
    assert resultado.provider == "none"
    assert "no está disponible" in resultado.text.lower()
    # Los resultados de la herramienta siguen en el historial.
    assert any(m.get("role") == "tool" for m in messages)
