"""Utilidades de Discord: tablas, troceado, footer y permisos."""
from __future__ import annotations

from typing import Any

import discord

from config import settings

_MAX_MESSAGE_CHARS = 1900  # margen bajo el límite de 2000 de Discord


def quitar_tablas(texto: str) -> str:
    """Convierte tablas markdown en listas legibles (Discord no las renderiza).

    Conserva la cabecera en negrita y cada fila como una viñeta con celdas
    separadas por ` · `. No toca el contenido dentro de bloques de código.
    """
    if not texto or "|" not in texto:
        return texto
    lines = texto.splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)
    in_code = False
    while i < n:
        line = lines[i]
        if line.lstrip().startswith("```"):
            in_code = not in_code
            out.append(line)
            i += 1
            continue
        if (
            not in_code
            and "|" in line
            and i + 1 < n
            and _is_table_separator(lines[i + 1])
        ):
            header = _table_cells(line)
            if header:
                out.append("**" + " · ".join(header) + "**")
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                cells = _table_cells(lines[i])
                if cells:
                    out.append("• " + " · ".join(cells))
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _table_cells(line: str) -> list[str]:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return [c for c in cells if c]


def _is_table_separator(line: str) -> bool:
    """True si la línea es la separadora de una tabla markdown."""
    if "|" not in line.strip():
        return False
    cells = _table_cells(line)
    if not cells:
        return False
    return all(c and set(c) <= set("-: ") and "-" in c for c in cells)


def _split_message(text: str, limit: int = _MAX_MESSAGE_CHARS) -> list[str]:
    """Trocea un texto largo en chunks que caben en un mensaje de Discord.

    - Prefiere cortar en párrafos o saltos de línea antes que a mitad de
      palabra.
    - Si un corte deja un bloque ``` abierto, lo cierra y lo reabre en el
      siguiente chunk para que el markdown siga siendo válido.
    """
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = window.rfind(" ")
        if cut <= 0:
            cut = limit
        chunk = remaining[:cut].rstrip()
        if not chunk:
            chunk = remaining[:limit]
            cut = limit
        reopen = ""
        fences = chunk.count("```")
        if fences % 2 == 1:
            last_open = chunk.rfind("```")
            after = chunk[last_open + 3 :]
            lang = after.split("\n", 1)[0].strip() if "\n" in after else ""
            closing = "\n```"
            if len(chunk) + len(closing) > limit:
                # Hacer sitio para cerrar el bloque de código.
                room = limit - len(closing)
                new_cut = chunk.rfind("\n", 0, room)
                if new_cut <= 0:
                    new_cut = room
                chunk = chunk[:new_cut].rstrip()
                cut = new_cut
                fences = chunk.count("```")
                if fences % 2 == 1:
                    last_open = chunk.rfind("```")
                    after = chunk[last_open + 3 :]
                    lang = (
                        after.split("\n", 1)[0].strip()
                        if "\n" in after
                        else ""
                    )
            if fences % 2 == 1:
                chunk += closing
                reopen = f"```{lang}\n" if lang else "```\n"
        chunks.append(chunk)
        rest = remaining[cut:].lstrip()
        if not rest:
            break
        remaining = (reopen + rest) if reopen else rest
    return chunks


def _cost_footer(result: Any) -> str:
    """Línea de coste para el pie del mensaje (sin prefijo de salto)."""
    if result.cost_usd is None:
        return ""
    return f"-# ~${result.cost_usd:.6f}"


def _is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.id in settings.admin_user_ids:
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _is_admin_id(user_id: int) -> bool:
    """True si el user_id está en ADMIN_USER_IDS (sin objeto Interaction)."""
    return user_id in settings.admin_user_ids
