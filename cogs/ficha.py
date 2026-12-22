"""Cog con el comando /ficha para consultar estadísticas de Smogon."""
from __future__ import annotations

import asyncio
import logging
import re
import time

import discord
import requests
from discord import app_commands
from discord.ext import commands

import showdown.calculos as calculos
import showdown.datos as datos
import showdown.equipos as equipos
import graficas
import meta

logger = logging.getLogger(__name__)

_POKEPAST_URL = "https://pokepast.es/create"
_POKEPAST_TIMEOUT = 15
_POKEPAST_USER_AGENT = "PokemonDiscordBot/1.0 (+https://pokepast.es)"
_POKEPAST_COOLDOWN_SECONDS = 30
_pokepast_cooldowns: dict[int, float] = {}


def _pokepast_cooldown_restante(user_id: int) -> int:
    """Devuelve los segundos restantes de cooldown para publicar en pokepast.es."""
    ahora = time.monotonic()
    ultimo = _pokepast_cooldowns.get(user_id)
    if ultimo is None:
        return 0
    restante = _POKEPAST_COOLDOWN_SECONDS - (ahora - ultimo)
    return int(restante) if restante > 0 else 0


def _marcar_pokepast_cooldown(user_id: int) -> None:
    """Registra el uso de publicación en pokepast.es para el usuario."""
    _pokepast_cooldowns[user_id] = time.monotonic()


def _publicar_pokepast_sync(texto: str, titulo: str) -> str:
    """Publica un paste en pokepast.es (bloqueante).

    Hace POST a /create sin seguir redirecciones y devuelve la URL de la
    cabecera Location (redirección 303). Lanza excepción si falla.
    """
    resp = requests.post(
        _POKEPAST_URL,
        data={
            "paste": texto,
            "title": titulo,
            "author": "",
            "notes": "",
        },
        headers={"User-Agent": _POKEPAST_USER_AGENT},
        timeout=_POKEPAST_TIMEOUT,
        allow_redirects=False,
    )
    if resp.status_code not in (301, 302, 303, 307, 308):
        raise RuntimeError(
            f"Respuesta inesperada de pokepast.es: HTTP {resp.status_code}"
        )
    location = resp.headers.get("Location")
    if not location:
        raise RuntimeError("pokepast.es no devolvió la URL del paste.")
    if location.startswith("/"):
        location = "https://pokepast.es" + location
    return location


async def publicar_pokepast(texto: str, titulo: str) -> str:
    """Publica un paste en pokepast.es en un hilo aparte."""
    return await asyncio.to_thread(_publicar_pokepast_sync, texto, titulo)


class ExportView(discord.ui.View):
    """Vista con el texto exportado y botones para publicar o cerrar."""

    def __init__(
        self,
        texto: str,
        titulo: str,
        author_id: int,
    ) -> None:
        super().__init__(timeout=180)
        self.texto = texto
        self.titulo = titulo
        self.author_id = author_id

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
        label="Publicar en pokepast.es",
        style=discord.ButtonStyle.primary,
        row=0,
    )
    async def btn_publicar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        restante = _pokepast_cooldown_restante(self.author_id)
        if restante > 0:
            await interaction.response.send_message(
                f"Espera {restante} s antes de volver a publicar.",
                ephemeral=True,
            )
            return
        confirm = discord.ui.View(timeout=60)
        btn_si = discord.ui.Button(
            label="Sí, publicar", style=discord.ButtonStyle.danger
        )
        btn_no = discord.ui.Button(
            label="Cancelar", style=discord.ButtonStyle.secondary
        )
        confirm.add_item(btn_si)
        confirm.add_item(btn_no)

        async def _on_si(inter: discord.Interaction) -> None:
            if inter.user.id != self.author_id:
                await inter.response.send_message(
                    "Solo quien invocó el comando puede usar este botón.",
                    ephemeral=True,
                )
                return
            _marcar_pokepast_cooldown(self.author_id)
            await inter.response.defer(ephemeral=True)
            try:
                url = await publicar_pokepast(self.texto, self.titulo)
            except Exception:
                logger.exception("Error publicando en pokepast.es")
                await inter.followup.send(
                    "No se pudo publicar en pokepast.es. El texto sigue "
                    "disponible arriba para copiar.",
                    ephemeral=True,
                )
                return
            await inter.followup.send(
                f"Paste publicado: {url}", ephemeral=True
            )

        async def _on_no(inter: discord.Interaction) -> None:
            if inter.user.id != self.author_id:
                await inter.response.send_message(
                    "Solo quien invocó el comando puede usar este botón.",
                    ephemeral=True,
                )
                return
            await inter.response.edit_message(
                content="Publicación cancelada.", view=None
            )

        btn_si.callback = _on_si
        btn_no.callback = _on_no
        await interaction.response.send_message(
            "⚠️ Cualquiera con el enlace podrá ver el paste. ¿Publicar?",
            view=confirm,
            ephemeral=True,
        )

    @discord.ui.button(
        label="Cerrar", style=discord.ButtonStyle.secondary, row=0
    )
    async def btn_cerrar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await interaction.response.edit_message(
            content="Exportación cerrada.", view=None
        )


