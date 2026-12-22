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

import showdown.datos as datos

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


def _validar_campos_opcionales(set_: dict[str, Any], idx: int) -> None:
    """Valida los campos opcionales nuevos (naturaleza, modo, nivel, EV/IV)."""
    import showdown.calculos as calculos

    naturaleza = set_.get("nature")
    if naturaleza is not None:
        if not isinstance(naturaleza, str) or naturaleza not in calculos.NATURAS:
            raise ValidacionError(
                f"La naturaleza del set #{idx} no es válida: '{naturaleza}'."
            )
    modo = set_.get("mode")
    if modo is not None and modo not in ("champions", "clasico"):
        raise ValidacionError(
            f"El modo del set #{idx} debe ser 'champions' o 'clasico'."
        )
    nivel = set_.get("level")
    if nivel is not None:
        if not isinstance(nivel, (int, float)) or not 1 <= int(nivel) <= 100:
            raise ValidacionError(
                f"El nivel del set #{idx} debe estar entre 1 y 100."
            )
    evs = set_.get("evs")
    if evs is not None:
        if not isinstance(evs, dict):
            raise ValidacionError(
                f"Los EV/SP del set #{idx} deben ser un diccionario."
            )
        limpio = {k: int(v) for k, v in evs.items() if isinstance(v, (int, float))}
        if modo == "champions":
            error = calculos.validar_sp(limpio)
        else:
            error = calculos.validar_evs(limpio)
        if error:
            raise ValidacionError(f"Set #{idx}: {error}")
    ivs = set_.get("ivs")
    if ivs is not None:
        if not isinstance(ivs, dict):
            raise ValidacionError(
                f"Los IV del set #{idx} deben ser un diccionario."
            )
        for k, v in ivs.items():
            if not isinstance(v, (int, float)) or not 0 <= int(v) <= 31:
                raise ValidacionError(
                    f"El IV de {k} en el set #{idx} debe estar entre 0 y 31."
                )


def aplicar_set_por_defecto(set_: dict[str, Any]) -> dict[str, Any]:
    """Rellena los campos vacíos de un set con set_default/set_sugerido.

    Solo rellena item, ability, moves y nature si están vacíos; nunca
    sobrescribe valores existentes. Devuelve el mismo dict (mutado).
    """
    if not isinstance(set_, dict):
        return set_
    pid = str(set_.get("pokemon") or set_.get("species") or "")
    if not pid:
        return set_
    defecto = datos.set_default(pid)
    if not isinstance(defecto, dict):
        return set_
    if not set_.get("item") and defecto.get("item"):
        set_["item"] = defecto["item"]
    if not set_.get("ability") and defecto.get("ability"):
        set_["ability"] = defecto["ability"]
    if not set_.get("moves") and defecto.get("moves"):
        set_["moves"] = list(defecto["moves"])
    if not set_.get("nature"):
        import meta as _meta

        nat = _meta.naturaleza_popular(pid) or defecto.get("nature") or "Hardy"
        set_["nature"] = nat
    return set_


