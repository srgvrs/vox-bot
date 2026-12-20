"""Cog con el comando /ficha para consultar estadísticas de Smogon."""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

import datos
import meta

logger = logging.getLogger(__name__)


def _formatear_top(items: list[tuple[str, float]]) -> str:
    """Formatea una lista de (nombre, porcentaje) en líneas de texto."""
    if not items:
        return "—"
    return "\n".join(f"• {nombre} — {pct:.1f}%" for nombre, pct in items)


def _descripcion_stats(nombre: str) -> str:
    """Devuelve una línea con los stats base del Pokémon (o cadena vacía)."""
    entrada = datos.datos_pokemon(nombre)
    if not entrada:
        return ""
    base = entrada.get("baseStats")
    if not isinstance(base, dict):
        return ""
    partes = [
        f"HP {base.get('hp', '?')}",
        f"Atk {base.get('atk', '?')}",
        f"Def {base.get('def', '?')}",
        f"SpA {base.get('spa', '?')}",
        f"SpD {base.get('spd', '?')}",
        f"Spe {base.get('spe', '?')}",
    ]
    tipos = entrada.get("types")
    linea_tipos = ""
    if isinstance(tipos, list) and tipos:
        linea_tipos = "Tipos: " + " / ".join(str(t) for t in tipos) + "\n"
    return linea_tipos + "Stats base: " + " · ".join(partes)


def embed_ficha(f: dict) -> discord.Embed:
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
        value=_formatear_top(f["habilidades"]),
        inline=True,
    )
    embed.add_field(
        name="Items",
        value=_formatear_top(f["items"]),
        inline=True,
    )

    movimientos = f.get("movimientos") or []
    if movimientos:
        lineas = [datos.linea_movimiento(nombre_mov) for nombre_mov, _ in movimientos]
        embed.add_field(
            name="Movimientos",
            value="\n".join(lineas),
            inline=False,
        )
    else:
        embed.add_field(name="Movimientos", value="—", inline=False)

    embed.add_field(
        name="Compañeros",
        value=_formatear_top(f["companeros"]),
        inline=False,
    )
    return embed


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
            datos = meta.ficha(pokemon)
            if datos is None:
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

            embed = embed_ficha(datos)
            await interaction.followup.send(embed=embed)
        except Exception as exc:
            logger.exception("Error en /ficha: %s", exc)
            await interaction.followup.send(
                "Ocurrió un error al consultar la ficha.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ficha(bot))
