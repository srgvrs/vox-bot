"""Cog con el comando /ficha para consultar estadísticas de Smogon."""
from __future__ import annotations

import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

import calculos
import datos
import graficas
import meta

logger = logging.getLogger(__name__)


def _nombre_oficial(diccionario: dict, nombre: str) -> str:
    """Devuelve el nombre oficial de una entrada de Showdown (fallback al id)."""
    for clave in (datos.toid(nombre), nombre, nombre.lower()):
        entrada = diccionario.get(clave)
        if isinstance(entrada, dict):
            oficial = entrada.get("name")
            if isinstance(oficial, str) and oficial:
                return oficial
    return nombre


def _nombre_item(nombre: str) -> str:
    """Nombre oficial de un item (PokeAPI, fallback al id)."""
    return datos.nombre_item(nombre)


def _nombre_habilidad(nombre: str) -> str:
    """Nombre oficial de una habilidad (PokeAPI, fallback al id)."""
    return datos.nombre_habilidad(nombre)


def _formatear_top(items: list[tuple[str, float]]) -> str:
    """Formatea una lista de (nombre, porcentaje) en líneas de texto."""
    if not items:
        return "—"
    return "\n".join(f"• {nombre} — {pct:.1f}%" for nombre, pct in items)


def _formatear_items(items: list[tuple[str, float]]) -> str:
    """Formatea items con nombre oficial y % entero."""
    if not items:
        return "—"
    lineas = []
    for nombre, pct in items:
        oficial = _nombre_item(nombre)
        lineas.append(f"• {oficial} — {round(pct)}%")
    return "\n".join(lineas)


def _formatear_habilidades(items: list[tuple[str, float]]) -> str:
    """Formatea habilidades con nombre oficial y % entero."""
    if not items:
        return "—"
    lineas = []
    for nombre, pct in items:
        oficial = _nombre_habilidad(nombre)
        lineas.append(f"• {oficial} — {round(pct)}%")
    return "\n".join(lineas)


def _formatear_companeros(items: list[tuple[str, float]]) -> str:
    """Formatea compañeros en una sola línea separados por ' · '."""
    if not items:
        return "—"
    return " · ".join(f"{nombre} ({round(pct)}%)" for nombre, pct in items)


def _categoria_corta(cat: str) -> str:
    """Traduce la categoría de Showdown a Fís/Esp/Est."""
    return {"Physical": "Fís", "Special": "Esp", "Status": "Est"}.get(cat, cat or "—")


def _categoria_letra(cat: str) -> str:
    """Devuelve una sola letra para la categoría (F/E/S)."""
    return {"Physical": "F", "Special": "E", "Status": "S"}.get(cat, "?")


_MOVES_POR_PAGINA = 6
_ANCHO_FILA_MOV = 28


def _tabla_movimientos(
    movimientos: list[tuple[str, float]], pagina: int = 0
) -> str:
    """Devuelve una tabla en bloque de código con una página de movimientos.

    Cada fila mide como máximo 28 caracteres:
    nombre[:12] + tipo[:4] + categoría (1 letra) + potencia + uso%.
    """
    if not movimientos:
        return "—"
    inicio = pagina * _MOVES_POR_PAGINA
    trozo = movimientos[inicio : inicio + _MOVES_POR_PAGINA]
    if not trozo:
        return "—"

    filas: list[tuple[str, str, str, str, str]] = []
    for nombre, pct in trozo:
        entrada = datos.moves.get(datos.toid(nombre))
        if isinstance(entrada, dict):
            oficial = str(entrada.get("name") or nombre)
            tipo = str(entrada.get("type", "—"))
            cat = _categoria_letra(str(entrada.get("category", "")))
            bp = entrada.get("basePower")
            pot = str(int(bp)) if isinstance(bp, (int, float)) and bp > 0 else "—"
        else:
            oficial, tipo, cat, pot = nombre, "—", "?", "—"
        filas.append(
            (
                oficial[:12],
                tipo[:4],
                cat,
                pot,
                f"{round(pct)}%",
            )
        )

    encabezado = ("Mov", "Tipo", "C", "Pot", "Uso")
    anchos = [
        max(len(encabezado[i]), *(len(f[i]) for f in filas)) for i in range(5)
    ]

    def _fila(cols: tuple[str, ...]) -> str:
        return " ".join(c.ljust(anchos[i]) for i, c in enumerate(cols))

    lineas = [_fila(encabezado), _fila(tuple("-" * a for a in anchos))]
    lineas.extend(_fila(f) for f in filas)
    return "```\n" + "\n".join(lineas) + "\n```"


