"""Enrutador único de menciones al bot.

`clasificar_mencion(message, bot)` es síncrona y sin efectos secundarios:
no hace red ni await. Devuelve una de estas categorías:

- "ficha": petición de ficha de un Pokémon ("ficha"/"stats" + nombre que
  se resuelve con buena confianza contra meta y pokedex).
- "toggle": frase de activar/desactivar el modo automático de mensajes.
- "enlace": el mensaje contiene una URL http/https.
- "chat": cualquier otra mención con texto.
- None: el mensaje no menciona al bot o lo envió un bot.

Orden de evaluación: ficha, toggle, enlace, chat.
"""
import difflib
import re
import unicodedata

import discord

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

# Verbos de activar/desactivar mensajes (sin acentos, minúsculas).
_ACTIVAR_VERBS = ("activa", "activar", "enciende")
_DESACTIVAR_VERBS = ("desactiva", "desactivar", "apaga")

# Patrón de petición de ficha: "ficha"/"stats" + opcional "de"/"del"/"pokemon"
# + nombre del Pokémon.
_FICHA_RE = re.compile(
    r"^\s*(?:ficha|stats)\s+(?:(?:de|del|pokemon)\s+)?(.+?)\s*$",
    re.IGNORECASE,
)

# Umbral de confianza para aceptar un nombre aproximado.
_FICHA_CUTOFF = 0.75


def _normalize(text: str) -> str:
    """Minúsculas y sin acentos, para comparar frases."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _strip_bot_mentions(text: str, bot_user: discord.abc.User | None) -> str:
    if bot_user is not None:
        for mention in (f"<@{bot_user.id}>", f"<@!{bot_user.id}>"):
            text = text.replace(mention, " ")
    return text


def _toid(texto: str) -> str:
    """Normaliza un nombre al formato id de Showdown (sin red)."""
    return re.sub(r"[^a-z0-9]", "", texto.lower())


def _candidatos_pokemon() -> dict[str, str]:
    """Devuelve {toid(nombre): nombre_canonico} desde meta y pokedex.

    No hace red: usa los datos ya cargados en memoria. Si los módulos no
    están disponibles o vacíos, devuelve un dict vacío.
    """
    candidatos: dict[str, str] = {}
    try:
        import showdown.datos as datos

        for _pid, entrada in datos.pokedex.items():
            if not isinstance(entrada, dict):
                continue
            nombre = entrada.get("name")
            if isinstance(nombre, str) and nombre:
                candidatos.setdefault(_toid(nombre), nombre)
    except Exception:
        pass
    try:
        import meta

        meta_data = meta.cargar_meta() if hasattr(meta, "cargar_meta") else None
        if isinstance(meta_data, dict):
            for nombre in meta_data.keys():
                if isinstance(nombre, str) and nombre:
                    candidatos.setdefault(_toid(nombre), nombre)
    except Exception:
        pass
    return candidatos


def _resolver_nombre_pokemon(texto: str) -> bool:
    """Devuelve True si el texto resuelve con buena confianza a un Pokémon."""
    consulta = _toid(texto)
    if not consulta:
        return False
    candidatos = _candidatos_pokemon()
    if not candidatos:
        return False
    if consulta in candidatos:
        return True
    matches = difflib.get_close_matches(
        consulta, list(candidatos.keys()), n=1, cutoff=_FICHA_CUTOFF
    )
    return bool(matches)


def _es_peticion_ficha(texto: str) -> bool:
    """Devuelve True si el texto es una petición de ficha reconocible."""
    match = _FICHA_RE.match(texto)
    if not match:
        return False
    nombre = match.group(1).strip()
    if not nombre:
        return False
    return _resolver_nombre_pokemon(nombre)


def _es_toggle(texto: str) -> bool:
    """Devuelve True si el texto es una frase de activar/desactivar mensajes."""
    norm = _normalize(texto)
    for verb in _ACTIVAR_VERBS:
        if norm.startswith(verb):
            return True
    for verb in _DESACTIVAR_VERBS:
        if norm.startswith(verb):
            return True
    return False


def clasificar_mencion(
    message: discord.Message, bot_user: discord.abc.User | None
) -> str | None:
    """Clasifica una mención al bot. Síncrona, sin red ni await.

    Devuelve "ficha", "enlace", "chat" o None (no aplica).
    """
    if message.author.bot:
        return None
    if bot_user is None:
        return None
    if bot_user not in (message.mentions or []):
        return None

    content = message.content or ""
    text_only = _strip_bot_mentions(content, bot_user).strip()

    # 1) Petición de ficha (solo si el nombre resuelve con confianza).
    if text_only and _es_peticion_ficha(text_only):
        return "ficha"

    # 2) Toggle de mensajes (activar/desactivar).
    if text_only and _es_toggle(text_only):
        return "toggle"

    # 3) Enlace.
    if _URL_RE.search(content):
        return "enlace"

    # 4) Cualquier otra mención con texto (o vacía) va al chat.
    return "chat"
