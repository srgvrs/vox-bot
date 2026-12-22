"""Router de proveedores, detección de idioma y de consultas mexicanas."""
from __future__ import annotations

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


def _detect_lang(text: str) -> str:
    """Heurística simple: 'es' si el texto parece español, si no 'en'."""
    low = text.lower()
    es_markers = (
        " qué ", " que ", " cómo ", " como ", " cuál ", " cual ",
        " cuándo ", " cuando ", " dónde ", " donde ", " por qué ",
        " noticias ", " hoy ", " ayer ", " última ", " ultima ",
        " méxico ", " mexico ", " el ", " la ", " los ", " las ",
        " de ", " en ", " y ", " para ", " con ",
    )
    padded = f" {low} "
    return "es" if any(m in padded for m in es_markers) else "en"


def _is_mexico_query(text: str) -> bool:
    """True si la consulta menciona México o temas claramente mexicanos."""
    low = text.lower()
    markers = (
        "méxico", "mexico", "cdmx", "cdmx", "guadalajara", "monterrey",
        "amlo", "sheinbaum", "morena", "ine ", "peso mexicano",
        "noticias de méxico", "noticias de mexico",
    )
    return any(m in low for m in markers)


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

# Verbos que introducen el override: "utiliza gemini", "usa deepseek", etc.
_OVERRIDE_VERBS = ("utiliza", "usa", "usar", "con", "mediante", "via", "vía")


def _detect_provider_override(text: str) -> str | None:
    """Devuelve el proveedor forzado por el usuario, o None.

    Reconoce frases como "utiliza gemini", "usa deepseek", "con groq qwen".
    El proveedor debe aparecer justo después del verbo (con espacios
    opcionales). Si el nombre no está en `_PROVIDER_ALIASES`, devuelve None.
    """
    low = text.lower()
    for verb in _OVERRIDE_VERBS:
        marker = f"{verb} "
        idx = low.find(marker)
        if idx == -1:
            continue
        rest = low[idx + len(marker):].lstrip()
        # Probar alias de más largo a más corto para que "groq qwen" gane
        # sobre "groq".
        for alias in sorted(_PROVIDER_ALIASES, key=len, reverse=True):
            if rest.startswith(alias):
                # Evitar falsos positivos tipo "usa groq" dentro de "usa groqxyz".
                after = rest[len(alias):len(alias) + 1]
                if after and after.isalnum():
                    continue
                return _PROVIDER_ALIASES[alias]
    return None


def _strip_provider_override(text: str) -> str:
    """Quita la frase "utiliza <proveedor>" del texto del usuario.

    Se usa para que el prefijo no contamine la pregunta enviada al modelo.
    Si al quitar el prefijo el texto queda vacío, devuelve el original.
    """
    low = text.lower()
    for verb in _OVERRIDE_VERBS:
        marker = f"{verb} "
        idx = low.find(marker)
        if idx == -1:
            continue
        rest = low[idx + len(marker):].lstrip()
        for alias in sorted(_PROVIDER_ALIASES, key=len, reverse=True):
            if rest.startswith(alias):
                after = rest[len(alias):len(alias) + 1]
                if after and after.isalnum():
                    continue
                # Cortar desde el verbo hasta el final del alias.
                end = idx + len(marker) + (len(low[idx + len(marker):]) - len(rest)) + len(alias)
                cleaned = (text[:idx] + text[end:]).strip()
                return cleaned or text
    return text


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
    low = text.lower()
    if any(t in low for t in _DEEPSEEK_TRIGGERS):
        return "deepseek"
    if len(text) > _COMPLEX_MIN_CHARS:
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
    low = texto.lower()
    if any(t in low for t in _DEEPSEEK_TRIGGERS):
        return f"{texto}\n\nDeepSeek está desactivado; respondí con Groq."
    return texto