def _descripcion_stats(nombre: str) -> str:
    """Devuelve una línea con los tipos del Pokémon (o cadena vacía)."""
    entrada = datos.datos_pokemon(nombre)
    if not entrada:
        return ""
    tipos = entrada.get("types")
    if isinstance(tipos, list) and tipos:
        return "Tipos: " + " / ".join(str(t) for t in tipos)
    return ""


def _archivo_stats(nombre: str) -> discord.File | None:
    """Genera el PNG de stats base como discord.File (o None si no hay datos)."""
    entrada = datos.datos_pokemon(nombre)
    if not entrada:
        return None
    base = entrada.get("baseStats")
    if not isinstance(base, dict) or not base:
        return None
    buffer = graficas.grafica_stats(base)
    return discord.File(buffer, filename="stats.png")


def _tabla_movimientos_simples(nombres: list[str]) -> str:
    """Devuelve una tabla en bloque de código con una lista de movimientos."""
    if not nombres:
        return "—"
    filas: list[tuple[str, str, str, str, str]] = []
    for nombre in nombres:
        entrada = datos.moves.get(datos.toid(nombre))
        if isinstance(entrada, dict):
            oficial = entrada.get("name") or nombre
            tipo = str(entrada.get("type", "—"))
            cat = _categoria_corta(str(entrada.get("category", "")))
            bp = entrada.get("basePower")
            pot = str(bp) if isinstance(bp, (int, float)) and bp > 0 else "—"
            acc = entrada.get("accuracy")
            prec = (
                str(acc)
                if isinstance(acc, (int, float))
                and not isinstance(acc, bool)
                and acc > 0
                else "—"
            )
        else:
            oficial, tipo, cat, pot, prec = nombre, "—", "—", "—", "—"
        filas.append((oficial, tipo, cat, pot, prec))

    encabezado = ("Movimiento", "Tipo", "Cat", "Pot", "Prec")
    anchos = [
        max(len(encabezado[i]), *(len(f[i]) for f in filas)) for i in range(5)
    ]

    def _fila(cols: tuple[str, ...]) -> str:
        return "  ".join(c.ljust(anchos[i]) for i, c in enumerate(cols))

    lineas = [_fila(encabezado), _fila(tuple("-" * a for a in anchos))]
    lineas.extend(_fila(f) for f in filas)
    return "```\n" + "\n".join(lineas) + "\n```"


def embed_ficha(f: dict, pagina_movs: int = 0) -> discord.Embed:
    """Construye el embed de /ficha a partir del dict devuelto por meta.ficha()."""
    nombre = f["nombre"]
    entrada = datos.datos_pokemon(nombre)
    tipo_principal = None
    if entrada and isinstance(entrada.get("types"), list) and entrada["types"]:
        tipo_principal = str(entrada["types"][0])

    embed = discord.Embed(
        title=f"Ficha: {nombre}",
        color=discord.Color(datos.color_por_tipo(tipo_principal)),
    )
    embed.set_thumbnail(url=datos.sprite_url(nombre))

    descripcion = _descripcion_stats(nombre)
    if descripcion:
        embed.description = descripcion

    embed.add_field(
        name="Habilidades",
        value=_formatear_habilidades(f["habilidades"]),
        inline=True,
    )
    embed.add_field(
        name="Items",
        value=_formatear_items(f["items"]),
        inline=True,
    )

    movimientos = f.get("movimientos") or []
    total_paginas = max(
        1, (len(movimientos) + _MOVES_POR_PAGINA - 1) // _MOVES_POR_PAGINA
    )
    titulo_movs = "Movimientos"
    if total_paginas > 1:
        titulo_movs = f"Movimientos ({pagina_movs + 1}/{total_paginas})"
    embed.add_field(
        name=titulo_movs,
        value=_tabla_movimientos(movimientos, pagina_movs),
        inline=False,
    )

    embed.add_field(
        name="Compañeros",
        value=_formatear_companeros(f["companeros"]),
        inline=False,
    )

    info = meta.meta_info()
    if info:
        partes = []
        if info.get("mes"):
            partes.append(f"Mes: {info['mes']}")
        if info.get("rating"):
            partes.append(f"Rating: {info['rating']}")
        if partes:
            embed.set_footer(text=" · ".join(partes))
    return embed