def validar_sets(sets: list[dict[str, Any]]) -> None:
    """Valida los sets de un equipo antes de guardarlos.

    Comprueba: máximo 6 Pokémon, máximo 4 movimientos por set, y que
    cada Pokémon y movimiento existan en `datos.pokedex` / `datos.moves`.
    También valida los campos opcionales nuevos (naturaleza, modo, nivel,
    EV/SP, IV) si están presentes. Lanza `ValidacionError` si algo falla.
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
        if movs is not None:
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
        _validar_campos_opcionales(set_, idx)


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


async def buscar_pokemon_en_equipos(
    user_id: int, pid: str
) -> list[tuple[str, dict[str, Any]]]:
    """Devuelve [(nombre_equipo, set)] donde el usuario tiene ese Pokémon."""
    clave = datos.toid(pid)
    resultado: list[tuple[str, dict[str, Any]]] = []
    for equipo in await listar(user_id):
        for set_ in equipo.sets:
            if not isinstance(set_, dict):
                continue
            nombre_pk = set_.get("pokemon") or set_.get("species") or ""
            if datos.toid(str(nombre_pk)) == clave:
                resultado.append((equipo.nombre, set_))
                break
    return resultado


async def upsert_set(
    user_id: int, nombre_equipo: str, set_: dict[str, Any]
) -> tuple[str, int]:
    """Guarda o actualiza un set en un equipo del usuario.

    Devuelve (accion, total) donde accion es 'actualizado' o 'agregado'.
    Lanza ValidacionError si el set no es válido, EquipoNoEncontrado si el
    equipo no existe, o LimiteEquiposError si el equipo está lleno.
    """
    equipo = await obtener(user_id, nombre_equipo)
    if equipo is None:
        raise EquipoNoEncontrado(f"No existe el equipo '{nombre_equipo}'.")
    pid = datos.toid(str(set_.get("pokemon") or set_.get("species") or ""))
    if not pid:
        raise ValidacionError("El set no tiene Pokémon.")
    item_nuevo = datos.toid(str(set_.get("item") or ""))
    sets = [dict(s) for s in equipo.sets if isinstance(s, dict)]
    indice = None
    for i, s in enumerate(sets):
        actual = datos.toid(str(s.get("pokemon") or s.get("species") or ""))
        if actual == pid:
            indice = i
            break
    if indice is None:
        if len(sets) >= _MAX_POKEMON:
            raise LimiteEquiposError(
                f"El equipo ya tiene {_MAX_POKEMON} Pokémon."
            )
        aplicar_set_por_defecto(set_)
        item_nuevo = datos.toid(str(set_.get("item") or ""))
        if item_nuevo:
            for s in sets:
                if datos.toid(str(s.get("item") or "")) == item_nuevo:
                    raise ValidacionError(
                        f"El item '{set_.get('item')}' ya está en uso en el equipo."
                    )
        sets.append(set_)
        accion = "agregado"
    else:
        if item_nuevo:
            for i, s in enumerate(sets):
                if i == indice:
                    continue
                if datos.toid(str(s.get("item") or "")) == item_nuevo:
                    raise ValidacionError(
                        f"El item '{set_.get('item')}' ya está en uso en el equipo."
                    )
        sets[indice] = set_
        accion = "actualizado"
    validar_sets(sets)
    await guardar(user_id, nombre_equipo, sets)
    return accion, len(sets)


def _nombre_pokemon(set_: dict[str, Any]) -> str:
    """Devuelve el nombre visible del Pokémon de un set."""
    return str(set_.get("pokemon") or set_.get("species") or "?")


def _nombre_oficial_pokemon(nombre: str) -> str:
    """Devuelve el nombre oficial de Showdown del Pokémon (fallback al id)."""
    entrada = datos.datos_pokemon(nombre)
    if isinstance(entrada, dict):
        oficial = entrada.get("name")
        if isinstance(oficial, str) and oficial:
            return oficial
    return nombre


def _nombre_oficial_movimiento(nombre: str) -> str:
    """Devuelve el nombre oficial de Showdown del movimiento (fallback al id)."""
    entrada = datos.moves.get(datos.toid(nombre))
    if isinstance(entrada, dict):
        oficial = entrada.get("name")
        if isinstance(oficial, str) and oficial:
            return oficial
    return nombre


def _sp_a_ev(sp: int) -> int:
    """Convierte SP de Champions a EVs equivalentes.

    Regla: n SP = 8n - 4 EVs (0 SP = 0 EVs). Se usa para exportar en
    formato Showdown, que solo entiende EVs.
    """
    if sp <= 0:
        return 0
    return 8 * sp - 4


def _linea_evs(set_: dict[str, Any]) -> str | None:
    """Construye la línea 'EVs: ...' en formato Showdown.

    En modo champions convierte SP a EVs con `_sp_a_ev`. Solo incluye
    stats con valor > 0. Devuelve None si no hay inversión.
    """
    evs = set_.get("evs")
    if not isinstance(evs, dict) or not evs:
        return None
    es_champions = set_.get("mode", "champions") == "champions"
    etiquetas = {
        "hp": "HP",
        "atk": "Atk",
        "def": "Def",
        "spa": "SpA",
        "spd": "SpD",
        "spe": "Spe",
    }
    partes: list[str] = []
    for stat in ("hp", "atk", "def", "spa", "spd", "spe"):
        valor = evs.get(stat)
        if not isinstance(valor, (int, float)) or valor <= 0:
            continue
        ev = _sp_a_ev(int(valor)) if es_champions else int(valor)
        if ev <= 0:
            continue
        partes.append(f"{ev} {etiquetas[stat]}")
    if not partes:
        return None
    return "EVs: " + " / ".join(partes)


def _linea_ivs(set_: dict[str, Any]) -> str | None:
    """Construye la línea 'IVs: ...' solo si hay IVs distintos de 31."""
    ivs = set_.get("ivs")
    if not isinstance(ivs, dict) or not ivs:
        return None
    etiquetas = {
        "hp": "HP",
        "atk": "Atk",
        "def": "Def",
        "spa": "SpA",
        "spd": "SpD",
        "spe": "Spe",
    }
    partes: list[str] = []
    for stat in ("hp", "atk", "def", "spa", "spd", "spe"):
        valor = ivs.get(stat)
        if not isinstance(valor, (int, float)):
            continue
        if int(valor) == 31:
            continue
        partes.append(f"{int(valor)} {etiquetas[stat]}")
    if not partes:
        return None
    return "IVs: " + " / ".join(partes)


def exportar_set_pokepaste(set_: dict[str, Any]) -> str:
    """Exporta un único set en formato paste de Showdown.

    Sigue la sintaxis de pokepast.es: nombre @ item, Ability, Level,
    EVs, IVs, naturaleza y movimientos. Usa nombres oficiales con
    fallback al id.
    """
    lineas: list[str] = []
    nombre = _nombre_oficial_pokemon(_nombre_pokemon(set_))
    item = set_.get("item")
    if isinstance(item, str) and item:
        lineas.append(f"{nombre} @ {datos.nombre_item(item)}")
    else:
        lineas.append(nombre)
    habilidad = set_.get("ability")
    if isinstance(habilidad, str) and habilidad:
        lineas.append(f"Ability: {datos.nombre_habilidad(habilidad)}")
    es_champions = set_.get("mode", "champions") == "champions"
    nivel = 50 if es_champions else int(set_.get("level") or 100)
    if nivel != 100:
        lineas.append(f"Level: {nivel}")
    evs = _linea_evs(set_)
    if evs:
        lineas.append(evs)
    ivs = _linea_ivs(set_)
    if ivs:
        lineas.append(ivs)
    naturaleza = set_.get("nature")
    if isinstance(naturaleza, str) and naturaleza:
        lineas.append(f"{naturaleza} Nature")
    movs = set_.get("moves")
    if isinstance(movs, list):
        for mov in movs:
            if isinstance(mov, str) and mov:
                lineas.append(f"- {_nombre_oficial_movimiento(mov)}")
    return "\n".join(lineas)


def exportar_pokepaste(equipo: Equipo) -> str:
    """Exporta un equipo completo en formato paste de Showdown.

    Un bloque por Pokémon separados por una línea en blanco.
    """
    bloques: list[str] = []
    for set_ in equipo.sets:
        if not isinstance(set_, dict):
            continue
        bloques.append(exportar_set_pokepaste(set_))
    return "\n\n".join(bloques)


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
