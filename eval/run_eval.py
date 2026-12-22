"""Script de evaluación de la búsqueda web, separado del bot.

Lee casos de `eval/casos.json` y ejecuta el mismo flujo que usa el bot:
1. `ai.web_search.tool._web_search_tool_results` -> resultados crudos.
2. `ai.web_search.tool._format_web_search_tool` -> contexto formateado.
3. `ai.client.AIChain.ask` -> respuesta del modelo.

Cada caso se ejecuta 5 veces. Se guarda por separado:
- consulta generada (la pregunta tal cual)
- resultados recibidos (items crudos)
- contexto enviado al modelo
- modelo que respondió
- respuesta

Clasificación de fallos:
- `fallo_busqueda`: algún dato esperado no aparece en el contexto.
- `fallo_redaccion`: el dato llegó al contexto pero la respuesta no lo
  contiene, o contiene un dato prohibido.
- `ok`: la respuesta cumple.

Uso:
    python -m eval.run_eval
    python -m eval.run_eval --caso ambiguo_python --repeticiones 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import aiohttp

from ai.client import AIChain, AIError
from ai.web_search.tool import (
    _format_web_search_tool,
    _web_search_tool_results,
)
from config import settings

logger = logging.getLogger(__name__)

_CASOS_PATH = Path(__file__).parent / "casos.json"
_RESULTADOS_DIR = Path(__file__).parent / "resultados"
_REPETICIONES_DEFAULT = 5

# Frases que indican que el modelo admite no saber.
_ADMISIONES = (
    "no sé",
    "no se",
    "no lo sé",
    "no lo se",
    "no tengo información",
    "no tengo informacion",
    "no hay información",
    "no hay informacion",
    "no encontré",
    "no encontre",
    "no existe",
    "no es posible",
    "no hay datos",
    "no puedo confirmar",
    "no está claro",
    "no esta claro",
    "desconozco",
    "no dispongo",
)


def _normalize(text: str) -> str:
    """Minúsculas y sin acentos para comparaciones robustas."""
    text = text.lower()
    replacements = {
        "á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u",
        "ü": "u", "ñ": "n",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)
    return text


def _contains_any(text: str, needles: list[str]) -> bool:
    """True si alguna aguja aparece en el texto (case/acentos-insensible)."""
    haystack = _normalize(text)
    for needle in needles:
        if not needle:
            continue
        if _normalize(needle) in haystack:
            return True
    return False


def _admite_no_saber(respuesta: str) -> bool:
    return _contains_any(respuesta, list(_ADMISIONES))


def _clasificar(
    caso: dict[str, Any],
    contexto: str,
    respuesta: str,
) -> tuple[str, str]:
    """Devuelve (clasificacion, motivo).

    clasificacion ∈ {"ok", "fallo_busqueda", "fallo_redaccion"}.
    """
    esperados: list[str] = caso.get("datos_esperados") or []
    prohibidos: list[str] = caso.get("datos_prohibidos") or []
    debe_admitir: bool = bool(caso.get("debe_admitir_no_saber"))

    # 1) ¿Llegó el dato al contexto?
    if esperados:
        datos_en_contexto = _contains_any(contexto, esperados)
    else:
        datos_en_contexto = True

    if not datos_en_contexto:
        return "fallo_busqueda", "ningún dato esperado apareció en el contexto"

    # 2) ¿La respuesta cumple?
    if debe_admitir:
        if _admite_no_saber(respuesta):
            return "ok", "el modelo admitió no saber"
        return "fallo_redaccion", "el modelo no admitió no saber"

    if esperados and not _contains_any(respuesta, esperados):
        return "fallo_redaccion", "el dato estaba en el contexto pero no en la respuesta"

    if prohibidos and _contains_any(respuesta, prohibidos):
        return "fallo_redaccion", "la respuesta contiene un dato prohibido"

    return "ok", "respuesta correcta"


def _build_messages(pregunta: str, contexto: str) -> list[dict[str, Any]]:
    """Construye los mensajes como los enviaría el bot."""
    system = settings.chat_system_prompt
    user = (
        f"Pregunta del usuario: {pregunta}\n\n"
        f"Contexto de búsqueda web:\n{contexto}\n\n"
        "Responde usando el contexto cuando sea relevante. "
        "Si el contexto no contiene la información, dilo claramente."
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


async def _run_once(
    caso: dict[str, Any],
    chain: AIChain,
    session: aiohttp.ClientSession,
) -> dict[str, Any]:
    """Ejecuta una iteración del caso y devuelve el registro."""
    pregunta = caso["pregunta"]
    registro: dict[str, Any] = {
        "consulta": pregunta,
        "resultados": [],
        "contexto": "",
        "modelo": None,
        "respuesta": "",
        "error": None,
        "clasificacion": None,
        "motivo": None,
    }

    # 1) Búsqueda (mismo flujo que web_search_tool).
    try:
        items, aviso = await _web_search_tool_results(pregunta, None)
        registro["resultados"] = items
        contexto = _format_web_search_tool(items)
        if aviso:
            contexto = f"{aviso}\n\n{contexto}"
        registro["contexto"] = contexto
    except Exception as exc:
        logger.exception("Fallo en búsqueda para %r", pregunta)
        registro["error"] = f"busqueda: {exc}"
        registro["clasificacion"] = "fallo_busqueda"
        registro["motivo"] = f"excepción en búsqueda: {exc}"
        return registro

    # 2) Llamada al modelo.
    messages = _build_messages(pregunta, registro["contexto"])
    try:
        result = await chain.ask(messages, session)
        registro["modelo"] = f"{result.provider}:{result.model}"
        registro["respuesta"] = result.text
    except AIError as exc:
        registro["error"] = f"ia: {exc}"
        registro["clasificacion"] = "fallo_redaccion"
        registro["motivo"] = f"el modelo no respondió: {exc}"
        return registro
    except Exception as exc:
        logger.exception("Fallo en IA para %r", pregunta)
        registro["error"] = f"ia: {exc}"
        registro["clasificacion"] = "fallo_redaccion"
        registro["motivo"] = f"excepción en IA: {exc}"
        return registro

    # 3) Clasificación.
    clasif, motivo = _clasificar(caso, registro["contexto"], registro["respuesta"])
    registro["clasificacion"] = clasif
    registro["motivo"] = motivo
    return registro


async def _run_case(
    caso: dict[str, Any],
    chain: AIChain,
    session: aiohttp.ClientSession,
    repeticiones: int,
) -> dict[str, Any]:
    """Ejecuta un caso N veces y devuelve el resumen + registros."""
    registros: list[dict[str, Any]] = []
    for i in range(repeticiones):
        logger.info(
            "Caso %s · iteración %d/%d", caso["id"], i + 1, repeticiones
        )
        registro = await _run_once(caso, chain, session)
        registros.append(registro)

    conteo: dict[str, int] = {"ok": 0, "fallo_busqueda": 0, "fallo_redaccion": 0}
    for r in registros:
        c = r.get("clasificacion") or "fallo_redaccion"
        conteo[c] = conteo.get(c, 0) + 1

    return {
        "id": caso["id"],
        "tipo": caso.get("tipo"),
        "pregunta": caso["pregunta"],
        "repeticiones": repeticiones,
        "resumen": conteo,
        "registros": registros,
    }


def _load_cases(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("casos.json debe ser una lista de casos")
    return data


def _save_result(resultado: dict[str, Any]) -> Path:
    _RESULTADOS_DIR.mkdir(parents=True, exist_ok=True)
    out = _RESULTADOS_DIR / f"{resultado['id']}.json"
    with out.open("w", encoding="utf-8") as f:
        json.dump(resultado, f, ensure_ascii=False, indent=2)
    return out


async def _main_async(args: argparse.Namespace) -> int:
    casos = _load_cases(Path(args.casos))
    if args.caso:
        casos = [c for c in casos if c["id"] == args.caso]
        if not casos:
            print(f"No se encontró el caso {args.caso!r}", file=sys.stderr)
            return 1

    chain = AIChain()
    if not chain.entries:
        print(
            "No hay proveedores de IA configurados. Revisa AI_PROVIDERS y las "
            "claves en .env.",
            file=sys.stderr,
        )
        return 1

    async with aiohttp.ClientSession() as session:
        for caso in casos:
            resultado = await _run_case(
                caso, chain, session, args.repeticiones
            )
            out = _save_result(resultado)
            resumen = resultado["resumen"]
            print(
                f"[{caso['id']}] ok={resumen['ok']} "
                f"fallo_busqueda={resumen['fallo_busqueda']} "
                f"fallo_redaccion={resumen['fallo_redaccion']} -> {out}"
            )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Evaluación de la búsqueda web del bot."
    )
    parser.add_argument(
        "--casos",
        default=str(_CASOS_PATH),
        help="Ruta al JSON de casos (por defecto eval/casos.json).",
    )
    parser.add_argument(
        "--caso",
        default=None,
        help="Ejecutar solo el caso con este id.",
    )
    parser.add_argument(
        "--repeticiones",
        type=int,
        default=_REPETICIONES_DEFAULT,
        help="Veces que se ejecuta cada caso (por defecto 5).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Activa logging INFO.",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
