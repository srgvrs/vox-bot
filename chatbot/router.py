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
