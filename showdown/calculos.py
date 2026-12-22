"""Cálculo de stats finales (clásico y Champions) con aritmética entera."""
from __future__ import annotations

# 25 naturalezas: nombre -> (stat que sube, stat que baja) o None si neutra.
# Claves: hp, atk, def, spa, spd, spe.
NATURAS: dict[str, tuple[str, str] | None] = {
    "Hardy": None,
    "Lonely": ("atk", "def"),
    "Brave": ("atk", "spe"),
    "Adamant": ("atk", "spa"),
    "Naughty": ("atk", "spd"),
    "Bold": ("def", "atk"),
    "Docile": None,
    "Relaxed": ("def", "spe"),
    "Impish": ("def", "spa"),
    "Lax": ("def", "spd"),
    "Timid": ("spe", "atk"),
    "Hasty": ("spe", "def"),
    "Serious": None,
    "Jolly": ("spe", "spa"),
    "Naive": ("spe", "spd"),
    "Modest": ("spa", "atk"),
    "Mild": ("spa", "def"),
    "Quiet": ("spa", "spe"),
    "Bashful": None,
    "Rash": ("spa", "spd"),
    "Calm": ("spd", "atk"),
    "Gentle": ("spd", "def"),
    "Sassy": ("spd", "spe"),
    "Careful": ("spd", "spa"),
    "Quirky": None,
}

# Límites de validación.
MAX_EV_TOTAL = 510
MAX_EV_STAT = 252
MAX_SP_TOTAL = 66
MAX_SP_STAT = 32

_STATS = ("hp", "atk", "def", "spa", "spd", "spe")


def mult_nat(nat: str, stat: str) -> int:
    """Devuelve el multiplicador de naturaleza (10, 15 o 9) para un stat.

    Se usa aritmética entera: 10 = x1.0, 15 = x1.1, 9 = x0.9.
    """
    efecto = NATURAS.get(nat)
    if efecto is None:
        return 10
    sube, baja = efecto
    if stat == sube:
        return 15
    if stat == baja:
        return 9
    return 10


def _es_shedinja(nombre: str) -> bool:
    """Devuelve True si el Pokémon es Shedinja (HP fijo en 1)."""
    return nombre.strip().lower().replace(" ", "").replace("-", "") == "shedinja"


def stat_clasico(
    base: int,
    k: str,
    nivel: int,
    nat: str,
    ev: int = 0,
    iv: int = 31,
    nombre: str = "",
) -> int:
    """Calcula un stat final en modo clásico (gen 3+).

    HP:  ((2*base + iv + ev//4) * nivel) // 100 + nivel + 10
    Otros: (((2*base + iv + ev//4) * nivel) // 100 + 5) * mult // 10
    Shedinja siempre tiene 1 de HP.
    """
    if k == "hp" and _es_shedinja(nombre):
        return 1
    ev4 = ev // 4
    if k == "hp":
        return ((2 * base + iv + ev4) * nivel) // 100 + nivel + 10
    crudo = ((2 * base + iv + ev4) * nivel) // 100 + 5
    return (crudo * mult_nat(nat, k)) // 10


def stat_champions(
    base: int,
    k: str,
    sp: int,
    nat: str,
    nombre: str = "",
) -> int:
    """Calcula un stat final en modo Champions (nivel 50, SP en vez de EV).

    HP:  base + sp + 75
    Otros: ((base + sp + 20) * mult) // 10
    Shedinja siempre tiene 1 de HP.
    """
    if k == "hp" and _es_shedinja(nombre):
        return 1
    if k == "hp":
        return base + sp + 75
    crudo = base + sp + 20
    return (crudo * mult_nat(nat, k)) // 10


def validar_evs(evs: dict[str, int]) -> str | None:
    """Valida EVs. Devuelve un mensaje de error o None si son válidos."""
    for k, v in evs.items():
        if v < 0:
            return f"Los EV de {k} no pueden ser negativos."
        if v > MAX_EV_STAT:
            return f"El máximo de EV por stat es {MAX_EV_STAT} (recibido {v} en {k})."
    total = sum(evs.values())
    if total > MAX_EV_TOTAL:
        return f"El total de EV no puede superar {MAX_EV_TOTAL} (recibido {total})."
    return None


def validar_sp(sps: dict[str, int]) -> str | None:
    """Valida SP de Champions. Devuelve un mensaje de error o None si son válidos."""
    for k, v in sps.items():
        if v < 0:
            return f"Los SP de {k} no pueden ser negativos."
        if v > MAX_SP_STAT:
            return f"El máximo de SP por stat es {MAX_SP_STAT} (recibido {v} en {k})."
    total = sum(sps.values())
    if total > MAX_SP_TOTAL:
        return f"El total de SP no puede superar {MAX_SP_TOTAL} (recibido {total})."
    return None


def parsear_reparto(texto: str) -> dict[str, int]:
    """Parsea un reparto tipo '252 hp / 252 atk / 4 spe' a dict.

    Acepta claves hp, atk, def, spa, spd, spe (insensible a mayúsculas).
    Ignora tokens vacíos. Lanza ValueError si el formato es inválido.
    """
    reparto: dict[str, int] = {}
    if not texto.strip():
        return reparto
    for parte in texto.split("/"):
        tokens = parte.strip().split()
        if not tokens:
            continue
        if len(tokens) != 2:
            raise ValueError(f"Formato inválido en '{parte.strip()}'.")
        valor_txt, stat = tokens
        stat = stat.lower()
        if stat not in _STATS:
            raise ValueError(f"Stat desconocido: '{stat}'.")
        try:
            valor = int(valor_txt)
        except ValueError as exc:
            raise ValueError(f"Valor no numérico: '{valor_txt}'.") from exc
        reparto[stat] = reparto.get(stat, 0) + valor
    return reparto


def tabla_stats(
    nombre: str,
    base_stats: dict[str, int],
    finales: dict[str, int],
) -> str:
    """Devuelve una tabla en bloque de código con base y stat final."""
    etiquetas = {
        "hp": "HP",
        "atk": "Atk",
        "def": "Def",
        "spa": "SpA",
        "spd": "SpD",
        "spe": "Spe",
    }
    filas = []
    for k in _STATS:
        base = int(base_stats.get(k, 0) or 0)
        final = int(finales.get(k, 0) or 0)
        filas.append((etiquetas[k], str(base), str(final)))
    encabezado = ("Stat", "Base", "Final")
    anchos = [max(len(encabezado[i]), *(len(f[i]) for f in filas)) for i in range(3)]

    def _fila(cols: tuple[str, ...]) -> str:
        return "  ".join(c.ljust(anchos[i]) for i, c in enumerate(cols))

    lineas = [_fila(encabezado), _fila(tuple("-" * a for a in anchos))]
    lineas.extend(_fila(f) for f in filas)
    return "```\n" + "\n".join(lineas) + "\n```"