def embed_ficha_sin_uso(nombre: str) -> discord.Embed | None:
    """Embed de respaldo cuando el Pokémon está en pokedex pero no en meta.

    Muestra tipos, stats base, sprite, habilidades y un set sugerido.
    Devuelve None si el Pokémon tampoco está en pokedex.json.
    """
    entrada = datos.datos_pokemon(nombre)
    if not entrada:
        return None

    nombre_oficial = entrada.get("name") or nombre
    tipos = entrada.get("types")
    tipo_principal = str(tipos[0]) if isinstance(tipos, list) and tipos else None

    embed = discord.Embed(
        title=f"Ficha: {nombre_oficial}",
        color=discord.Color(datos.color_por_tipo(tipo_principal)),
    )
    embed.set_thumbnail(url=datos.sprite_url(nombre_oficial))

    descripcion = _descripcion_stats(nombre_oficial)
    if descripcion:
        embed.description = descripcion

    embed.add_field(
        name="Aviso",
        value="Sin datos de uso en este formato/rating.",
        inline=False,
    )

    habs = entrada.get("abilities")
    if isinstance(habs, dict) and habs:
        lineas = [f"• {datos.nombre_habilidad(h)}" for h in habs.values()]
        embed.add_field(
            name="Habilidades",
            value="\n".join(lineas),
            inline=True,
        )

    sugeridos = datos.set_sugerido(nombre_oficial)
    if sugeridos:
        embed.add_field(
            name="Set sugerido",
            value=_tabla_movimientos_simples(sugeridos),
            inline=False,
        )

    info = meta.meta_info()
    if info:
        partes = []
        if info.get("mes"):
            partes.append(f"Mes: {info['mes']}")
        if info.get("rating"):
            partes.append(f"Rating: {info['rating']}")
        if partes:
            embed.set_footer(text=" · ".join(partes))
    return embed


_NATURAS_ES: dict[str, str] = {
    "fuerte": "Hardy",
    "solitario": "Lonely",
    "valiente": "Brave",
    "audaz": "Adamant",
    "pícaro": "Naughty",
    "picaro": "Naughty",
    "osado": "Bold",
    "dócil": "Docile",
    "docil": "Docile",
    "plácido": "Relaxed",
    "placido": "Relaxed",
    "agresivo": "Impish",
    "descuidado": "Lax",
    "miedoso": "Timid",
    "activo": "Hasty",
    "serio": "Serious",
    "alegre": "Jolly",
    "ingenuo": "Naive",
    "modesto": "Modest",
    "afable": "Mild",
    "quedo": "Quiet",
    "tímido": "Bashful",
    "timido": "Bashful",
    "alocado": "Rash",
    "sereno": "Calm",
    "amable": "Gentle",
    "grosero": "Sassy",
    "cauto": "Careful",
    "raro": "Quirky",
}

_STATS_ALIAS: dict[str, str] = {
    "hp": "hp",
    "ps": "hp",
    "atk": "atk",
    "ataque": "atk",
    "def": "def",
    "defensa": "def",
    "spa": "spa",
    "sp.atk": "spa",
    "spatk": "spa",
    "atk.esp": "spa",
    "atkesp": "spa",
    "spd": "spd",
    "sp.def": "spd",
    "spdef": "spd",
    "def.esp": "spd",
    "defesp": "spd",
    "spe": "spe",
    "vel": "spe",
    "velocidad": "spe",
}

_REPARTO_RE = re.compile(r"(\d+)\s*([a-zA-Z.]+)")


def _normalizar_naturaleza(texto: str) -> str | None:
    """Devuelve el nombre inglés de la naturaleza (o None si no se reconoce)."""
    clave = texto.strip().lower()
    if not clave:
        return None
    for nombre in calculos.NATURAS:
        if nombre.lower() == clave:
            return nombre
    return _NATURAS_ES.get(clave)


