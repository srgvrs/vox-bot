"""Datos estáticos de Pokémon Showdown (moves, pokedex, items, abilities).

Descarga los JSON de play.pokemonshowdown.com/data y los cachea en disco
en la carpeta `showdown/`. Las funciones de consulta son tolerantes a
datos ausentes: si un id no existe, devuelven el id tal cual.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

_BASE_URL = "https://play.pokemonshowdown.com/data"
_CACHE_DIR = Path(__file__).resolve().parent / "showdown"
_TIMEOUT = 30
_ARCHIVOS = ("moves", "pokedex", "items", "abilities")

# Cachés en memoria (se llenan con cargar_datos()).
moves: dict[str, Any] = {}
pokedex: dict[str, Any] = {}
items: dict[str, Any] = {}
abilities: dict[str, Any] = {}

# Colores por tipo (para el embed).
_COLORES_TIPO: dict[str, int] = {
    "normal": 0xA8A878,
    "fire": 0xF08030,
    "water": 0x6890F0,
    "electric": 0xF8D030,
    "grass": 0x78C850,
    "ice": 0x98D8D8,
    "fighting": 0xC03028,
    "poison": 0xA040A0,
    "ground": 0xE0C068,
    "flying": 0xA890F0,
    "psychic": 0xF85888,
    "bug": 0xA8B820,
    "rock": 0xB8A038,
    "ghost": 0x705898,
    "dragon": 0x7038F8,
    "dark": 0x705848,
    "steel": 0xB8B8D0,
    "fairy": 0xEE99AC,
}


def toid(nombre: str) -> str:
    """Normaliza un nombre al formato id de Showdown (minúsculas, sin símbolos)."""
    return re.sub(r"[^a-z0-9]", "", nombre.lower())


def sprite_url(nombre: str) -> str:
    """Devuelve la URL del sprite de un Pokémon en Showdown."""
    return f"https://play.pokemonshowdown.com/sprites/gen5/{toid(nombre)}.png"


def _descargar_sync(nombre: str) -> dict[str, Any] | None:
    """Descarga un JSON de Showdown (bloqueante). Devuelve None si falla."""
    url = f"{_BASE_URL}/{nombre}.json"
    try:
        resp = requests.get(url, timeout=_TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("No se pudo descargar %s: %s", url, exc)
        return None


def _leer_cache(nombre: str) -> dict[str, Any] | None:
    """Lee un JSON de la caché en disco. Devuelve None si no existe o falla."""
    path = _CACHE_DIR / f"{nombre}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("No se pudo leer %s: %s", path, exc)
        return None


def _escribir_cache(nombre: str, data: dict[str, Any]) -> None:
    """Escribe un JSON en la caché en disco."""
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = _CACHE_DIR / f"{nombre}.json"
    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logger.warning("No se pudo escribir %s: %s", path, exc)


async def _obtener(nombre: str) -> dict[str, Any]:
    """Devuelve los datos de un archivo: caché en disco o descarga."""
    data = _leer_cache(nombre)
    if data is not None:
        return data
    data = await asyncio.to_thread(_descargar_sync, nombre)
    if data is None:
        return {}
    await asyncio.to_thread(_escribir_cache, nombre, data)
    return data


async def cargar_datos() -> None:
    """Carga (o descarga) los cuatro JSON de Showdown en memoria."""
    global moves, pokedex, items, abilities
    moves = await _obtener("moves")
    pokedex = await _obtener("pokedex")
    items = await _obtener("items")
    abilities = await _obtener("abilities")
    logger.info(
        "Datos de Showdown cargados: moves=%d pokedex=%d items=%d abilities=%d",
        len(moves),
        len(pokedex),
        len(items),
        len(abilities),
    )


def _buscar(diccionario: dict[str, Any], nombre: str) -> dict[str, Any] | None:
    """Busca una entrada por id normalizado. Devuelve None si no existe."""
    if not diccionario:
        return None
    clave = toid(nombre)
    entrada = diccionario.get(clave)
    return entrada if isinstance(entrada, dict) else None


def linea_movimiento(nombre: str) -> str:
    """Devuelve una línea con tipo, categoría, potencia y precisión del movimiento.

    Si el movimiento no está en moves.json, devuelve el id sin romper.
    """
    entrada = _buscar(moves, nombre)
    if entrada is None:
        return f"• {nombre}"
    tipo = entrada.get("type", "?")
    categoria = entrada.get("category", "?")
    potencia = entrada.get("basePower")
    precision = entrada.get("accuracy")
    partes = [f"**{nombre}**", f"tipo {tipo}", categoria]
    if isinstance(potencia, (int, float)) and potencia > 0:
        partes.append(f"pot {potencia}")
    if isinstance(precision, (int, float)) and precision > 0:
        partes.append(f"prec {precision}")
    return "• " + " · ".join(partes)


def color_por_tipo(tipo: str | None) -> int:
    """Devuelve el color (int) asociado a un tipo, o un gris por defecto."""
    if not tipo:
        return 0x808080
    return _COLORES_TIPO.get(tipo.lower(), 0x808080)


def datos_pokemon(nombre: str) -> dict[str, Any] | None:
    """Devuelve la entrada de pokedex.json para un Pokémon (o None)."""
    return _buscar(pokedex, nombre)


def datos_item(nombre: str) -> dict[str, Any] | None:
    """Devuelve la entrada de items.json para un item (o None)."""
    return _buscar(items, nombre)


def datos_habilidad(nombre: str) -> dict[str, Any] | None:
    """Devuelve la entrada de abilities.json para una habilidad (o None)."""
    return _buscar(abilities, nombre)
