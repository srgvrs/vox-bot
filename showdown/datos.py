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
_POKEAPI_URL = "https://pokeapi.co/api/v2"
_CACHE_DIR = Path(__file__).resolve().parent / "showdown"
_TIMEOUT = 30
_ARCHIVOS = ("moves", "pokedex", "learnsets")

# Cachés en memoria (se llenan con cargar_datos()).
moves: dict[str, Any] = {}
pokedex: dict[str, Any] = {}
learnsets: dict[str, Any] = {}

# Nombres oficiales de items y habilidades (PokeAPI). Clave: toid(slug).
ITEMS_N: dict[str, str] = {}
HABS_N: dict[str, str] = {}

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


def _slug_a_nombre(slug: str) -> str:
    """Convierte un slug de PokeAPI ('sitrus-berry') a nombre ('Sitrus Berry')."""
    return slug.replace("-", " ").title()


def _descargar_nombres_sync(endpoint: str) -> dict[str, str]:
    """Descarga la lista de nombres de PokeAPI (bloqueante)."""
    url = f"{_POKEAPI_URL}/{endpoint}?limit=3000"
    try:
        resp = requests.get(url, timeout=_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("No se pudo descargar %s: %s", url, exc)
        return {}
    resultados = data.get("results") if isinstance(data, dict) else None
    if not isinstance(resultados, list):
        return {}
    nombres: dict[str, str] = {}
    for entrada in resultados:
        if not isinstance(entrada, dict):
            continue
        slug = entrada.get("name")
        if isinstance(slug, str) and slug:
            nombres[toid(slug)] = _slug_a_nombre(slug)
    return nombres


async def cargar_nombres(endpoint: str, archivo: str) -> dict[str, str]:
    """Carga (o descarga) un dict {toid(slug): Nombre} desde PokeAPI.

    `endpoint` es "item" o "ability"; `archivo` es el nombre de la caché
    en disco (p. ej. "items_nombres"). Devuelve el dict cargado.
    """
    data = _leer_cache(archivo)
    if data is None:
        data = await asyncio.to_thread(_descargar_nombres_sync, endpoint)
        if data:
            await asyncio.to_thread(_escribir_cache, archivo, data)
    return data if isinstance(data, dict) else {}


async def cargar_datos() -> None:
    """Carga (o descarga) los JSON de Showdown y los nombres de PokeAPI."""
    global moves, pokedex, learnsets, ITEMS_N, HABS_N
    moves = await _obtener("moves")
    pokedex = await _obtener("pokedex")
    learnsets = await _obtener("learnsets")
    ITEMS_N = await cargar_nombres("item", "items_nombres")
    HABS_N = await cargar_nombres("ability", "abilities_nombres")
    logger.info(
        "Datos cargados: moves=%d pokedex=%d learnsets=%d items_n=%d habs_n=%d",
        len(moves),
        len(pokedex),
        len(learnsets),
        len(ITEMS_N),
        len(HABS_N),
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


# Nombres de tipo en español (clave: id en inglés de Showdown).
TIPOS_ES: dict[str, str] = {
    "normal": "Normal",
    "fire": "Fuego",
    "water": "Agua",
    "electric": "Eléctrico",
    "grass": "Planta",
    "ice": "Hielo",
    "fighting": "Lucha",
    "poison": "Veneno",
    "ground": "Tierra",
    "flying": "Volador",
    "psychic": "Psíquico",
    "bug": "Bicho",
    "rock": "Roca",
    "ghost": "Fantasma",
    "dragon": "Dragón",
    "dark": "Siniestro",
    "steel": "Acero",
    "fairy": "Hada",
}


def nombre_tipo(tipo: str | None) -> str:
    """Devuelve el nombre del tipo en español con mayúscula inicial."""
    if not tipo:
        return "—"
    return TIPOS_ES.get(tipo.lower(), tipo.capitalize())


def color_por_tipo(tipo: str | None) -> int:
    """Devuelve el color (int) asociado a un tipo, o un gris por defecto."""
    if not tipo:
        return 0x808080
    return _COLORES_TIPO.get(tipo.lower(), 0x808080)


def tipo_principal(pid: str) -> str | None:
    """Devuelve el tipo principal (id en inglés) de un Pokémon, o None."""
    entrada = _buscar(pokedex, pid)
    if not entrada:
        return None
    tipos = entrada.get("types")
    if isinstance(tipos, list) and tipos:
        return str(tipos[0]).lower()
    return None


def datos_pokemon(nombre: str) -> dict[str, Any] | None:
    """Devuelve la entrada de pokedex.json para un Pokémon (o None)."""
    return _buscar(pokedex, nombre)


def nombre_item(nombre: str) -> str:
    """Devuelve el nombre oficial de un item (fallback al id)."""
    return ITEMS_N.get(toid(nombre), nombre)


def nombre_habilidad(nombre: str) -> str:
    """Devuelve el nombre oficial de una habilidad (fallback al id)."""
    return HABS_N.get(toid(nombre), nombre)


def _es_stab(tipo_mov: str, tipos_pokemon: list[str]) -> bool:
    """Devuelve True si el tipo del movimiento es STAB del Pokémon."""
    return tipo_mov.lower() in {t.lower() for t in tipos_pokemon}


# Alias en español para búsqueda aproximada de movimientos.
_MOVES_ES: dict[str, str] = {
    "terremoto": "earthquake",
    "lanzallamas": "flamethrower",
    "rayo": "thunderbolt",
    "ventisca": "blizzard",
    "proteccion": "protect",
    "proteger": "protect",
    "descanso": "rest",
    "somnifero": "spore",
    "golpe cuerpo": "bodyslam",
    "doble filo": "doubleedge",
    "roca afilada": "stoneedge",
    "onda certera": "focusblast",
    "bola sombra": "shadowball",
    "psiquico": "psychic",
    "recuperacion": "recover",
    "sintesis": "synthesis",
    "danza dragon": "dragondance",
    "danza espada": "swordsdance",
    "danza aleteo": "quiverdance",
    "danza lluvia": "raindance",
    "danza solar": "sunnyday",
    "trampa rocas": "stealthrock",
    "puas": "spikes",
    "puas toxicas": "toxicspikes",
    "giro rapido": "rapidspin",
    "despeje": "defog",
    "respiro": "roost",
    "viento afin": "tailwind",
    "terreno electrico": "electricterrain",
    "terreno herboso": "grassyterrain",
    "terreno psiquico": "psychicterrain",
    "terreno brumoso": "mistyterrain",
    "sustituto": "substitute",
    "toxico": "toxic",
    "onda trueno": "thunderwave",
    "puño drenaje": "drainpunch",
    "combate cuerpo a cuerpo": "closecombat",
    "a bocajarro": "closecombat",
    "acua jet": "aquajet",
    "puño bala": "bulletpunch",
    "puño meteoro": "meteormash",
    "garra dragon": "dragonclaw",
    "garra umbria": "shadowclaw",
    "garra metal": "metalclaw",
    "colmillo fuego": "firefang",
    "colmillo hielo": "icefang",
    "colmillo trueno": "thunderfang",
    "colmillo veneno": "poisonfang",
    "colmillo psiquico": "psychicfangs",
    "puño trueno": "thunderpunch",
    "puño hielo": "icepunch",
    "puño fuego": "firepunch",
    "puño sombra": "shadowpunch",
    "tijera x": "xscissor",
    "cuchillada": "slash",
    "retroceso": "doubleedge",
    "truco": "trick",
    "cambio": "trick",
}


def buscar_movimiento(nombre: str) -> str | None:
    """Busca un movimiento por nombre (inglés o español) con tolerancia a errores.

    Devuelve el id de Showdown (clave de `moves`) o None si no se encuentra.
    """
    if not nombre or not nombre.strip():
        return None
    clave = toid(nombre)
    if not clave:
        return None
    if clave in moves:
        return clave
    alias = _MOVES_ES.get(nombre.strip().lower())
    if alias and alias in moves:
        return alias
    alias_toid = _MOVES_ES.get(clave)
    if alias_toid and alias_toid in moves:
        return alias_toid
    import difflib

    candidatos = difflib.get_close_matches(clave, list(moves.keys()), n=1, cutoff=0.75)
    return candidatos[0] if candidatos else None


def aprende_movimiento(pid: str, mov_id: str) -> bool | None:
    """Devuelve True/False si el Pokémon aprende el movimiento, o None sin datos."""
    if not learnsets:
        return None
    entrada = learnsets.get(toid(pid))
    if not isinstance(entrada, dict):
        return None
    learnset = entrada.get("learnset")
    if not isinstance(learnset, dict):
        return None
    return toid(mov_id) in learnset


def habilidades_pokemon(pid: str) -> list[str]:
    """Devuelve los nombres oficiales de las habilidades del Pokémon."""
    entrada = _buscar(pokedex, pid)
    if not entrada:
        return []
    habs = entrada.get("abilities")
    if not isinstance(habs, dict):
        return []
    return [nombre_habilidad(str(h)) for h in habs.values() if isinstance(h, str)]


def set_default(pid: str) -> dict[str, Any]:
    """Devuelve un set por defecto para el Pokémon (meta o set_sugerido).

    Estructura: {"pokemon", "item", "ability", "moves", "nature", "mode",
    "level", "evs", "ivs"}. Los campos sin datos quedan vacíos o con
    valores por defecto.
    """
    import meta as _meta

    set_: dict[str, Any] = {
        "pokemon": pid,
        "item": "",
        "ability": "",
        "moves": [],
        "nature": "Hardy",
        "mode": "champions",
        "level": 50,
        "evs": {},
        "ivs": {},
    }
    ficha = _meta.ficha(pid)
    if ficha:
        items = ficha.get("items") or []
        if items:
            set_["item"] = items[0][0]
        habs = ficha.get("habilidades") or []
        if habs:
            set_["ability"] = habs[0][0]
        movs = ficha.get("movimientos") or []
        set_["moves"] = [m[0] for m in movs[:4]]
        spreads = ficha.get("spreads") or []
        if spreads:
            reparto = spreads[0][0]
            if isinstance(reparto, dict):
                set_["evs"] = {k: int(v) for k, v in reparto.items()}
    if not set_["moves"]:
        set_["moves"] = set_sugerido(pid)
    return set_


def set_sugerido(pid: str) -> list[str]:
    """Sugiere un set de 4 movimientos para un Pokémon sin datos de uso.

    Filtra por movimientos de la gen 9 en learnsets.json, elige 2 STAB,
    1 de cobertura y Protect. Devuelve una lista de nombres de movimiento
    (vacía si no hay datos).
    """
    if not learnsets:
        return []
    entrada_pk = _buscar(pokedex, pid)
    if not entrada_pk:
        return []
    tipos = entrada_pk.get("types")
    if not isinstance(tipos, list) or not tipos:
        return []
    tipos_pk = [str(t) for t in tipos]

    entrada_ls = learnsets.get(toid(pid))
    if not isinstance(entrada_ls, dict):
        return []
    learnset = entrada_ls.get("learnset")
    if not isinstance(learnset, dict):
        return []

    # Movimientos disponibles en gen 9 (clave "9..." en la lista de fuentes).
    disponibles: list[str] = []
    for mov_id, fuentes in learnset.items():
        if not isinstance(fuentes, list):
            continue
        if any(isinstance(f, str) and f.startswith("9") for f in fuentes):
            disponibles.append(mov_id)

    stab: list[str] = []
    cobertura: list[str] = []
    tiene_protect = False
    for mov_id in disponibles:
        mov = moves.get(mov_id)
        if not isinstance(mov, dict):
            continue
        nombre_mov = mov.get("name") or mov_id
        if toid(nombre_mov) == "protect":
            tiene_protect = True
            continue
        tipo_mov = str(mov.get("type", ""))
        categoria = str(mov.get("category", ""))
        bp = mov.get("basePower")
        if categoria == "Status":
            continue
        if not isinstance(bp, (int, float)) or bp <= 0:
            continue
        if _es_stab(tipo_mov, tipos_pk):
            stab.append(nombre_mov)
        else:
            cobertura.append(nombre_mov)

    # Ordenar por potencia descendente para elegir los más fuertes.
    def _potencia(nombre_mov: str) -> float:
        mov = moves.get(toid(nombre_mov))
        if isinstance(mov, dict):
            bp = mov.get("basePower")
            if isinstance(bp, (int, float)):
                return float(bp)
        return 0.0

    stab.sort(key=_potencia, reverse=True)
    cobertura.sort(key=_potencia, reverse=True)

    elegidos: list[str] = []
    for nombre_mov in stab[:2]:
        if nombre_mov not in elegidos:
            elegidos.append(nombre_mov)
    for nombre_mov in cobertura:
        if len(elegidos) >= 3:
            break
        if nombre_mov not in elegidos:
            elegidos.append(nombre_mov)
    if tiene_protect and len(elegidos) < 4:
        elegidos.append("Protect")
    return elegidos[:4]