def _spread_popular(ficha: dict) -> dict[str, int] | None:
    """Devuelve el spread más usado de la ficha (o None si no hay datos).

    `meta.ficha()` expone `spreads` como lista de (dict_stats, pct).
    """
    candidatos = ficha.get("spreads")
    if isinstance(candidatos, list) and candidatos:
        primero = candidatos[0]
        if isinstance(primero, (list, tuple)) and primero:
            primero = primero[0]
        if isinstance(primero, dict):
            return {k: int(v) for k, v in primero.items() if k in _STATS_ORDEN}
    return None


def _parsear_inversion(texto: str) -> dict[str, int]:
    """Parsea '32 spe 32 atk 2 hp' a dict {stat: valor}.

    Lanza ValueError si hay tokens inválidos o stats desconocidos.
    """
    reparto: dict[str, int] = {}
    for valor_txt, stat_txt in _REPARTO_RE.findall(texto):
        stat = _STATS_ALIAS.get(stat_txt.lower())
        if stat is None:
            raise ValueError(f"Stat desconocido: '{stat_txt}'.")
        reparto[stat] = reparto.get(stat, 0) + int(valor_txt)
    return reparto


_STATS_ORDEN = ("hp", "atk", "def", "spa", "spd", "spe")
_STATS_ETIQUETA = {
    "hp": "HP",
    "atk": "Atk",
    "def": "Def",
    "spa": "SpA",
    "spd": "SpD",
    "spe": "Spe",
}
_NATURAS_ES_INV: dict[str, str] = {
    "Hardy": "Fuerte",
    "Lonely": "Solitario",
    "Brave": "Valiente",
    "Adamant": "Audaz",
    "Naughty": "Pícaro",
    "Bold": "Osado",
    "Docile": "Dócil",
    "Relaxed": "Plácido",
    "Impish": "Agresivo",
    "Lax": "Descuidado",
    "Timid": "Miedoso",
    "Hasty": "Activo",
    "Serious": "Serio",
    "Jolly": "Alegre",
    "Naive": "Ingenuo",
    "Modest": "Modesto",
    "Mild": "Afable",
    "Quiet": "Quedo",
    "Bashful": "Tímido",
    "Rash": "Alocado",
    "Calm": "Sereno",
    "Gentle": "Amable",
    "Sassy": "Grosero",
    "Careful": "Cauto",
    "Quirky": "Raro",
}


def _descripcion_naturaleza(nat: str) -> str:
    """Devuelve '+Atk -SpA' o 'Neutra' para una naturaleza."""
    efecto = calculos.NATURAS.get(nat)
    if efecto is None:
        return "Neutra"
    sube, baja = efecto
    return f"+{_STATS_ETIQUETA[sube]} -{_STATS_ETIQUETA[baja]}"


def _etiqueta_naturaleza(nat: str) -> str:
    """Etiqueta del desplegable: 'Audaz (Adamant) +Atk -SpA'."""
    es = _NATURAS_ES_INV.get(nat, nat)
    return f"{es} ({nat}) {_descripcion_naturaleza(nat)}"


def _tabla_calc(
    base_stats: dict[str, int],
    reparto: dict[str, int],
    finales: dict[str, int],
    nat: str,
    es_champions: bool,
    nivel: int,
    iv: int,
) -> str:
    """Tabla de stats en bloque de código (≤28 chars por línea)."""
    efecto = calculos.NATURAS.get(nat)
    sube = efecto[0] if efecto else None
    baja = efecto[1] if efecto else None
    col_inv = "SP" if es_champions else "EV"
    encabezado = f"{'Stat':<5}{'Base':>5}{col_inv:>5}{'IV':>4}{'Fin':>6}"
    lineas = [encabezado, "-" * len(encabezado)]
    for k in _STATS_ORDEN:
        base = int(base_stats.get(k, 0) or 0)
        inv = int(reparto.get(k, 0))
        fin = int(finales.get(k, 0) or 0)
        marca = "+" if k == sube else ("-" if k == baja else " ")
        etiqueta = f"{_STATS_ETIQUETA[k]}{marca}"
        lineas.append(
            f"{etiqueta:<5}{base:>5}{inv:>5}{iv:>4}{fin:>6}"
        )
    return "```\n" + "\n".join(lineas) + "\n```"


