"""Descarga y consulta de estadísticas de Smogon (formato chaos)."""
from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import requests

logger = logging.getLogger(__name__)

_BASE_URL = "https://www.smogon.com/stats"
_META_PATH = Path(__file__).resolve().parent / "meta.json"
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_MAX_RETRIES = 2
_REQUESTS_TIMEOUT = 30
_MESES_A_MIRAR = 3
_META_MAX_AGE_DAYS = 30
_RATING_VGC = 1760

# Diccionario en memoria con los datos de meta.json. Se modifica in-place
# (clear/update) para que las referencias existentes sigan siendo válidas.
meta: dict[str, Any] = {}

# Metadatos del último meta.json descargado (mes, rating, formato).
_meta_info: dict[str, Any] = {}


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


def _cargar_pokemon() -> dict[str, Any] | None:
    """Carga el dict Pokémon -> stats desde meta.json (o None si falla)."""
    if not _META_PATH.exists():
        return None
    try:
        data = json.loads(_META_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("No se pudo leer meta.json: %s", exc)
        return None
    pokemon = data.get("data", data)
    return pokemon if isinstance(pokemon, dict) else None


def _buscar_clave(pokemon: dict[str, Any], nombre: str) -> str | None:
    """Busca una clave de Pokémon de forma tolerante (case + typo leve)."""
    claves = {k.lower(): k for k in pokemon}
    n = nombre.strip().lower()
    if n in claves:
        return claves[n]
    cercanos = difflib.get_close_matches(n, claves.keys(), n=1, cutoff=0.7)
    return claves[cercanos[0]] if cercanos else None


def ficha(nombre: str) -> dict[str, Any] | None:
    """Devuelve el top de habilidades, items, movimientos y compañeros.

    Usa el dict en memoria `meta` (poblado por `cargar_meta()`); si está
    vacío, intenta leer meta.json del disco. Devuelve None si el Pokémon
    no está en los datos. La búsqueda es tolerante a mayúsculas y a
    errores de tipeo leves.
    """
    pokemon: dict[str, Any] | None = meta if meta else _cargar_pokemon()
    if not pokemon:
        return None

    clave = _buscar_clave(pokemon, nombre)
    if clave is None:
        return None

    entrada = pokemon[clave]
    if not isinstance(entrada, dict):
        return None

    return {
        "nombre": clave,
        "habilidades": _top_porcentajes(entrada.get("Abilities", {}), 4),
        "items": _top_porcentajes(entrada.get("Items", {}), 4),
        "movimientos": _top_porcentajes(entrada.get("Moves", {}), 10),
        "companeros": _top_porcentajes(entrada.get("Teammates", {}), 6),
        "spreads": _top_spreads(entrada.get("Spreads", {}), 1),
    }


def _parsear_spread(texto: str) -> dict[str, int] | None:
    """Parsea un spread de Smogon tipo '252 Atk / 4 Def / 252 Spe' a dict.

    Devuelve claves hp/atk/def/spa/spd/spe. Ignora tokens inválidos.
    """
    _mapa = {
        "hp": "hp",
        "atk": "atk",
        "def": "def",
        "spa": "spa",
        "spd": "spd",
        "spe": "spe",
    }
    reparto: dict[str, int] = {}
    for parte in texto.split("/"):
        tokens = parte.strip().split()
        if len(tokens) != 2:
            continue
        valor_txt, stat_txt = tokens
        stat = _mapa.get(stat_txt.lower())
        if stat is None:
            continue
        try:
            reparto[stat] = reparto.get(stat, 0) + int(valor_txt)
        except ValueError:
            continue
    return reparto or None


def _top_spreads(datos: dict[str, Any], limite: int) -> list[tuple[dict[str, int], float]]:
    """Devuelve los N spreads más usados como (dict_stats, porcentaje)."""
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
    total = sum(v for _, v in valores)
    if total > 100:
        valores = [(n, v / total * 100.0) for n, v in valores]
    valores.sort(key=lambda x: x[1], reverse=True)
    resultado: list[tuple[dict[str, int], float]] = []
    for texto, pct in valores[:limite]:
        reparto = _parsear_spread(texto)
        if reparto:
            resultado.append((reparto, pct))
    return resultado


def items_populares(nombre: str, limite: int = 8) -> list[tuple[str, float]]:
    """Devuelve los items más usados de un Pokémon según el meta."""
    ficha_datos = ficha(nombre)
    if not ficha_datos:
        return []
    return list(ficha_datos.get("items") or [])[:limite]


def movimientos_populares(nombre: str, limite: int = 25) -> list[tuple[str, float]]:
    """Devuelve los movimientos más usados de un Pokémon según el meta."""
    ficha_datos = ficha(nombre)
    if not ficha_datos:
        return []
    return list(ficha_datos.get("movimientos") or [])[:limite]


def habilidades_populares(nombre: str, limite: int = 25) -> list[tuple[str, float]]:
    """Devuelve las habilidades más usadas de un Pokémon según el meta."""
    ficha_datos = ficha(nombre)
    if not ficha_datos:
        return []
    return list(ficha_datos.get("habilidades") or [])[:limite]


def naturaleza_popular(nombre: str) -> str | None:
    """Devuelve la naturaleza del spread más popular del meta, o None."""
    ficha_datos = ficha(nombre)
    if not ficha_datos:
        return None
    spreads = ficha_datos.get("spreads") or []
    if not spreads:
        return None
    primero = spreads[0]
    if isinstance(primero, (list, tuple)) and primero:
        primero = primero[0]
    if isinstance(primero, dict):
        nat = primero.get("nature")
        if isinstance(nat, str) and nat:
            return nat
    return None


def set_default(nombre: str) -> dict[str, Any] | None:
    """Devuelve un set por defecto del meta para el Pokémon (o None)."""
    ficha_datos = ficha(nombre)
    if not ficha_datos:
        return None
    set_: dict[str, Any] = {
        "pokemon": ficha_datos["nombre"],
        "item": "",
        "ability": "",
        "moves": [],
        "nature": "Hardy",
        "mode": "champions",
        "level": 50,
        "evs": {},
        "ivs": {},
    }
    items = ficha_datos.get("items") or []
    if items:
        set_["item"] = items[0][0]
    habs = ficha_datos.get("habilidades") or []
    if habs:
        set_["ability"] = habs[0][0]
    movs = ficha_datos.get("movimientos") or []
    set_["moves"] = [m[0] for m in movs[:4]]
    spreads = ficha_datos.get("spreads") or []
    if spreads:
        reparto = spreads[0][0]
        if isinstance(reparto, dict):
            set_["evs"] = {k: int(v) for k, v in reparto.items()}
    return set_


def diagnostico() -> dict[str, Any]:
    """Devuelve un resumen de meta.json para diagnóstico rápido."""
    pokemon = meta if meta else _cargar_pokemon()
    if not pokemon:
        return {"ok": False, "motivo": "meta.json ausente o ilegible"}
    return {
        "ok": True,
        "total": len(pokemon),
        "ejemplos": list(pokemon)[:15],
    }


def meses_candidatos(cantidad: int = _MESES_A_MIRAR) -> list[str]:
    """Devuelve los últimos `cantidad` meses en formato 'YYYY-MM' (más reciente primero)."""
    hoy = date.today()
    anio, mes = hoy.year, hoy.month
    resultado: list[str] = []
    for _ in range(cantidad):
        resultado.append(f"{anio}-{mes:02d}")
        anio, mes = _mes_anterior(anio, mes)
    return resultado


def _listar_chaos_sync(mes: str) -> list[str]:
    """Lista los archivos del directorio chaos de un mes (bloqueante)."""
    url = f"{_BASE_URL}/{mes}/chaos/"
    try:
        resp = requests.get(url, timeout=_REQUESTS_TIMEOUT)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("No se pudo listar %s: %s", url, exc)
        return []
    return re.findall(r'href="([^"]+\.json)"', resp.text)


async def elegir_archivo(mes: str) -> str | None:
    """Elige el archivo chaos de VGC con rating 1760 para el mes dado.

    Lista el directorio chaos del mes y devuelve el nombre del archivo que
    contiene "vgc" y termina en "-1760.json". Devuelve None si no hay.
    """
    archivos = await asyncio.to_thread(_listar_chaos_sync, mes)
    for nombre in archivos:
        if "vgc" in nombre.lower() and nombre.endswith("-1760.json"):
            return nombre
    return None


def _descargar_sync(url: str) -> dict[str, Any]:
    """Descarga un JSON (bloqueante). Lanza excepción si falla."""
    resp = requests.get(url, timeout=_REQUESTS_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _escribir_atomico(path: Path, data: dict[str, Any]) -> None:
    """Escribe JSON de forma atómica (tmp + replace) en la ruta indicada."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".meta-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


async def actualizar_meta() -> Path:
    """Descarga el chaos VGC 1760 más reciente y lo guarda en meta.json.

    Prueba los últimos meses (más reciente primero) y usa el primer archivo
    que contenga "vgc" y termine en "-1760.json". Escritura atómica.
    """
    for mes in meses_candidatos():
        archivo = await elegir_archivo(mes)
        if archivo is None:
            logger.info("Sin archivo VGC 1760 en %s; probando mes anterior", mes)
            continue
        url = f"{_BASE_URL}/{mes}/chaos/{archivo}"
        try:
            data = await asyncio.to_thread(_descargar_sync, url)
        except (requests.RequestException, ValueError) as exc:
            logger.warning("Error al descargar %s: %s", url, exc)
            continue
        pokemon = data.get("data", data)
        if not isinstance(pokemon, dict) or not pokemon:
            logger.warning("JSON vacío o inválido en %s", url)
            continue
        await asyncio.to_thread(_escribir_atomico, _META_PATH, pokemon)
        _meta_info.clear()
        _meta_info.update(
            {"mes": mes, "rating": _RATING_VGC, "formato": archivo}
        )
        logger.info(
            "meta.json actualizado desde %s (%d Pokémon)", url, len(pokemon)
        )
        return _META_PATH
    raise FileNotFoundError(
        "No se encontró ningún archivo VGC 1760 en los últimos meses."
    )


def cargar_meta() -> bool:
    """Carga meta.json en el dict global `meta` (in-place). Devuelve True si ok."""
    pokemon = _cargar_pokemon()
    if pokemon is None:
        return False
    meta.clear()
    meta.update(pokemon)
    return True


def meta_info() -> dict[str, Any]:
    """Devuelve los metadatos del último meta.json (mes, rating, formato)."""
    return dict(_meta_info)


def meta_vieja() -> bool:
    """Devuelve True si meta.json no existe o tiene más de 30 días."""
    if not _META_PATH.exists():
        return True
    try:
        mtime = datetime.fromtimestamp(
            _META_PATH.stat().st_mtime, tz=timezone.utc
        )
    except OSError:
        return True
    edad = datetime.now(tz=timezone.utc) - mtime
    return edad.days >= _META_MAX_AGE_DAYS
