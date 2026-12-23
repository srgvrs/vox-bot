"""Comando /modelo: elige el modelo de OpenRouter (solo el dueño del bot).

- Solo el dueño (primer ID de ADMIN_USER_IDS) puede usarlo.
- Acepta únicamente IDs que terminen en ':free' para evitar cobros.
- Persiste la elección en estado.json; se aplica sin reiniciar.
"""
from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from ai import estado
from ai.client import openrouter_model_override
from config import settings

logger = logging.getLogger(__name__)

_FREE_SUFFIX = ":free"


def _owner_id() -> int | None:
    """ID del dueño del bot: el primer ID de ADMIN_USER_IDS, o None."""
    ids = settings.admin_user_ids
    return ids[0] if ids else None


def _is_owner(user: discord.abc.User) -> bool:
    owner = _owner_id()
    return owner is not None and user.id == owner


def _current_model() -> str:
    """Modelo efectivo de OpenRouter (override o default de config)."""
    return openrouter_model_override() or settings.openrouter_model


class Modelo(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="modelo",
        description="Elige el modelo de OpenRouter (solo el dueño del bot)",
    )
    @app_commands.describe(
        id="ID del modelo de OpenRouter (debe terminar en :free)"
    )
    async def modelo(
        self,
        interaction: discord.Interaction,
        id: str | None = None,
    ) -> None:
        if not _is_owner(interaction.user):
            await interaction.response.send_message(
                "Solo el dueño del bot puede usar este comando.",
                ephemeral=True,
            )
            return

        if id is None:
            actual = _current_model()
            await interaction.response.send_message(
                f"Modelo actual de OpenRouter: `{actual}`\n"
                f"Uso: `/modelo <id>` (debe terminar en `{_FREE_SUFFIX}`).",
                ephemeral=True,
            )
            return

        model_id = id.strip()
        if not model_id:
            await interaction.response.send_message(
                "El ID del modelo no puede estar vacío.", ephemeral=True
            )
            return
        if not model_id.endswith(_FREE_SUFFIX):
            await interaction.response.send_message(
                f"Rechazado: el ID debe terminar en `{_FREE_SUFFIX}` "
                f"para evitar cobros. Recibido: `{model_id}`.",
                ephemeral=True,
            )
            return

        estado.guardar("openrouter_model", model_id)
        logger.info(
            "Modelo de OpenRouter cambiado por el dueño (%s): %s",
            interaction.user.id,
            model_id,
        )
        await interaction.response.send_message(
            f"Modelo de OpenRouter actualizado a `{model_id}`.\n"
            "Se aplicará en la próxima consulta (sin reiniciar).",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Modelo(bot))