def _calcular_finales(
    nombre: str,
    base_stats: dict[str, int],
    reparto: dict[str, int],
    nat: str,
    es_champions: bool,
    nivel: int,
    iv: int,
) -> dict[str, int]:
    """Calcula los stats finales usando calculos.py."""
    finales: dict[str, int] = {}
    for k in _STATS_ORDEN:
        base = int(base_stats.get(k, 0) or 0)
        inv = int(reparto.get(k, 0))
        if es_champions:
            finales[k] = calculos.stat_champions(base, k, inv, nat, nombre=nombre)
        else:
            finales[k] = calculos.stat_clasico(
                base, k, nivel, nat, ev=inv, iv=iv, nombre=nombre
            )
    return finales


class NivelIVModal(discord.ui.Modal, title="Nivel e IV"):
    """Modal pequeño para editar nivel e IV (solo modo clásico)."""

    nivel: discord.ui.TextInput = discord.ui.TextInput(
        label="Nivel (1-100)", placeholder="50", required=True
    )
    iv: discord.ui.TextInput = discord.ui.TextInput(
        label="IV (0-31)", placeholder="31", required=True
    )

    def __init__(self, view: "CalcView") -> None:
        super().__init__()
        self.view_ref = view
        self.nivel.default = str(view.nivel)
        self.iv.default = str(view.iv)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.view_ref.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return
        try:
            nivel = int(self.nivel.value)
            iv = int(self.iv.value)
        except ValueError:
            await interaction.response.send_message(
                "Nivel e IV deben ser números enteros.", ephemeral=True
            )
            return
        if not 1 <= nivel <= 100:
            await interaction.response.send_message(
                "El nivel debe estar entre 1 y 100.", ephemeral=True
            )
            return
        if not 0 <= iv <= 31:
            await interaction.response.send_message(
                "El IV debe estar entre 0 y 31.", ephemeral=True
            )
            return
        self.view_ref.nivel = nivel
        self.view_ref.iv = iv
        await self.view_ref.refresh(interaction)


