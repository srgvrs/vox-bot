"""Descarga y consulta de estadísticas de Smogon (formato chaos)."""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

_BASE_URL = "https://www.smogon.com/stats"
_META_PATH = Path("meta.json")
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_MAX_RETRIES = 2


def _mes_anterior(anio: int, mes: int) -> tuple[int, int]:
    """Devuelve (año, mes) del mes anterior al indicado."""
    if mes == 1:
        return anio - 1, 12
    return anio, mes - 1


def _url_chaos(anio: int, mes: int, formato: str, rating: int) -> str:
    """Construye la URL del JSON chaos de Smogon.

    `formato` debe ser el nombre completo del formato (p. ej. "gen9ou",
    "gen9vgc2026regf"). Si no empieza por "gen", se antepone "gen9".
    """
    if not formato.startswith("gen"):
        formato = f"gen9{formato}"
    return f"{_BASE_URL}/{anio}-{mes:02d}/chaos/{formato}-{rating}.json"


async def _descargar_json(
    session: aiohttp.ClientSession, url: str
) -> dict[str, Any] | None:
    """Descarga un JSON con reintentos cortos. Devuelve None si no existe (404)."""
    for intento in range(_MAX_RETRIES + 1):
        try:
            async with session.get(url, timeout=_TIMEOUT) as resp:
                if resp.status == 404:
                    return None
                resp.raise_for_status()
                return await resp.json(content_type=None)
        except aiohttp.ClientResponseError as exc:
            if exc.status == 404:
                return None
            logger.warning("Error HTTP %s al descargar %s", exc.status, url)
        except (aiohttp.ClientError, TimeoutError) as exc:
            logger.warning("Error de red al descargar %s: %s", url, exc)
        if intento < _MAX_RETRIES:
            import asyncio

            await asyncio.sleep(1.5 * (intento + 1))
    return None


async def bajar_meta(
    mes: int | None = None,
    formato: str = "gen9ou",
    rating: int = 1630,
) -> Path:
    """Descarga el JSON chaos de Smogon y lo guarda en meta.json.

    Guarda solo el diccionario `data` (Pokémon -> estadísticas) para que
    `ficha()` pueda consultarlo directamente. Si el mes indicado (o el
    actual) no existe (404), prueba el mes anterior.
    Devuelve la ruta del archivo guardado.
    """
    hoy = date.today()
    anio = hoy.year
    mes_actual = mes if mes is not None else hoy.month

    async with aiohttp.ClientSession() as session:
        data = await _descargar_json(
            session, _url_chaos(anio, mes_actual, formato, rating)
        )
        if data is None:
            anio_prev, mes_prev = _mes_anterior(anio, mes_actual)
            logger.info(
                "Mes %s-%02d no disponible; probando %s-%02d",
                anio,
                mes_actual,
                anio_prev,
                mes_prev,
            )
            data = await _descargar_json(
                session, _url_chaos(anio_prev, mes_prev, formato, rating)
            )
        if data is None:
            raise FileNotFoundError(
                f"No se encontró el JSON chaos para {formato} {rating} "
                f"en {anio}-{mes_actual:02d} ni en el mes anterior."
            )

    pokemon = data.get("data", data)
    _META_PATH.write_text(
        json.dumps(pokemon, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(
        "meta.json actualizado (%s %s, %d Pokémon)",
        formato,
        rating,
        len(pokemon) if isinstance(pokemon, dict) else 0,
    )
    return _META_PATH


def _top_porcentajes(
    datos: dict[str, Any], limite: int
) -> list[tuple[str, float]]:
    """Devuelve los N elementos con mayor porcentaje de un diccionario de uso.

    El JSON chaos de Smogon guarda conteos crudos (no porcentajes), así que
    se normaliza por el total. Si el valor ya viene como dict con "p", se usa
    ese porcentaje directamente.
    """
    if not isinstance(datos, dict) or not datos:
        return []

    valores: list[tuple[str, float]] = []
    for nombre, info in datos.items():
        if isinstance(info, dict):
            pct = info.get("p")
            if isinstance(pct, (int, float)):
                valores.append((nombre, float(pct)))
        elif isinstance(info, (int, float)):
            valores.append((nombre, float(info)))

    if not valores:
        return []

    # Si los valores parecen conteos (suma > 100), normalizar a porcentaje.
    total = sum(v for _, v in valores)
    if total > 100:
        valores = [(n, v / total * 100.0) for n, v in valores]

    valores.sort(key=lambda x: x[1], reverse=True)
    return valores[:limite]


def ficha(nombre: str) -> dict[str, Any] | None:
    """Devuelve el top de habilidades, items, movimientos y compañeros.

    Lee meta.json. Devuelve None si el Pokémon no está en los datos.
    """
    if not _META_PATH.exists():
        return None
    try:
        data = json.loads(_META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("No se pudo leer meta.json: %s", exc)
        return None

    # meta.json guarda directamente el dict Pokémon -> stats (sin wrapper "data").
    pokemon = data.get("data", data)
    if not isinstance(pokemon, dict):
        return None

    clave = next(
        (k for k in pokemon if k.lower() == nombre.lower()), None
    )
    if clave is None:
        return None

    entrada = pokemon[clave]
    if not isinstance(entrada, dict):
        return None

    return {
        "nombre": clave,
        "habilidades": _top_porcentajes(entrada.get("Abilities", {}), 4),
        "items": _top_porcentajes(entrada.get("Items", {}), 4),
        "movimientos": _top_porcentajes(entrada.get("Moves", {}), 6),
        "companeros": _top_porcentajes(entrada.get("Teammates", {}), 6),
    }
