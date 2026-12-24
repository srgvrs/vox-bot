"""Tipos compartidos para las herramientas del chatbot."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass
class ToolContext:
    """Contexto de ejecución de una herramienta dentro de una petición.

    Lo construye `chatbot.tool_loop._run_tool_loop` una sola vez por
    mensaje del usuario y se inyecta en los handlers que lo necesiten.
    """

    user_id: int = 0
    on_status: Callable[[str], Awaitable[None]] | None = None
    user_text: str = ""
    lang: str = "es"
    mexico: bool = False
    fragment_ids: list[str] | None = None