class CalcView(discord.ui.View):
    """Calculadora interactiva de stats estilo Showdown."""

    def __init__(
        self,
        ficha: dict,
        author_id: int,
        ficha_view: "FichaView",
        spread_popular: dict[str, int] | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.ficha = ficha
        self.author_id = author_id
        self.ficha_view = ficha_view
        self.nombre = ficha["nombre"]
        self.es_champions = True
        self.nat = "Hardy"
        self.nivel = 50
        self.iv = 31
        self.reparto: dict[str, int] = {k: 0 for k in _STATS_ORDEN}
        self.stat_sel = "hp"
        self.spread_popular = spread_popular
        self._construir()

    @property
    def _tope_stat(self) -> int:
        return calculos.MAX_SP_STAT if self.es_champions else calculos.MAX_EV_STAT

    @property
    def _tope_total(self) -> int:
        return calculos.MAX_SP_TOTAL if self.es_champions else calculos.MAX_EV_TOTAL

    @property
    def _paso(self) -> int:
        return 1 if self.es_champions else 4

    @property
    def _paso_grande(self) -> int:
        return 8 if self.es_champions else 32

    def _total_usado(self) -> int:
        return sum(self.reparto.values())

    def _base_stats(self) -> dict[str, int] | None:
        entrada = datos.datos_pokemon(self.nombre)
        base = entrada.get("baseStats") if entrada else None
        return base if isinstance(base, dict) and base else None

    def _construir(self) -> None:
        self.clear_items()
        opciones_nat = [
            discord.SelectOption(
                label=_etiqueta_naturaleza(nat),
                value=nat,
                default=(nat == self.nat),
            )
            for nat in calculos.NATURAS
        ]
        self.sel_nat = discord.ui.Select(
            placeholder="Naturaleza…",
            options=opciones_nat,
            row=0,
        )
        self.sel_nat.callback = self._on_nat
        self.add_item(self.sel_nat)

        opciones_stat = [
            discord.SelectOption(
                label=_STATS_ETIQUETA[k],
                value=k,
                default=(k == self.stat_sel),
            )
            for k in _STATS_ORDEN
        ]
        self.sel_stat = discord.ui.Select(
            placeholder="Stat a editar…",
            options=opciones_stat,
            row=1,
        )
        self.sel_stat.callback = self._on_stat
        self.add_item(self.sel_stat)

        self.btn_menos_grande = discord.ui.Button(
            label=f"-{self._paso_grande}", style=discord.ButtonStyle.danger, row=2
        )
        self.btn_menos_grande.callback = lambda i: self._ajustar(i, -self._paso_grande)
        self.btn_menos = discord.ui.Button(
            label=f"-{self._paso}", style=discord.ButtonStyle.danger, row=2
        )
        self.btn_menos.callback = lambda i: self._ajustar(i, -self._paso)
        self.btn_mas = discord.ui.Button(
            label=f"+{self._paso}", style=discord.ButtonStyle.success, row=2
        )
        self.btn_mas.callback = lambda i: self._ajustar(i, self._paso)
        self.btn_mas_grande = discord.ui.Button(
            label=f"+{self._paso_grande}", style=discord.ButtonStyle.success, row=2
        )
        self.btn_mas_grande.callback = lambda i: self._ajustar(i, self._paso_grande)
        self.btn_max = discord.ui.Button(
            label="Máx", style=discord.ButtonStyle.primary, row=2
        )
        self.btn_max.callback = self._on_max
        for b in (
            self.btn_menos_grande,
            self.btn_menos,
            self.btn_mas,
            self.btn_mas_grande,
            self.btn_max,
        ):
            self.add_item(b)

        self.btn_reset = discord.ui.Button(
            label="Reset", style=discord.ButtonStyle.secondary, row=3
        )
        self.btn_reset.callback = self._on_reset
        self.btn_modo = discord.ui.Button(
            label=f"Modo: {'Champions' if self.es_champions else 'Clásico'}",
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        self.btn_modo.callback = self._on_modo
        self.btn_nivel = discord.ui.Button(
            label="Nivel / IV",
            style=discord.ButtonStyle.secondary,
            row=3,
            disabled=self.es_champions,
        )
        self.btn_nivel.callback = self._on_nivel
        self.btn_volver = discord.ui.Button(
            label="Volver a ficha", style=discord.ButtonStyle.secondary, row=3
        )
        self.btn_volver.callback = self._on_volver
        for b in (self.btn_reset, self.btn_modo, self.btn_nivel, self.btn_volver):
            self.add_item(b)

        if self.spread_popular:
            self.btn_popular = discord.ui.Button(
                label="Usar spread popular",
                style=discord.ButtonStyle.primary,
                row=4,
            )
            self.btn_popular.callback = self._on_popular
            self.add_item(self.btn_popular)

        self._actualizar_disabled()

    def _actualizar_disabled(self) -> None:
        actual = self.reparto.get(self.stat_sel, 0)
        total = self._total_usado()
        tope_stat = self._tope_stat
        tope_total = self._tope_total
        self.btn_menos_grande.disabled = actual <= 0
        self.btn_menos.disabled = actual <= 0
        self.btn_mas.disabled = (
            actual + self._paso > tope_stat or total + self._paso > tope_total
        )
        self.btn_mas_grande.disabled = (
            actual + self._paso_grande > tope_stat
            or total + self._paso_grande > tope_total
        )
        self.btn_max.disabled = actual >= tope_stat or total >= tope_total

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar estos botones.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Button, discord.ui.Select)):
                child.disabled = True

    def _embed(self) -> discord.Embed:
        base_stats = self._base_stats()
        entrada = datos.datos_pokemon(self.nombre)
        tipos = entrada.get("types") if entrada else None
        tipos_txt = (
            " / ".join(str(t) for t in tipos)
            if isinstance(tipos, list) and tipos
            else "—"
        )
        modo_txt = "Champions" if self.es_champions else "Clásico"
        nat_txt = _NATURAS_ES_INV.get(self.nat, self.nat)
        embed = discord.Embed(
            title=f"{self.nombre} · {tipos_txt} · {modo_txt} · {nat_txt}",
            color=0x3B4CCA,
        )
        embed.set_thumbnail(url=datos.sprite_url(self.nombre))
        if base_stats is None:
            embed.description = "No hay stats base para este Pokémon."
            return embed
        finales = _calcular_finales(
            self.nombre,
            base_stats,
            self.reparto,
            self.nat,
            self.es_champions,
            self.nivel,
            self.iv,
        )
        tabla = _tabla_calc(
            base_stats,
            self.reparto,
            finales,
            self.nat,
            self.es_champions,
            self.nivel,
            self.iv,
        )
        usado = self._total_usado()
        etiqueta_inv = "SP" if self.es_champions else "EV"
        restante = self._tope_total - usado
        pie = f"{etiqueta_inv}: {usado}/{self._tope_total} (restante {restante})"
        if not self.es_champions:
            pie += f" · Nivel {self.nivel} · IV {self.iv}"
        else:
            pie += " · Nivel 50 · IV 31"
        embed.description = f"{tabla}\n{pie}"
        return embed

    async def refresh(self, interaction: discord.Interaction) -> None:
        self._actualizar_disabled()
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )

    async def _on_nat(self, interaction: discord.Interaction) -> None:
        self.nat = self.sel_nat.values[0]
        self._construir()
        await self.refresh(interaction)

    async def _on_stat(self, interaction: discord.Interaction) -> None:
        self.stat_sel = self.sel_stat.values[0]
        self._construir()
        await self.refresh(interaction)

    async def _ajustar(self, interaction: discord.Interaction, delta: int) -> None:
        actual = self.reparto.get(self.stat_sel, 0)
        nuevo = actual + delta
        if nuevo < 0:
            nuevo = 0
        if nuevo > self._tope_stat:
            await interaction.response.send_message(
                f"El máximo por stat es {self._tope_stat}.", ephemeral=True
            )
            return
        total_otros = self._total_usado() - actual
        if total_otros + nuevo > self._tope_total:
            await interaction.response.send_message(
                f"El total no puede superar {self._tope_total}.", ephemeral=True
            )
            return
        self.reparto[self.stat_sel] = nuevo
        self._construir()
        await self.refresh(interaction)

    async def _on_max(self, interaction: discord.Interaction) -> None:
        actual = self.reparto.get(self.stat_sel, 0)
        total_otros = self._total_usado() - actual
        disponible = min(self._tope_stat, self._tope_total - total_otros)
        if disponible <= actual:
            await interaction.response.send_message(
                "No queda margen para subir este stat.", ephemeral=True
            )
            return
        self.reparto[self.stat_sel] = disponible
        self._construir()
        await self.refresh(interaction)

    async def _on_reset(self, interaction: discord.Interaction) -> None:
        self.reparto = {k: 0 for k in _STATS_ORDEN}
        self._construir()
        await self.refresh(interaction)

    async def _on_modo(self, interaction: discord.Interaction) -> None:
        self.es_champions = not self.es_champions
        self.reparto = {k: 0 for k in _STATS_ORDEN}
        if self.es_champions:
            self.nivel = 50
            self.iv = 31
        self._construir()
        await self.refresh(interaction)

    async def _on_nivel(self, interaction: discord.Interaction) -> None:
        if self.es_champions:
            await interaction.response.send_message(
                "El nivel y el IV son fijos en modo Champions.", ephemeral=True
            )
            return
        await interaction.response.send_modal(NivelIVModal(self))

    async def _on_volver(self, interaction: discord.Interaction) -> None:
        embed = embed_ficha(self.ficha, self.ficha_view.pagina)
        await interaction.response.edit_message(
            embed=embed, attachments=[], view=self.ficha_view
        )

    async def _on_popular(self, interaction: discord.Interaction) -> None:
        if not self.spread_popular:
            await interaction.response.send_message(
                "No hay spread popular disponible.", ephemeral=True
            )
            return
        self.reparto = {k: 0 for k in _STATS_ORDEN}
        for k, v in self.spread_popular.items():
            if k in self.reparto:
                self.reparto[k] = int(v)
        self._construir()
        await self.refresh(interaction)


