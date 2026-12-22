"""Heurísticas de detección y utilidades de fecha para búsqueda web."""
from __future__ import annotations

from datetime import datetime

# Palabras que sugieren que la consulta necesita datos actuales de la web.
_WEB_SEARCH_KEYWORDS = (
    "noticia",
    "noticias",
    "última hora",
    "ultima hora",
    "hoy",
    "ayer",
    "esta semana",
    "este mes",
    "este año",
    "actual",
    "actualmente",
    "precio",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "resultado",
    "marcador",
    "quién ganó",
    "quien gano",
    "cuándo",
    "cuando",
    "dónde",
    "donde",
    "qué pasó",
    "que paso",
    "últimos",
    "ultimos",
    "reciente",
    "recientes",
    "2024",
    "2025",
    "2026",
)

# Frases que piden explícitamente una búsqueda en internet.
_WEB_SEARCH_INTENT_PHRASES = (
    "realiza una búsqueda",
    "realiza una busqueda",
    "realizar una búsqueda",
    "realizar una busqueda",
    "haz una búsqueda",
    "haz una busqueda",
    "hacer una búsqueda",
    "hacer una busqueda",
    "hazme una búsqueda",
    "hazme una busqueda",
    "búscame",
    "buscame",
    "busca en internet",
    "busca en la web",
    "busca en google",
    "busca en línea",
    "busca en linea",
    "checa en internet",
    "checa en la web",
    "checa en google",
    "checa en línea",
    "checa en linea",
    "revisa en internet",
    "revisa en la web",
    "revisa en google",
    "investiga en internet",
    "investiga en la web",
    "investiga en google",
    "consulta en internet",
    "consulta en la web",
    "consulta en google",
    "busca información",
    "busca informacion",
    "busca info",
    "search the web",
    "search online",
    "google this",
    "look it up",
    "look this up",
    "qué es ",
    "que es ",
    "cómo funciona",
    "como funciona",
    "dónde comprar",
    "donde comprar",
    "cuánto cuesta",
    "cuanto cuesta",
    "cuál es el mejor",
    "cual es el mejor",
)

# Palabras que sugieren que la consulta es de noticias (usa endpoint news).
_NEWS_KEYWORDS = (
    "noticia",
    "noticias",
    "news",
    "última hora",
    "ultima hora",
    "últimos",
    "ultimos",
    "reciente",
    "recientes",
    "latest",
    "today",
    "recent",
    "ayer",
    "esta semana",
    "este mes",
)

_DIAS_ES = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)
_MESES_ES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


def current_date_es() -> str:
    """Devuelve la fecha actual del sistema en español, p. ej.
    'domingo, 20 de diciembre de 2026'."""
    now = datetime.now()
    return (
        f"{_DIAS_ES[now.weekday()]}, {now.day} de "
        f"{_MESES_ES[now.month - 1]} de {now.year}"
    )


def current_year() -> int:
    """Año actual del sistema (útil para acotar búsquedas de actualidad)."""
    return datetime.now().year


def needs_web_search(text: str) -> bool:
    """Heurística: True si la consulta parece requerir datos actuales de la web.

    Detecta dos casos:
    - Palabras clave de actualidad (noticias, precios, clima, fechas, ...).
    - Frases que piden explícitamente buscar en internet ("realiza una
      búsqueda", "checa en internet", "búscame", ...).
    """
    lowered = text.lower()
    if any(kw in lowered for kw in _WEB_SEARCH_KEYWORDS):
        return True
    return any(phrase in lowered for phrase in _WEB_SEARCH_INTENT_PHRASES)


def _is_news_query(query: str) -> bool:
    """True si la consulta parece pedir noticias (usa el endpoint news)."""
    lowered = query.lower()
    return any(kw in lowered for kw in _NEWS_KEYWORDS)
