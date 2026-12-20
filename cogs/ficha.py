"""Cog con el comando /ficha para consultar estadísticas de Smogon."""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

import meta

logger = logging.getLogger(__name__)


def _formatear_top(items: list[tuple[str, float]]) -> str:
    """Formatea una lista de (nombre, porcentaje) en líneas de texto."""
    if not items:
        return "—"
    return "\n".join(f"• {nombre} — {pct:.1f}%" for nombre, pct in items)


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

            embed = discord.Embed(
                title=f"Ficha: {datos['nombre']}",
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Habilidades",
                value=_formatear_top(datos["habilidades"]),
                inline=True,
            )
            embed.add_field(
                name="Items",
                value=_formatear_top(datos["items"]),
                inline=True,
            )
            embed.add_field(
                name="Movimientos",
                value=_formatear_top(datos["movimientos"]),
                inline=False,
            )
            embed.add_field(
                name="Compañeros",
                value=_formatear_top(datos["companeros"]),
                inline=False,
            )
            await interaction.followup.send(embed=embed)
        except Exception as exc:
            logger.exception("Error en /ficha: %s", exc)
            await interaction.followup.send(
                "Ocurrió un error al consultar la ficha.", ephemeral=True
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Ficha(bot))