class FichaView(discord.ui.View):
    """Vista única de /ficha: Ficha, Stats, Calcular y paginación de movs."""

    def __init__(
        self,
        ficha: dict,
        author_id: int,
        pagina: int = 0,
    ) -> None:
        super().__init__(timeout=180)
        self.ficha = ficha
        self.author_id = author_id
        self.pagina = pagina
        self.total_paginas = max(
            1,
            (len(ficha.get("movimientos") or []) + _MOVES_POR_PAGINA - 1)
            // _MOVES_POR_PAGINA,
        )
        self._actualizar_botones()

    def _actualizar_botones(self) -> None:
        self.prev.disabled = self.pagina <= 0
        self.next.disabled = self.pagina >= self.total_paginas - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar estos botones.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(
        label="📋 Ficha", style=discord.ButtonStyle.primary, row=0
    )
    async def btn_ficha(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        embed = embed_ficha(self.ficha, self.pagina)
        await interaction.response.edit_message(
            embed=embed, attachments=[], view=self
        )

    @discord.ui.button(
        label="📊 Stats", style=discord.ButtonStyle.secondary, row=0
    )
    async def btn_stats(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        nombre = self.ficha["nombre"]
        entrada = datos.datos_pokemon(nombre)
        base = entrada.get("baseStats") if entrada else None
        if not isinstance(base, dict) or not base:
            await interaction.response.send_message(
                "No hay stats base para este Pokémon.", ephemeral=True
            )
            return
        embed = discord.Embed(
            title=f"Stats base: {nombre}",
            color=discord.Color(datos.color_por_tipo(
                str(entrada["types"][0]) if entrada.get("types") else None
            )),
        )
        embed.set_image(url="attachment://stats.png")
        archivo = _archivo_stats(nombre)
        await interaction.response.edit_message(
            embed=embed, attachments=[archivo] if archivo else [], view=self
        )

    @discord.ui.button(
        label="🧮 Calcular", style=discord.ButtonStyle.success, row=0
    )
    async def btn_calcular(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        spread = _spread_popular(self.ficha)
        view = CalcView(self.ficha, self.author_id, self, spread_popular=spread)
        await interaction.response.edit_message(
            embed=view._embed(), attachments=[], view=view
        )

    @discord.ui.button(
        label="◀", style=discord.ButtonStyle.secondary, row=1
    )
    async def prev(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina > 0:
            self.pagina -= 1
        self._actualizar_botones()
        await interaction.response.edit_message(
            embed=embed_ficha(self.ficha, self.pagina),
            attachments=[],
            view=self,
        )

    @discord.ui.button(
        label="▶", style=discord.ButtonStyle.secondary, row=1
    )
    async def next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina < self.total_paginas - 1:
            self.pagina += 1
        self._actualizar_botones()
        await interaction.response.edit_message(
            embed=embed_ficha(self.ficha, self.pagina),
            attachments=[],
            view=self,
        )


class Ficha(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="ficha",
        description="Muestra el top de uso de un Pokémon (Smogon)",
    )
    @app_commands.describe(pokemon="Nombre del Pokémon (ej. Great Tusk)")
    async def ficha(
        self, interaction: discord.Interaction, pokemon: str
    ) -> None:
        await interaction.response.defer()
        try:
            ficha_datos = meta.ficha(pokemon)
            if ficha_datos is None:
                embed_respaldo = embed_ficha_sin_uso(pokemon)
                if embed_respaldo is not None:
                    archivo = _archivo_stats(pokemon)
                    await interaction.followup.send(
                        embed=embed_respaldo, file=archivo
                    )
                    return
                diag = meta.diagnostico()
                if not diag.get("ok"):
                    mensaje = (
                        "No hay datos de Smogon cargados (`meta.json` ausente "
                        "o ilegible). Ejecuta la actualización de meta primero."
                    )
                else:
                    mensaje = (
                        f"No hay datos de uso para **{pokemon}** en este "
                        "formato/rating. Puede ser un Pokémon poco usado o no "
                        "legal en esta regulación. Prueba con el nombre en "
                        "inglés de Showdown (ej. `Urshifu-Rapid-Strike`)."
                    )
                await interaction.followup.send(mensaje, ephemeral=True)
                return

            embed = embed_ficha(ficha_datos)
            view = FichaView(ficha_datos, interaction.user.id)
            await interaction.followup.send(embed=embed, view=view)
        except Exception as exc:
            logger.exception("Error en /ficha: %s", exc)
            await interaction.followup.send(
                "Ocurrió un error al consultar la ficha.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ficha(bot))