async def enviar_export(
    interaction: discord.Interaction,
    texto: str,
    titulo: str,
    author_id: int,
) -> None:
    """Envía el texto exportado como mensaje ephemeral (o archivo si es largo)."""
    view = ExportView(texto, titulo, author_id)
    bloque = f"```\n{texto}\n```"
    if len(bloque) <= 2000:
        await interaction.response.send_message(
            bloque, view=view, ephemeral=True
        )
        return
    archivo = discord.File(
        fp=__import__("io").BytesIO(texto.encode("utf-8")),
        filename="equipo.txt",
    )
    await interaction.response.send_message(
        "El paste es demasiado largo para un mensaje; se envía como archivo.",
        file=archivo,
        view=view,
        ephemeral=True,
    )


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


def _normalizar_busqueda(texto: str) -> str:
    """Normaliza un texto para búsqueda aproximada (minúsculas, sin guiones)."""
    return datos.toid(texto)


def resolver_pokemon(texto: str) -> list[str]:
    """Devuelve hasta 3 nombres canónicos de Pokémon que coincidan con el texto.

    Busca en meta.json y en pokedex.json (nombres de Showdown), aceptando
    mayúsculas, espacios y guiones distintos. Ordena por confianza.
    """
    import difflib

    consulta = _normalizar_busqueda(texto)
    if not consulta:
        return []
    candidatos: dict[str, str] = {}
    # Nombres del meta (los más usados primero).
    try:
        meta_data = meta.cargar_meta() if hasattr(meta, "cargar_meta") else None
    except Exception:
        meta_data = None
    if isinstance(meta_data, dict):
        for nombre in meta_data.keys():
            if isinstance(nombre, str) and nombre:
                candidatos[_normalizar_busqueda(nombre)] = nombre
    # Nombres del pokedex.
    for pid, entrada in datos.pokedex.items():
        if not isinstance(entrada, dict):
            continue
        nombre = entrada.get("name")
        if isinstance(nombre, str) and nombre:
            candidatos.setdefault(_normalizar_busqueda(nombre), nombre)
    if not candidatos:
        return []
    # Coincidencia exacta primero.
    if consulta in candidatos:
        return [candidatos[consulta]]
    # Búsqueda aproximada.
    claves = list(candidatos.keys())
    matches = difflib.get_close_matches(consulta, claves, n=3, cutoff=0.75)
    return [candidatos[c] for c in matches]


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


class NombreEquipoModal(discord.ui.Modal, title="Crear equipo nuevo"):
    """Modal para pedir el nombre de un equipo nuevo."""

    nombre: discord.ui.TextInput = discord.ui.TextInput(
        label="Nombre del equipo", placeholder="Mi equipo", required=True
    )

    def __init__(self, view: "CalcView") -> None:
        super().__init__()
        self.view_ref = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.view_ref.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return
        nombre = self.nombre.value.strip()
        if not nombre:
            await interaction.response.send_message(
                "El nombre no puede estar vacío.", ephemeral=True
            )
            return
        await self.view_ref.guardar_en_equipo(interaction, nombre)


class ItemOtroModal(discord.ui.Modal, title="Escribir item"):
    """Modal para escribir un item con búsqueda aproximada."""

    item: discord.ui.TextInput = discord.ui.TextInput(
        label="Item", placeholder="Leftovers", required=True
    )

    def __init__(self, editor: "EditorSetView") -> None:
        super().__init__()
        self.editor = editor

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.editor.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return
        texto = self.item.value.strip()
        if not texto:
            await interaction.response.send_message(
                "El item no puede estar vacío.", ephemeral=True
            )
            return
        import difflib

        clave = datos.toid(texto)
        candidatos = difflib.get_close_matches(
            clave, list(datos.ITEMS_N.keys()), n=1, cutoff=0.6
        )
        self.editor.item_editado = candidatos[0] if candidatos else texto
        self.editor.marcar_cambio()
        self.editor._construir()
        await interaction.response.edit_message(
            embed=self.editor._embed(), attachments=[], view=self.editor
        )


class MovimientoOtroModal(discord.ui.Modal, title="Escribir movimiento"):
    """Modal para escribir un movimiento con búsqueda aproximada."""

    mov: discord.ui.TextInput = discord.ui.TextInput(
        label="Movimiento", placeholder="Earthquake", required=True
    )

    def __init__(self, editor: "EditorSetView") -> None:
        super().__init__()
        self.editor = editor

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.editor.author_id:
            await interaction.response.send_message(
                "Solo quien invocó el comando puede usar este botón.",
                ephemeral=True,
            )
            return
        texto = self.mov.value.strip()
        if not texto:
            await interaction.response.send_message(
                "El movimiento no puede estar vacío.", ephemeral=True
            )
            return
        mov_id = datos.buscar_movimiento(texto)
        if mov_id is None:
            await interaction.response.send_message(
                f"No conozco el movimiento **{texto}**.", ephemeral=True
            )
            return
        entrada = datos.moves.get(mov_id)
        nombre_oficial = (
            str(entrada.get("name")) if isinstance(entrada, dict) else mov_id
        )
        aviso = ""
        aprende = datos.aprende_movimiento(self.editor.nombre, mov_id)
        if aprende is False:
            aviso = f" Aviso: **{nombre_oficial}** no lo aprende {self.editor.nombre}."
        movs = list(self.editor.movimientos_editados)
        reemplazado = ""
        if len(movs) < 4:
            movs.append(nombre_oficial)
        else:
            reemplazado = movs[-1]
            movs[-1] = nombre_oficial
        self.editor.movimientos_editados = movs[:4]
        self.editor.marcar_cambio()
        self.editor._construir()
        await interaction.response.edit_message(
            embed=self.editor._embed(), attachments=[], view=self.editor
        )
        if reemplazado:
            await interaction.followup.send(
                f"**{nombre_oficial}** reemplazó a **{reemplazado}**.{aviso}",
                ephemeral=True,
            )
        elif aviso:
            await interaction.followup.send(aviso.strip(), ephemeral=True)


