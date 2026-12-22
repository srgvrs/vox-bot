"""Utilidades de Discord: tablas, troceado, footer y permisos."""
from __future__ import annotations

from typing import Any

import discord

from config import settings

_MAX_MESSAGE_CHARS = 1900  # margen bajo el límite de 2000 de Discord


def quitar_tablas(texto: str) -> str:
    """Elimina tablas markdown (Discord no las renderiza).

    Detecta bloques de líneas que contienen `|` y una fila separadora
    (`---` / `:---:`), y los sustituye por una lista simple de filas
    separadas por ` · ` para conservar la información.
    """
    if not texto or "|" not in texto:
        return texto
    lines = texto.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        # ¿Es una fila de tabla? Debe contener '|' y no ser un bloque de código.
        if "|" in line and not line.lstrip().startswith("```"):
            # Buscar la fila separadora justo debajo.
            if i + 1 < n and _is_table_separator(lines[i + 1]):
                # Saltar cabecera + separador y convertir el resto de filas.
                i += 2
                while i < n and "|" in lines[i] and lines[i].strip():
                    cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                    cells = [c for c in cells if c]
                    if cells:
                        out.append("• " + " · ".join(cells))
                    i += 1
                continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _is_table_separator(line: str) -> bool:
    """True si la línea es la separadora de una tabla markdown."""
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = [c.strip() for c in stripped.strip("|").split("|")]
    if not cells:
        return False
    for c in cells:
        if not c:
            return False
        if not set(c) <= set("-: "):
            return False
        if "-" not in c:
            return False
    return True


def _split_message(text: str) -> list[str]:
    """Trocea un texto largo en chunks que caben en un mensaje de Discord."""
    if len(text) <= _MAX_MESSAGE_CHARS:
        return [text] if text else []
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= _MAX_MESSAGE_CHARS:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, _MAX_MESSAGE_CHARS)
        if cut <= 0:
            cut = remaining.rfind(" ", 0, _MAX_MESSAGE_CHARS)
        if cut <= 0:
            cut = _MAX_MESSAGE_CHARS
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


def _cost_footer(result: Any) -> str:
    if result.cost_usd is None:
        return ""
    return f"\n-# ~${result.cost_usd:.6f} · {result.model}"


def _is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id in settings.admin_user_ids:
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _is_admin_id(user_id: int) -> bool:
    """True si el user_id está en ADMIN_USER_IDS (sin objeto Interaction)."""
    return user_id in settings.admin_user_ids
