"""Cog con el comando /ficha para consultar estadísticas de Smogon."""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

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


_MOVES_POR_PAGINA = 6


def _tabla_movimientos(
    movimientos: list[tuple[str, float]], pagina: int = 0
) -> str:
    """Devuelve una tabla en bloque de código con una página de movimientos."""
    if not movimientos:
        return "—"
    inicio = pagina * _MOVES_POR_PAGINA
    trozo = movimientos[inicio : inicio + _MOVES_POR_PAGINA]
    if not trozo:
        return "—"

    filas: list[tuple[str, str, str, str, str, str]] = []
    for nombre, pct in trozo:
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
        filas.append((oficial, tipo, cat, pot, prec, f"{round(pct)}%"))

    encabezado = ("Movimiento", "Tipo", "Cat", "Pot", "Prec", "Uso")
    anchos = [
        max(len(encabezado[i]), *(len(f[i]) for f in filas)) for i in range(6)
    ]

    def _fila(cols: tuple[str, ...]) -> str:
        return "  ".join(c.ljust(anchos[i]) for i, c in enumerate(cols))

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

    base = entrada.get("baseStats") if entrada else None
    if isinstance(base, dict) and base:
        embed.set_image(url="attachment://stats.png")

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

    base = entrada.get("baseStats")
    if isinstance(base, dict) and base:
        embed.set_image(url="attachment://stats.png")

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


class _MovsView(discord.ui.View):
    """Botones ◀/▶ para paginar la tabla de movimientos."""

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

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina > 0:
            self.pagina -= 1
        self._actualizar_botones()
        await interaction.response.edit_message(
            embed=embed_ficha(self.ficha, self.pagina), view=self
        )

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if self.pagina < self.total_paginas - 1:
            self.pagina += 1
        self._actualizar_botones()
        await interaction.response.edit_message(
            embed=embed_ficha(self.ficha, self.pagina), view=self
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
            archivo = _archivo_stats(ficha_datos["nombre"])
            movimientos = ficha_datos.get("movimientos") or []
            if len(movimientos) > _MOVES_POR_PAGINA:
                view = _MovsView(ficha_datos, interaction.user.id)
                await interaction.followup.send(
                    embed=embed, view=view, file=archivo
                )
            else:
                await interaction.followup.send(embed=embed, file=archivo)
        except Exception as exc:
            logger.exception("Error en /ficha: %s", exc)
            await interaction.followup.send(
                "Ocurrió un error al consultar la ficha.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ficha(bot))
