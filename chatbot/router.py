"""Router de proveedores, detección de idioma y de consultas mexicanas."""
from __future__ import annotations

import re

from ai.client import deepseek_activo

# Router de proveedores: Groq por defecto, DeepSeek para preguntas complejas.
_COMPLEX_KEYWORDS = (
    "analiza",
    "compara",
    "explica a fondo",
    "código",
    "codigo",
    "paso a paso",
    "razona",
    "demuestra",
)
_COMPLEX_MIN_CHARS = 300
_DEEPSEEK_TRIGGERS = (
    "utiliza deepseek",
    "usa deepseek",
    "con deepseek",
    "deepseek",
)

# Marcadores de español compilados una sola vez.
_ES_MARKERS_RE = re.compile(
    r"\b(?:"
    r"qu[eé]|que|c[oó]mo|como|cu[aá]l|cual|cu[aá]ndo|cuando|"
    r"d[oó]nde|donde|por qu[eé]|porque|noticias?|hoy|ayer|[uú]ltima?|"
    r"m[eé]xico|el|la|los|las|de|en|y|para|con"
    r")\b",
    re.IGNORECASE,
)

_MEXICO_RE = re.compile(
    r"\b(?:m[eé]xic\w*|cdmx|guadalajara|monterrey|amlo|sheinbaum|"
    r"morena|ine)\b|peso mexicano",
    re.IGNORECASE,
)


def _detect_lang(text: str) -> str:
    """Heurística simple: 'es' si el texto parece español, si no 'en'."""
    return "es" if _ES_MARKERS_RE.search(text or "") else "en"


def _is_mexico_query(text: str) -> bool:
    """True si la consulta menciona México o temas claramente mexicanos."""
    return bool(_MEXICO_RE.search(text or ""))


# Proveedores que el usuario puede forzar con "utiliza <proveedor>".
# Se aceptan alias comunes; el valor devuelto es el nombre interno que
# entiende AIChain (p. ej. "groq_qwen", "groq_openai", "gemini", ...).
_PROVIDER_ALIASES: dict[str, str] = {
    "groq": "groq",
    "groq qwen": "groq_qwen",
    "groq_qwen": "groq_qwen",
    "qwen": "groq_qwen",
    "groq openai": "groq_openai",
    "groq_openai": "groq_openai",
    "gpt-oss": "groq_openai",
    "gemini": "gemini",
    "openrouter": "openrouter",
    "deepseek": "deepseek",
}

# Alias ordenados de más largo a más corto para que "groq qwen" gane a "groq".
_ALIASES_BY_LEN = tuple(
    sorted(_PROVIDER_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True)
)

# Verbos que introducen el override: "utiliza gemini", "usa deepseek", etc.
_OVERRIDE_VERBS = ("utiliza", "usa", "usar", "con", "mediante", "via", "vía")


def _match_override(text: str) -> tuple[str, int, int] | None:
    """Busca "<verbo> <alias>" y devuelve (proveedor, inicio, fin)."""
    low = (text or "").lower()
    for verb in _OVERRIDE_VERBS:
        marker = f"{verb} "
        idx = low.find(marker)
        if idx == -1:
            continue
        rest_start = idx + len(marker)
        rest = low[rest_start:].lstrip()
        skipped = len(low[rest_start:]) - len(rest)
        for alias, provider in _ALIASES_BY_LEN:
            if rest.startswith(alias):
                after = rest[len(alias):len(alias) + 1]
                if after and after.isalnum():
                    continue
                end = rest_start + skipped + len(alias)
                return provider, idx, end
    return None


def _detect_provider_override(text: str) -> str | None:
    """Devuelve el proveedor forzado por el usuario, o None.

    Reconoce frases como "utiliza gemini", "usa deepseek", "con groq qwen".
    El proveedor debe aparecer justo después del verbo (con espacios
    opcionales). Si el nombre no está en `_PROVIDER_ALIASES`, devuelve None.
    """
    match = _match_override(text)
    return match[0] if match else None


def _strip_provider_override(text: str) -> str:
    """Quita la frase "utiliza <proveedor>" del texto del usuario.

    Se usa para que el prefijo no contamine la pregunta enviada al modelo.
    Si al quitar el prefijo el texto queda vacío, devuelve el original.
    """
    match = _match_override(text)
    if not match:
        return text
    _, start, end = match
    cleaned = (text[:start] + text[end:]).strip()
    return cleaned or text


def resolve_provider_override(text: str) -> tuple[str | None, str]:
    """Devuelve (proveedor forzado o None, texto sin el prefijo override)."""
    match = _match_override(text)
    if not match:
        return None, text
    provider, start, end = match
    cleaned = (text[:start] + text[end:]).strip()
    return provider, cleaned or text


def _choose_provider(text: str) -> str:
    """Elige el proveedor según la complejidad de la pregunta.

    - Si el usuario pide explícitamente DeepSeek, se usa DeepSeek.
    - Si el texto es largo o contiene palabras clave de razonamiento,
      se usa DeepSeek.
    - En cualquier otro caso, Groq (rápido y barato).
    - Si DeepSeek está desactivado por comando, siempre Groq.
    """
    if not deepseek_activo():
        return "groq"
    low = (text or "").lower()
    if any(t in low for t in _DEEPSEEK_TRIGGERS):
        return "deepseek"
    if len(text or "") > _COMPLEX_MIN_CHARS:
        return "deepseek"
    if any(k in low for k in _COMPLEX_KEYWORDS):
        return "deepseek"
    return "groq"


def _proveedores_permitidos() -> str:
    """Cadena para el log: 'groq' o 'groq, deepseek'."""
    return "groq, deepseek" if deepseek_activo() else "groq"


def _nota_deepseek_off(texto: str) -> str:
    """Añade la nota si el usuario pidió DeepSeek pero está desactivado."""
    if deepseek_activo():
        return texto
    low = (texto or "").lower()
    if any(t in low for t in _DEEPSEEK_TRIGGERS):
        return f"{texto}\n\nDeepSeek está desactivado; respondió con Groq."
    return texto
    low = (texto or "").lower()
    if any(t in low for t in _DEEPSEEK_TRIGGERS):
        return f"{texto}\n\nDeepSeek está desactivado; respondió con Groq."
    return texto