class EditorSetView(discord.ui.View):
    """Editor de set rediseñado: item, habilidad, movimientos y acciones.

    Trabaja sobre un borrador (copia). Nada se guarda hasta pulsar
    "Guardar en equipo". Si expira el timeout, se descartan los cambios.
    """

    def __init__(
        self,
        calc: "CalcView",
        origen: str = "calc",
        equipo_nombre: str | None = None,
        slot_index: int | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.calc = calc
        self.author_id = calc.author_id
        self.nombre = calc.nombre
        self.origen = origen
        self.equipo_nombre = equipo_nombre
        self.slot_index = slot_index
        self.item_editado = calc.item_editado
        self.habilidad_editada = calc.habilidad_editada
        self.movimientos_editados = list(calc.movimientos_editados)
        self._cambios = False
        self._construir()

    def marcar_cambio(self) -> None:
        self._cambios = True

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

    def _opciones_item(self) -> list[discord.SelectOption]:
        populares = meta.items_populares(self.nombre, 24)
        opciones: list[discord.SelectOption] = []
        vistos: set[str] = set()
        for nombre, pct in populares:
            clave = datos.toid(nombre)
            if clave in vistos:
                continue
            vistos.add(clave)
            opciones.append(
                discord.SelectOption(
                    label=datos.nombre_item(nombre)[:100],
                    value=nombre,
                    description=f"{round(pct)}% de uso",
                    default=(nombre == self.item_editado),
                )
            )
        if self.item_editado and datos.toid(self.item_editado) not in vistos:
            opciones.append(
                discord.SelectOption(
                    label=datos.nombre_item(self.item_editado)[:100],
                    value=self.item_editado,
                    description="Item actual",
                    default=True,
                )
            )
        opciones = opciones[:24]
        opciones.append(
            discord.SelectOption(
                label="Otro item…",
                value="__otro__",
                description="Escribir un item manualmente",
            )
        )
        return opciones

    def _opciones_habilidad(self) -> list[discord.SelectOption]:
        habs_pk = datos.habilidades_pokemon(self.nombre)
        populares = dict(
            (datos.toid(n), pct)
            for n, pct in meta.habilidades_populares(self.nombre, 25)
        )
        opciones: list[discord.SelectOption] = []
        vistos: set[str] = set()
        for h in habs_pk:
            clave = datos.toid(h)
            if clave in vistos:
                continue
            vistos.add(clave)
            pct = populares.get(clave)
            desc = f"{round(pct)}% de uso" if pct is not None else None
            opciones.append(
                discord.SelectOption(
                    label=h[:100],
                    value=h,
                    description=desc,
                    default=(h == self.habilidad_editada),
                )
            )
        if self.habilidad_editada and datos.toid(self.habilidad_editada) not in vistos:
            opciones.append(
                discord.SelectOption(
                    label=self.habilidad_editada[:100],
                    value=self.habilidad_editada,
                    description="Habilidad actual",
                    default=True,
                )
            )
        return opciones[:25]

    def _opciones_movimiento(self) -> list[discord.SelectOption]:
        populares = meta.movimientos_populares(self.nombre, 25)
        pct_por_id = {datos.toid(n): pct for n, pct in populares}
        opciones: list[discord.SelectOption] = []
        vistos: set[str] = set()
        for mov in self.movimientos_editados:
            clave = datos.toid(mov)
            if clave in vistos:
                continue
            vistos.add(clave)
            entrada = datos.moves.get(clave)
            if isinstance(entrada, dict):
                oficial = str(entrada.get("name") or mov)
                tipo = str(entrada.get("type", "—"))
                cat = _categoria_corta(str(entrada.get("category", "")))
                bp = entrada.get("basePower")
                pot = str(int(bp)) if isinstance(bp, (int, float)) and bp > 0 else "—"
            else:
                oficial, tipo, cat, pot = mov, "—", "—", "—"
            pct = pct_por_id.get(clave)
            desc = f"{tipo} · {cat} · {pot}"
            if pct is not None:
                desc += f" · {round(pct)}%"
            opciones.append(
                discord.SelectOption(
                    label=oficial[:100],
                    value=oficial,
                    description=desc[:100],
                    default=True,
                )
            )
        for nombre, pct in populares:
            clave = datos.toid(nombre)
            if clave in vistos:
                continue
            vistos.add(clave)
            entrada = datos.moves.get(clave)
            if isinstance(entrada, dict):
                oficial = str(entrada.get("name") or nombre)
                tipo = str(entrada.get("type", "—"))
                cat = _categoria_corta(str(entrada.get("category", "")))
                bp = entrada.get("basePower")
                pot = str(int(bp)) if isinstance(bp, (int, float)) and bp > 0 else "—"
            else:
                oficial, tipo, cat, pot = nombre, "—", "—", "—"
            opciones.append(
                discord.SelectOption(
                    label=oficial[:100],
                    value=oficial,
                    description=f"{tipo} · {cat} · {pot} · {round(pct)}%"[:100],
                )
            )
            if len(opciones) >= 25:
                break
        if not opciones:
            sugeridos = datos.set_sugerido(self.nombre)
            for mov in sugeridos:
                clave = datos.toid(mov)
                if clave in vistos:
                    continue
                vistos.add(clave)
                entrada = datos.moves.get(clave)
                if isinstance(entrada, dict):
                    oficial = str(entrada.get("name") or mov)
                    tipo = str(entrada.get("type", "—"))
                    cat = _categoria_corta(str(entrada.get("category", "")))
                    bp = entrada.get("basePower")
                    pot = str(int(bp)) if isinstance(bp, (int, float)) and bp > 0 else "—"
                else:
                    oficial, tipo, cat, pot = mov, "—", "—", "—"
                opciones.append(
                    discord.SelectOption(
                        label=oficial[:100],
                        value=oficial,
                        description=f"{tipo} · {cat} · {pot}"[:100],
                    )
                )
        return opciones[:25]

    def _construir(self) -> None:
        self.clear_items()
        opciones_item = self._opciones_item()
        self.sel_item = discord.ui.Select(
            placeholder="Elige un item",
            options=opciones_item,
            row=0,
        )
        self.sel_item.callback = self._on_item
        self.add_item(self.sel_item)

        opciones_hab = self._opciones_habilidad()
        if opciones_hab:
            self.sel_hab = discord.ui.Select(
                placeholder="Elige una habilidad",
                options=opciones_hab,
                row=1,
            )
            self.sel_hab.callback = self._on_hab
            self.add_item(self.sel_hab)

        opciones_mov = self._opciones_movimiento()
        if opciones_mov:
            self.sel_mov = discord.ui.Select(
                placeholder="Elige hasta 4 movimientos",
                options=opciones_mov,
                min_values=0,
                max_values=min(4, len(opciones_mov)),
                row=2,
            )
            self.sel_mov.callback = self._on_movs
            self.add_item(self.sel_mov)

        self.btn_otro_mov = discord.ui.Button(
            label="Otro movimiento…",
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        self.btn_otro_mov.callback = self._on_otro_mov
        self.btn_nat = discord.ui.Button(
            label="Naturaleza/Stats",
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        self.btn_nat.callback = self._on_nat
        self.btn_restaurar = discord.ui.Button(
            label="Restaurar set popular",
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        self.btn_restaurar.callback = self._on_restaurar
        for b in (self.btn_otro_mov, self.btn_nat, self.btn_restaurar):
            self.add_item(b)

        self.btn_guardar = discord.ui.Button(
            label="💾 Guardar en equipo",
            style=discord.ButtonStyle.success,
            row=4,
        )
        self.btn_guardar.callback = self._on_guardar
        self.btn_exportar = discord.ui.Button(
            label="📤 Exportar Pokepaste",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        self.btn_exportar.callback = self._on_exportar
        self.btn_volver = discord.ui.Button(
            label="Volver",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        self.btn_volver.callback = self._on_volver
        for b in (self.btn_guardar, self.btn_exportar, self.btn_volver):
            self.add_item(b)

    def _embed(self) -> discord.Embed:
        entrada = datos.datos_pokemon(self.nombre)
        tipos = entrada.get("types") if entrada else None
        tipos_txt = (
            " / ".join(str(t) for t in tipos)
            if isinstance(tipos, list) and tipos
            else "—"
        )
        tipo_principal = str(tipos[0]) if isinstance(tipos, list) and tipos else None
        embed = discord.Embed(
            title=f"Editando: {self.nombre} · {tipos_txt}",
            color=discord.Color(datos.color_por_tipo(tipo_principal)),
        )
        embed.set_thumbnail(url=datos.sprite_url(self.nombre))
        embed.add_field(
            name="Item",
            value=datos.nombre_item(self.item_editado) if self.item_editado else "—",
            inline=True,
        )
        embed.add_field(
            name="Habilidad",
            value=datos.nombre_habilidad(self.habilidad_editada)
            if self.habilidad_editada
            else "—",
            inline=True,
        )
        nat = self.calc.nat
        embed.add_field(
            name="Naturaleza",
            value=f"{_NATURAS_ES_INV.get(nat, nat)} ({nat})",
            inline=True,
        )
        embed.add_field(
            name="Modo",
            value="Champions" if self.calc.es_champions else "Clásico",
            inline=True,
        )
        if self.movimientos_editados:
            embed.add_field(
                name="Movimientos",
                value=_tabla_movimientos_simples(self.movimientos_editados),
                inline=False,
            )
        else:
            embed.add_field(name="Movimientos", value="—", inline=False)
        base = self.calc._base_stats()
        if base:
            finales = _calcular_finales(
                self.nombre,
                base,
                self.calc.reparto,
                self.calc.nat,
                self.calc.es_champions,
                self.calc.nivel,
                self.calc.iv,
            )
            embed.add_field(
                name="Stats finales",
                value=_tabla_calc(
                    base,
                    self.calc.reparto,
                    finales,
                    self.calc.nat,
                    self.calc.es_champions,
                    self.calc.nivel,
                    self.calc.iv,
                ),
                inline=False,
            )
        pie = "● Cambios sin guardar" if self._cambios else "Sin cambios"
        embed.set_footer(text=pie)
        return embed

    async def _on_item(self, interaction: discord.Interaction) -> None:
        valor = self.sel_item.values[0]
        if valor == "__otro__":
            await interaction.response.send_modal(ItemOtroModal(self))
            return
        self.item_editado = valor
        self.marcar_cambio()
        self._construir()
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )

    async def _on_hab(self, interaction: discord.Interaction) -> None:
        self.habilidad_editada = self.sel_hab.values[0]
        self.marcar_cambio()
        self._construir()
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )

    async def _on_movs(self, interaction: discord.Interaction) -> None:
        self.movimientos_editados = list(self.sel_mov.values)[:4]
        self.marcar_cambio()
        self._construir()
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )

    async def _on_otro_mov(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(MovimientoOtroModal(self))

    async def _on_nat(self, interaction: discord.Interaction) -> None:
        self.calc.habilidad_editada = self.habilidad_editada
        self.calc.item_editado = self.item_editado
        self.calc.movimientos_editados = list(self.movimientos_editados)
        self.calc._construir()
        await interaction.response.edit_message(
            embed=self.calc._embed(), attachments=[], view=self.calc
        )

    async def _on_restaurar(self, interaction: discord.Interaction) -> None:
        defecto = datos.set_default(self.nombre)
        if isinstance(defecto, dict):
            if defecto.get("item"):
                self.item_editado = str(defecto["item"])
            if defecto.get("ability"):
                self.habilidad_editada = str(defecto["ability"])
            if defecto.get("moves"):
                self.movimientos_editados = list(defecto["moves"])[:4]
        self.marcar_cambio()
        self._construir()
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )

    async def _on_guardar(self, interaction: discord.Interaction) -> None:
        set_ = self.calc._set_actual()
        set_["item"] = self.item_editado
        set_["ability"] = self.habilidad_editada
        set_["moves"] = list(self.movimientos_editados)
        if self.origen == "equipo" and self.equipo_nombre is not None:
            try:
                accion, total = await equipos.upsert_set(
                    self.author_id, self.equipo_nombre, set_
                )
            except equipos.LimiteEquiposError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            except equipos.ValidacionError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            except Exception:
                logger.exception("Error guardando set desde editor")
                await interaction.response.send_message(
                    "No se pudo guardar el set.", ephemeral=True
                )
                return
            self._cambios = False
            await interaction.response.send_message(
                f"**{self.nombre}** {accion} en **{self.equipo_nombre}** ({total}/6).",
                ephemeral=True,
            )
            return
        equipos_usuario = await equipos.listar(self.author_id)
        nombres = [e.nombre for e in equipos_usuario]
        view = GuardarEquipoView(self.calc, nombres)
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=view
        )

    async def _on_exportar(self, interaction: discord.Interaction) -> None:
        set_ = self.calc._set_actual()
        set_["item"] = self.item_editado
        set_["ability"] = self.habilidad_editada
        set_["moves"] = list(self.movimientos_editados)
        texto = equipos.exportar_set_pokepaste(set_)
        await enviar_export(interaction, texto, self.nombre, self.author_id)

    async def _on_volver(self, interaction: discord.Interaction) -> None:
        if self.origen == "equipo" and self.equipo_nombre is not None:
            from cogs.equipo import EquipoVerView

            actual = await equipos.obtener(self.author_id, self.equipo_nombre)
            if actual is None:
                await interaction.response.send_message(
                    "El equipo ya no existe.", ephemeral=True
                )
                return
            pagina = self.slot_index if self.slot_index is not None else 0
            view = EquipoVerView(actual, self.author_id, pagina=pagina)
            await interaction.response.edit_message(
                content=None,
                embeds=view.embeds_actuales(),
                attachments=[],
                view=view,
            )
            return
        embed = embed_ficha(self.calc.ficha, self.calc.ficha_view.pagina)
        await interaction.response.edit_message(
            embed=embed, attachments=[], view=self.calc.ficha_view
        )


class GuardarEquipoView(discord.ui.View):
    """Vista para elegir el equipo donde guardar el set."""

    def __init__(self, calc: "CalcView", equipos_usuario: list[str]) -> None:
        super().__init__(timeout=180)
        self.calc = calc
        self.author_id = calc.author_id
        opciones = [
            discord.SelectOption(label=nombre[:100], value=nombre)
            for nombre in equipos_usuario[:25]
        ]
        if opciones:
            self.sel_equipo = discord.ui.Select(
                placeholder="Elige un equipo…", options=opciones, row=0
            )
            self.sel_equipo.callback = self._on_equipo
            self.add_item(self.sel_equipo)
        self.btn_nuevo = discord.ui.Button(
            label="Crear equipo nuevo",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        self.btn_nuevo.callback = self._on_nuevo
        self.btn_cancelar = discord.ui.Button(
            label="Cancelar", style=discord.ButtonStyle.secondary, row=1
        )
        self.btn_cancelar.callback = self._on_cancelar
        self.add_item(self.btn_nuevo)
        self.add_item(self.btn_cancelar)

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

    async def _on_equipo(self, interaction: discord.Interaction) -> None:
        await self.calc.guardar_en_equipo(interaction, self.sel_equipo.values[0])

    async def _on_nuevo(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NombreEquipoModal(self.calc))

    async def _on_cancelar(self, interaction: discord.Interaction) -> None:
        self.calc._construir()
        await interaction.response.edit_message(
            embed=self.calc._embed(), attachments=[], view=self.calc
        )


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
        self.habilidad_editada: str = ""
        self.item_editado: str = ""
        self.movimientos_editados: list[str] = []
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

        self.btn_editar = discord.ui.Button(
            label="✏️ Editar set",
            style=discord.ButtonStyle.secondary,
            row=4,
        )
        self.btn_editar.callback = self._on_editar
        self.btn_guardar = discord.ui.Button(
            label="💾 Guardar en equipo",
            style=discord.ButtonStyle.success,
            row=4,
        )
        self.btn_guardar.callback = self._on_guardar
        self.add_item(self.btn_editar)
        self.add_item(self.btn_guardar)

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

    async def _on_editar(self, interaction: discord.Interaction) -> None:
        if not self.habilidad_editada or not self.item_editado or not self.movimientos_editados:
            defecto = datos.set_default(self.nombre)
            if not self.habilidad_editada:
                self.habilidad_editada = str(defecto.get("ability") or "")
            if not self.item_editado:
                self.item_editado = str(defecto.get("item") or "")
            if not self.movimientos_editados:
                self.movimientos_editados = list(defecto.get("moves") or [])
        view = EditorSetView(self, origen="calc")
        await interaction.response.edit_message(
            embed=view._embed(), attachments=[], view=view
        )

    async def _on_guardar(self, interaction: discord.Interaction) -> None:
        equipos_usuario = await equipos.listar(self.author_id)
        nombres = [e.nombre for e in equipos_usuario]
        view = GuardarEquipoView(self, nombres)
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=view
        )

    def _set_actual(self) -> dict:
        """Construye el dict del set con los valores actuales de la calculadora."""
        return {
            "pokemon": self.nombre,
            "item": self.item_editado,
            "ability": self.habilidad_editada,
            "moves": list(self.movimientos_editados),
            "nature": self.nat,
            "mode": "champions" if self.es_champions else "clasico",
            "level": 50 if self.es_champions else self.nivel,
            "evs": {k: v for k, v in self.reparto.items() if v > 0},
            "ivs": {} if self.es_champions else {"all": self.iv},
        }

    async def guardar_en_equipo(
        self, interaction: discord.Interaction, nombre_equipo: str
    ) -> None:
        """Guarda el set actual en el equipo indicado (crea si no existe)."""
        set_ = self._set_actual()
        existente = await equipos.obtener(self.author_id, nombre_equipo)
        if existente is None:
            try:
                await equipos.guardar(self.author_id, nombre_equipo, [set_])
            except equipos.LimiteEquiposError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            except equipos.ValidacionError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            except Exception:
                logger.exception("Error creando equipo desde calculadora")
                await interaction.response.send_message(
                    "No se pudo guardar el equipo.", ephemeral=True
                )
                return
            await interaction.response.send_message(
                f"Equipo **{nombre_equipo}** creado con **{self.nombre}**.",
                ephemeral=True,
            )
            return
        try:
            accion, total = await equipos.upsert_set(
                self.author_id, nombre_equipo, set_
            )
        except equipos.LimiteEquiposError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except equipos.ValidacionError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        except Exception:
            logger.exception("Error guardando set en equipo")
            await interaction.response.send_message(
                "No se pudo guardar el set.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"**{self.nombre}** {accion} en **{nombre_equipo}** ({total}/6).",
            ephemeral=True,
        )

    async def aplicar_movimientos(
        self, interaction: discord.Interaction, entradas: list[str]
    ) -> None:
        """Resuelve los movimientos escritos y avisa de los que no existen."""
        resueltos: list[str] = []
        avisos: list[str] = []
        for texto in entradas:
            if not texto or not texto.strip():
                continue
            mov_id = datos.buscar_movimiento(texto)
            if mov_id is None:
                avisos.append(f"'{texto}' no existe.")
                continue
            entrada = datos.moves.get(mov_id)
            nombre_oficial = (
                str(entrada.get("name")) if isinstance(entrada, dict) else mov_id
            )
            resueltos.append(nombre_oficial)
            aprende = datos.aprende_movimiento(self.nombre, mov_id)
            if aprende is False:
                avisos.append(f"**{nombre_oficial}** no lo aprende {self.nombre}.")
        self.movimientos_editados = resueltos[:4]
        self._construir()
        mensaje = "Movimientos actualizados."
        if avisos:
            mensaje += " Avisos: " + " ".join(avisos)
        await interaction.response.edit_message(
            embed=self._embed(), attachments=[], view=self
        )
        await interaction.followup.send(mensaje, ephemeral=True)


class MiSetView(discord.ui.View):
    """Vista para mostrar un set guardado del usuario."""

    def __init__(
        self,
        set_: dict,
        nombre_equipo: str,
        author_id: int,
        ficha: dict | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.set_ = set_
        self.nombre_equipo = nombre_equipo
        self.author_id = author_id
        self.ficha = ficha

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
        label="📤 Exportar Pokepaste",
        style=discord.ButtonStyle.secondary,
        row=0,
    )
    async def btn_exportar(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        texto = equipos.exportar_set_pokepaste(self.set_)
        titulo = str(self.set_.get("pokemon") or "Pokémon")
        await enviar_export(interaction, texto, titulo, self.author_id)

    @discord.ui.button(
        label="🧮 Volver a la calculadora",
        style=discord.ButtonStyle.primary,
        row=0,
    )
    async def btn_calc(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        ficha = self.ficha or meta.ficha(str(self.set_.get("pokemon") or ""))
        if ficha is None:
            await interaction.response.send_message(
                "No hay datos de meta para este Pokémon.", ephemeral=True
            )
            return
        view = CalcView(ficha, self.author_id, FichaView(ficha, self.author_id))
        view.nat = str(self.set_.get("nature") or "Hardy")
        view.es_champions = self.set_.get("mode", "champions") == "champions"
        view.nivel = int(self.set_.get("level") or 50)
        ivs = self.set_.get("ivs") or {}
        if isinstance(ivs, dict) and "all" in ivs:
            view.iv = int(ivs["all"])
        evs = self.set_.get("evs") or {}
        if isinstance(evs, dict):
            for k, v in evs.items():
                if k in view.reparto:
                    view.reparto[k] = int(v)
        view.habilidad_editada = str(self.set_.get("ability") or "")
        view.item_editado = str(self.set_.get("item") or "")
        view.movimientos_editados = list(self.set_.get("moves") or [])
        view._construir()
        await interaction.response.edit_message(
            embed=view._embed(), attachments=[], view=view
        )


def embed_mi_set(set_: dict, nombre_equipo: str) -> discord.Embed:
    """Construye el embed de un set guardado con su tabla de stats."""
    nombre = str(set_.get("pokemon") or set_.get("species") or "?")
    entrada = datos.datos_pokemon(nombre)
    tipo_principal = None
    if entrada and isinstance(entrada.get("types"), list) and entrada["types"]:
        tipo_principal = str(entrada["types"][0])
    embed = discord.Embed(
        title=f"Mi set: {nombre}",
        color=discord.Color(datos.color_por_tipo(tipo_principal)),
    )
    embed.set_thumbnail(url=datos.sprite_url(nombre))
    embed.add_field(
        name="Equipo",
        value=nombre_equipo,
        inline=True,
    )
    item = set_.get("item")
    embed.add_field(
        name="Item",
        value=datos.nombre_item(str(item)) if item else "—",
        inline=True,
    )
    hab = set_.get("ability")
    embed.add_field(
        name="Habilidad",
        value=datos.nombre_habilidad(str(hab)) if hab else "—",
        inline=True,
    )
    movs = set_.get("moves") or []
    embed.add_field(
        name="Movimientos",
        value=_tabla_movimientos_simples([str(m) for m in movs]) if movs else "—",
        inline=False,
    )
    nat = str(set_.get("nature") or "Hardy")
    embed.add_field(
        name="Naturaleza",
        value=f"{_NATURAS_ES_INV.get(nat, nat)} ({nat}) {_descripcion_naturaleza(nat)}",
        inline=False,
    )
    base = entrada.get("baseStats") if entrada else None
    if isinstance(base, dict) and base:
        es_champions = set_.get("mode", "champions") == "champions"
        nivel = int(set_.get("level") or 50)
        ivs = set_.get("ivs") or {}
        iv = int(ivs.get("all", 31)) if isinstance(ivs, dict) else 31
        evs = set_.get("evs") or {}
        reparto = {k: int(v) for k, v in evs.items() if k in _STATS_ORDEN} if isinstance(evs, dict) else {}
        finales = _calcular_finales(
            nombre, base, reparto, nat, es_champions, nivel, iv
        )
        embed.add_field(
            name="Stats finales",
            value=_tabla_calc(base, reparto, finales, nat, es_champions, nivel, iv),
            inline=False,
        )
    return embed


class FichaView(discord.ui.View):
    """Vista única de /ficha: Ficha, Stats, Calcular y paginación de movs."""

    def __init__(
        self,
        ficha: dict,
        author_id: int,
        pagina: int = 0,
        tiene_set: bool = False,
    ) -> None:
        super().__init__(timeout=180)
        self.ficha = ficha
        self.author_id = author_id
        self.pagina = pagina
        self.tiene_set = tiene_set
        self.total_paginas = max(
            1,
            (len(ficha.get("movimientos") or []) + _MOVES_POR_PAGINA - 1)
            // _MOVES_POR_PAGINA,
        )
        self._actualizar_botones()
        if tiene_set:
            self.btn_mi_set = discord.ui.Button(
                label="⭐ Mi set",
                style=discord.ButtonStyle.success,
                row=2,
            )
            self.btn_mi_set.callback = self._on_mi_set
            self.add_item(self.btn_mi_set)

    async def _on_mi_set(self, interaction: discord.Interaction) -> None:
        nombre = self.ficha["nombre"]
        encontrados = await equipos.buscar_pokemon_en_equipos(
            self.author_id, nombre
        )
        if not encontrados:
            await interaction.response.send_message(
                "Ya no tienes este Pokémon en ningún equipo.", ephemeral=True
            )
            return
        if len(encontrados) == 1:
            nombre_equipo, set_ = encontrados[0]
            view = MiSetView(set_, nombre_equipo, self.author_id, self.ficha)
            await interaction.response.edit_message(
                embed=embed_mi_set(set_, nombre_equipo),
                attachments=[],
                view=view,
            )
            return
        opciones = [
            discord.SelectOption(label=nombre_eq[:100], value=nombre_eq)
            for nombre_eq, _ in encontrados[:25]
        ]
        view = discord.ui.View(timeout=180)
        sel = discord.ui.Select(placeholder="Elige el equipo…", options=opciones)
        view.add_item(sel)

        async def _on_sel(inter: discord.Interaction) -> None:
            if inter.user.id != self.author_id:
                await inter.response.send_message(
                    "Solo quien invocó el comando puede usar este botón.",
                    ephemeral=True,
                )
                return
            elegido = sel.values[0]
            for nombre_eq, set_ in encontrados:
                if nombre_eq == elegido:
                    v = MiSetView(set_, nombre_eq, self.author_id, self.ficha)
                    await inter.response.edit_message(
                        embed=embed_mi_set(set_, nombre_eq),
                        attachments=[],
                        view=v,
                    )
                    return

        sel.callback = _on_sel
        await interaction.response.edit_message(
            content="Elige el equipo con el que quieres ver tu set:",
            embed=None,
            attachments=[],
            view=view,
        )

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


async def construir_ficha(
    pokemon: str, user_id: int
) -> tuple[discord.Embed | None, discord.ui.View | None, discord.File | None, str | None]:
    """Construye la ficha de un Pokémon sin depender de un Interaction.

    Devuelve (embed, view, archivo, mensaje_error). Si hay error, embed y
    view son None y mensaje_error contiene el texto a mostrar.
    """
    ficha_datos = await asyncio.to_thread(meta.ficha, pokemon)
    if ficha_datos is None:
        embed_respaldo = await asyncio.to_thread(embed_ficha_sin_uso, pokemon)
        if embed_respaldo is not None:
            archivo = await asyncio.to_thread(_archivo_stats, pokemon)
            return embed_respaldo, None, archivo, None
        diag = meta.diagnostico()
        if not diag.get("ok"):
            return (
                None,
                None,
                None,
                "No hay datos de Smogon cargados (`meta.json` ausente o "
                "ilegible). Ejecuta la actualización de meta primero.",
            )
        return (
            None,
            None,
            None,
            f"No hay datos de uso para **{pokemon}** en este formato/rating. "
            "Puede ser un Pokémon poco usado o no legal en esta regulación. "
            "Prueba con el nombre en inglés de Showdown "
            "(ej. `Urshifu-Rapid-Strike`).",
        )
    encontrados = await equipos.buscar_pokemon_en_equipos(
        user_id, ficha_datos["nombre"]
    )
    embed = embed_ficha(ficha_datos)
    view = FichaView(
        ficha_datos, user_id, tiene_set=bool(encontrados)
    )
    return embed, view, None, None


class Ficha(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="ficha",
        description="Muestra el top de uso de un Pokémon (Smogon)",
    )
    @app_commands.describe(
        pokemon="Nombre del Pokémon (ej. Great Tusk)",
        equipo="Equipo del usuario para abrir directamente su set guardado.",
    )
    async def ficha(
        self,
        interaction: discord.Interaction,
        pokemon: str,
        equipo: str | None = None,
    ) -> None:
        await interaction.response.defer()
        try:
            if equipo:
                actual = await equipos.obtener(interaction.user.id, equipo.strip())
                if actual is None:
                    await interaction.followup.send(
                        f"No tienes un equipo llamado **{equipo}**.",
                        ephemeral=True,
                    )
                    return
                pid = datos.toid(pokemon)
                set_encontrado = None
                for set_ in actual.sets:
                    if not isinstance(set_, dict):
                        continue
                    nombre_pk = set_.get("pokemon") or set_.get("species") or ""
                    if datos.toid(str(nombre_pk)) == pid:
                        set_encontrado = set_
                        break
                if set_encontrado is None:
                    await interaction.followup.send(
                        f"**{pokemon}** no está en el equipo **{actual.nombre}**.",
                        ephemeral=True,
                    )
                    return
                ficha_datos = meta.ficha(pokemon)
                view = MiSetView(
                    set_encontrado, actual.nombre, interaction.user.id, ficha_datos
                )
                await interaction.followup.send(
                    embed=embed_mi_set(set_encontrado, actual.nombre), view=view
                )
                return

            embed, view, archivo, error = await construir_ficha(
                pokemon, interaction.user.id
            )
            if error is not None:
                await interaction.followup.send(error, ephemeral=True)
                return
            await interaction.followup.send(
                embed=embed, view=view, file=archivo
            )
        except Exception as exc:
            logger.exception("Error en /ficha: %s", exc)
            await interaction.followup.send(
                "Ocurrió un error al consultar la ficha.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ficha(bot))
