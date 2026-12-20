"""Almacén de equipos Pokémon por usuario en SQLite (`equipos.db`).

Cada equipo pertenece a un usuario (`user_id`) y guarda una lista de sets
en JSON. Todas las consultas filtran por `user_id` para evitar accesos
cruzados. Las operaciones bloqueantes de `sqlite3` se ejecutan en
`asyncio.to_thread(...)`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import datos

logger = logging.getLogger(__name__)

_DB_PATH = Path(__file__).resolve().parent / "equipos.db"
_MAX_EQUIPOS = 10
_MAX_POKEMON = 6
_MAX_MOVIMIENTOS = 4
_CODIGO_LEN = 6
_CODIGO_ALFABETO = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

_ESQUEMA = """
CREATE TABLE IF NOT EXISTS equipos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    nombre TEXT NOT NULL,
    sets TEXT NOT NULL,
    es_default INTEGER NOT NULL DEFAULT 0,
    UNIQUE(user_id, nombre)
);
CREATE INDEX IF NOT EXISTS idx_equipos_user ON equipos(user_id);
CREATE TABLE IF NOT EXISTS compartidos (
    codigo TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    nombre TEXT NOT NULL,
    sets TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_compartidos_user ON compartidos(user_id);
"""


class EquipoError(Exception):
    """Error base del almacén de equipos."""


class LimiteEquiposError(EquipoError):
    """El usuario ya alcanzó el límite de equipos."""


class EquipoNoEncontrado(EquipoError):
    """El equipo solicitado no existe para ese usuario."""


class ValidacionError(EquipoError):
    """Los sets del equipo no cumplen las reglas."""


class CodigoNoEncontrado(EquipoError):
    """El código compartido no existe o no pertenece al usuario."""


@dataclass
class Equipo:
    """Equipo de un usuario con su lista de sets."""

    user_id: int
    nombre: str
    sets: list[dict[str, Any]] = field(default_factory=list)
    es_default: bool = False


def _conectar() -> sqlite3.Connection:
    """Abre una conexión a la base de datos y garantiza el esquema."""
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(_ESQUEMA)
    return conn


def _fila_a_equipo(fila: sqlite3.Row) -> Equipo:
    """Convierte una fila de SQLite en un objeto Equipo."""
    try:
        sets = json.loads(fila["sets"])
    except (TypeError, ValueError):
        sets = []
    if not isinstance(sets, list):
        sets = []
    return Equipo(
        user_id=int(fila["user_id"]),
        nombre=str(fila["nombre"]),
        sets=sets,
        es_default=bool(fila["es_default"]),
    )


def validar_sets(sets: list[dict[str, Any]]) -> None:
    """Valida los sets de un equipo antes de guardarlos.

    Comprueba: máximo 6 Pokémon, máximo 4 movimientos por set, y que
    cada Pokémon y movimiento existan en `datos.pokedex` / `datos.moves`.
    Lanza `ValidacionError` si algo falla.
    """
    if not isinstance(sets, list):
        raise ValidacionError("Los sets deben ser una lista.")
    if len(sets) > _MAX_POKEMON:
        raise ValidacionError(
            f"Un equipo no puede tener más de {_MAX_POKEMON} Pokémon."
        )
    for idx, set_ in enumerate(sets, start=1):
        if not isinstance(set_, dict):
            raise ValidacionError(f"El set #{idx} no es válido.")
        nombre_pk = set_.get("pokemon") or set_.get("species")
        if not isinstance(nombre_pk, str) or not nombre_pk.strip():
            raise ValidacionError(f"El set #{idx} no tiene Pokémon.")
        if datos.pokedex and datos.toid(nombre_pk) not in datos.pokedex:
            raise ValidacionError(
                f"El Pokémon '{nombre_pk}' del set #{idx} no existe."
            )
        movs = set_.get("moves")
        if movs is None:
            continue
        if not isinstance(movs, list):
            raise ValidacionError(
                f"Los movimientos del set #{idx} deben ser una lista."
            )
        if len(movs) > _MAX_MOVIMIENTOS:
            raise ValidacionError(
                f"El set #{idx} tiene más de {_MAX_MOVIMIENTOS} movimientos."
            )
        for mov in movs:
            if not isinstance(mov, str) or not mov.strip():
                raise ValidacionError(
                    f"Movimiento inválido en el set #{idx}."
                )
            if datos.moves and datos.toid(mov) not in datos.moves:
                raise ValidacionError(
                    f"El movimiento '{mov}' del set #{idx} no existe."
                )


def _guardar_sync(user_id: int, nombre: str, sets: list[dict[str, Any]]) -> Equipo:
    """Inserta o actualiza un equipo (bloqueante)."""
    validar_sets(sets)
    conn = _conectar()
    try:
        existente = conn.execute(
            "SELECT id FROM equipos WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        ).fetchone()
        if existente is None:
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM equipos WHERE user_id = ?",
                (user_id,),
            ).fetchone()["n"]
            if total >= _MAX_EQUIPOS:
                raise LimiteEquiposError(
                    f"Ya tienes {_MAX_EQUIPOS} equipos guardados; borra uno antes de crear otro."
                )
        conn.execute(
            """
            INSERT INTO equipos (user_id, nombre, sets)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, nombre) DO UPDATE SET sets = excluded.sets
            """,
            (user_id, nombre, json.dumps(sets, ensure_ascii=False)),
        )
        conn.commit()
        fila = conn.execute(
            "SELECT user_id, nombre, sets, es_default FROM equipos "
            "WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        ).fetchone()
        return _fila_a_equipo(fila)
    finally:
        conn.close()


def _listar_sync(user_id: int) -> list[Equipo]:
    """Lista los equipos de un usuario (bloqueante)."""
    conn = _conectar()
    try:
        filas = conn.execute(
            "SELECT user_id, nombre, sets, es_default FROM equipos "
            "WHERE user_id = ? ORDER BY es_default DESC, nombre COLLATE NOCASE",
            (user_id,),
        ).fetchall()
        return [_fila_a_equipo(f) for f in filas]
    finally:
        conn.close()


def _obtener_sync(user_id: int, nombre: str) -> Equipo | None:
    """Obtiene un equipo por nombre (bloqueante)."""
    conn = _conectar()
    try:
        fila = conn.execute(
            "SELECT user_id, nombre, sets, es_default FROM equipos "
            "WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        ).fetchone()
        return _fila_a_equipo(fila) if fila is not None else None
    finally:
        conn.close()


def _borrar_sync(user_id: int, nombre: str) -> bool:
    """Borra un equipo por nombre (bloqueante). Devuelve True si borró algo."""
    conn = _conectar()
    try:
        cur = conn.execute(
            "DELETE FROM equipos WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _set_default_sync(user_id: int, nombre: str) -> None:
    """Marca un equipo como predeterminado (bloqueante)."""
    conn = _conectar()
    try:
        existe = conn.execute(
            "SELECT 1 FROM equipos WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        ).fetchone()
        if existe is None:
            raise EquipoNoEncontrado(f"No existe el equipo '{nombre}'.")
        conn.execute(
            "UPDATE equipos SET es_default = 0 WHERE user_id = ?",
            (user_id,),
        )
        conn.execute(
            "UPDATE equipos SET es_default = 1 WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        )
        conn.commit()
    finally:
        conn.close()


async def guardar(user_id: int, nombre: str, sets: list[dict[str, Any]]) -> Equipo:
    """Guarda (crea o actualiza) un equipo del usuario."""
    return await asyncio.to_thread(_guardar_sync, user_id, nombre, sets)


async def listar(user_id: int) -> list[Equipo]:
    """Devuelve todos los equipos del usuario."""
    return await asyncio.to_thread(_listar_sync, user_id)


async def obtener(user_id: int, nombre: str) -> Equipo | None:
    """Devuelve un equipo del usuario o None si no existe."""
    return await asyncio.to_thread(_obtener_sync, user_id, nombre)


async def borrar(user_id: int, nombre: str) -> bool:
    """Borra un equipo del usuario. Devuelve True si existía."""
    return await asyncio.to_thread(_borrar_sync, user_id, nombre)


async def set_default(user_id: int, nombre: str) -> None:
    """Marca un equipo como predeterminado del usuario."""
    await asyncio.to_thread(_set_default_sync, user_id, nombre)


def _generar_codigo() -> str:
    """Genera un código aleatorio de 6 caracteres."""
    return "".join(secrets.choice(_CODIGO_ALFABETO) for _ in range(_CODIGO_LEN))


def _compartir_sync(user_id: int, nombre: str) -> str:
    """Crea un código compartido para un equipo (bloqueante)."""
    conn = _conectar()
    try:
        fila = conn.execute(
            "SELECT sets FROM equipos WHERE user_id = ? AND nombre = ?",
            (user_id, nombre),
        ).fetchone()
        if fila is None:
            raise EquipoNoEncontrado(f"No existe el equipo '{nombre}'.")
        sets_json = str(fila["sets"])
        for _ in range(10):
            codigo = _generar_codigo()
            try:
                conn.execute(
                    "INSERT INTO compartidos (codigo, user_id, nombre, sets) "
                    "VALUES (?, ?, ?, ?)",
                    (codigo, user_id, nombre, sets_json),
                )
                conn.commit()
                return codigo
            except sqlite3.IntegrityError:
                continue
        raise EquipoError("No se pudo generar un código único.")
    finally:
        conn.close()


def _revocar_sync(user_id: int, codigo: str) -> bool:
    """Revoca un código compartido del usuario (bloqueante)."""
    conn = _conectar()
    try:
        cur = conn.execute(
            "DELETE FROM compartidos WHERE user_id = ? AND codigo = ?",
            (user_id, codigo),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _obtener_compartido_sync(codigo: str) -> Equipo | None:
    """Obtiene un equipo compartido por código (bloqueante)."""
    conn = _conectar()
    try:
        fila = conn.execute(
            "SELECT user_id, nombre, sets FROM compartidos WHERE codigo = ?",
            (codigo,),
        ).fetchone()
        if fila is None:
            return None
        try:
            sets = json.loads(fila["sets"])
        except (TypeError, ValueError):
            sets = []
        if not isinstance(sets, list):
            sets = []
        return Equipo(
            user_id=int(fila["user_id"]),
            nombre=str(fila["nombre"]),
            sets=sets,
            es_default=False,
        )
    finally:
        conn.close()


async def compartir(user_id: int, nombre: str) -> str:
    """Genera un código compartido para un equipo del usuario."""
    return await asyncio.to_thread(_compartir_sync, user_id, nombre)


async def revocar(user_id: int, codigo: str) -> bool:
    """Revoca un código compartido del usuario. Devuelve True si existía."""
    return await asyncio.to_thread(_revocar_sync, user_id, codigo)


async def obtener_compartido(codigo: str) -> Equipo | None:
    """Devuelve el equipo asociado a un código compartido, o None."""
    return await asyncio.to_thread(_obtener_compartido_sync, codigo)


def _nombre_pokemon(set_: dict[str, Any]) -> str:
    """Devuelve el nombre visible del Pokémon de un set."""
    return str(set_.get("pokemon") or set_.get("species") or "?")


def _linea_stats(set_: dict[str, Any]) -> str | None:
    """Construye la línea de EVs/IVs/naturaleza en formato Showdown."""
    partes: list[str] = []
    evs = set_.get("evs")
    if isinstance(evs, dict):
        evs_txt = " / ".join(
            f"{int(v)} {stat.capitalize()}"
            for stat, v in evs.items()
            if isinstance(v, (int, float)) and v > 0
        )
        if evs_txt:
            partes.append(f"EVs: {evs_txt}")
    ivs = set_.get("ivs")
    if isinstance(ivs, dict):
        ivs_txt = " / ".join(
            f"{int(v)} {stat.capitalize()}"
            for stat, v in ivs.items()
            if isinstance(v, (int, float)) and v != 31
        )
        if ivs_txt:
            partes.append(f"IVs: {ivs_txt}")
    naturaleza = set_.get("nature")
    if isinstance(naturaleza, str) and naturaleza:
        partes.append(f"{naturaleza.capitalize()} Nature")
    return " ".join(partes) if partes else None


def _linea_movimientos(set_: dict[str, Any]) -> str | None:
    """Construye la línea de movimientos en formato Showdown."""
    movs = set_.get("moves")
    if not isinstance(movs, list):
        return None
    nombres = [str(m) for m in movs if isinstance(m, str) and m]
    if not nombres:
        return None
    return "- " + " / ".join(nombres)


def exportar(equipo: Equipo) -> str:
    """Exporta un equipo en formato paste de Pokémon Showdown.

    Usa los nombres oficiales de items y habilidades de `datos.py`.
    """
    bloques: list[str] = []
    for set_ in equipo.sets:
        if not isinstance(set_, dict):
            continue
        lineas: list[str] = []
        nombre = _nombre_pokemon(set_)
        item = set_.get("item")
        if isinstance(item, str) and item:
            lineas.append(f"{nombre} @ {datos.nombre_item(item)}")
        else:
            lineas.append(nombre)
        habilidad = set_.get("ability")
        if isinstance(habilidad, str) and habilidad:
            lineas.append(f"Ability: {datos.nombre_habilidad(habilidad)}")
        nivel = set_.get("level")
        if isinstance(nivel, (int, float)) and nivel != 100:
            lineas.append(f"Level: {int(nivel)}")
        tera = set_.get("teraType")
        if isinstance(tera, str) and tera:
            lineas.append(f"Tera Type: {tera.capitalize()}")
        stats = _linea_stats(set_)
        if stats:
            lineas.append(stats)
        movs = _linea_movimientos(set_)
        if movs:
            lineas.append(movs)
        bloques.append("\n".join(lineas))
    return "\n\n".join(bloques)
