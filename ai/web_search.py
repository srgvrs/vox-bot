"""Búsqueda web ligera para el chatbot (ddgs, sin clave) + fetch de páginas.

Fuentes soportadas (todas gratuitas y sin API key):
- DuckDuckGo web y noticias (ddgs).
- PubMed / Europe PMC (resúmenes de papers de salud y biomedicina).
- arXiv (preprints de ciencia/tecnología).
- Wikipedia (resumen de artículos enciclopédicos).

La consulta se enruta según heurísticas: salud -> PubMed + Europe PMC,
ciencia -> arXiv + web, general -> web + Wikipedia.
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
from ddgs import DDGS

from config import settings
from utils.cache import TTLCache

logger = logging.getLogger(__name__)

_MAX_RESULTS = 5
_TIMEOUT_S = 15

# --- Fuentes externas -----------------------------------------------------

# User-Agent para APIs (algunas exigen uno identificable).
_API_USER_AGENT = "DiscordChatBot/1.0 (+https://github.com/)"

# Endpoints públicos (sin clave).
_PUBMED_SEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_PUBMED_SUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
_EUROPEPMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_ARXIV_URL = "https://export.arxiv.org/api/query"
_WIKIPEDIA_SUMMARY_URL = "https://es.wikipedia.org/api/rest_v1/page/summary/{title}"
_WIKIPEDIA_SEARCH_URL = "https://es.wikipedia.org/w/api.php"

# Palabras clave que indican tema de salud/biomedicina.
_HEALTH_KEYWORDS = (
    "salud", "médic", "medic", "enfermedad", "síntoma", "sintoma",
    "tratamiento", "fármaco", "farmaco", "medicamento", "vacuna",
    "cáncer", "cancer", "diabetes", "hipertensión", "hipertension",
    "covid", "virus", "bacteria", "infección", "infeccion",
    "dolor", "terapia", "cirugía", "cirugia", "diagnóstico",
    "diagnostico", "epidemiolog", "clínic", "clinic", "paciente",
    "dosis", "síndrome", "sindrome", "patolog", "inmunolog",
    "nutrición", "nutricion", "psicolog", "psiquiatr", "embarazo",
    "estudio clínico", "estudio clinico", "ensayo clínico",
    "ensayo clinico", "paper", "artículo científico",
    "articulo cientifico", "investigación médica",
    "investigacion medica", "evidencia científica",
    "evidencia cientifica",
)

# Palabras clave que indican tema científico/técnico.
_SCIENCE_KEYWORDS = (
    "paper", "artículo científico", "articulo cientifico",
    "investigación", "investigacion", "estudio", "ciencia",
    "científic", "cientific", "física", "fisica", "química",
    "quimica", "biología", "biologia", "astronomía", "astronomia",
    "matemática", "matematica", "algoritmo", "arxiv", "preprint",
    "teorema", "experimento", "hipótesis", "hipotesis",
    "neurociencia", "genética", "genetica", "cuántic", "cuantic",
)

# Palabras clave que indican tema tecnológico / open source.
_TECH_KEYWORDS = (
    "open source", "open-source", "opensource", "código abierto",
    "codigo abierto", "github", "gitlab", "mit", "apache",
    "licencia", "licencias", "repositorio", "repo", "framework",
    "librería", "libreria", "biblioteca", "sdk", "api", "cli",
    "docker", "kubernetes", "linux", "gnu", "kernel", "rust",
    "python", "javascript", "typescript", "golang", "java",
    "c++", "node", "npm", "pypi", "crates.io", "mozilla",
    "w3c", "ietf", "rfc", "estándar", "estandar", "protocolo",
    "seguridad", "vulnerabilidad", "cve", "parche", "commit",
    "pull request", "issue", "release", "versión", "version",
    "documentación", "documentacion", "docs", "tutorial",
    "benchmark", "rendimiento", "compilador", "intérprete",
    "interprete", "sistema operativo", "nube", "cloud",
    "devops", "ci/cd", "microservicio", "microservicios",
)
```

ai/web_search.py
```python
<<<<<<< SEARCH
def _looks_like_science_query(query: str) -> bool:
    lowered = query.lower()
    return any(kw in lowered for kw in _SCIENCE_KEYWORDS)


def _looks_like_health_query(query: str) -> bool:
    lowered = query.lower()
    return any(kw in lowered for kw in _HEALTH_KEYWORDS)


def _looks_like_science_query(query: str) -> bool:
    lowered = query.lower()
    return any(kw in lowered for kw in _SCIENCE_KEYWORDS)


@dataclass
class _Source:
    """Resultado normalizado de una fuente."""

    title: str
    body: str
    href: str
    source: str = ""
    date: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "title": self.title,
            "body": self.body,
            "href": self.href,
            "source": self.source,
            "date": self.date,
        }

# Fetch de páginas
_FETCH_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_FETCH_MAX_BYTES = 512 * 1024  # 512 KB por página
_FETCH_RETRIES = 2
_FETCH_BACKOFF_S = 0.6
_CIRCUIT_FAILURES = 3
_CIRCUIT_SECONDS = 300

# Caché de páginas fetcheadas (clave: URL normalizada).
_page_cache: TTLCache[str] = TTLCache(
    ttl_seconds=settings.web_fetch_cache_minutes * 60
)
# Circuit breaker por host.
_host_failures: dict[str, int] = {}
_host_skip_until: dict[str, float] = {}

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style|noscript|nav|footer|header|aside)[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HEADING_RE = re.compile(
    r"<h[1-3][^>]*>(.*?)</h[1-3]>", re.IGNORECASE | re.DOTALL
)
_ARTICLE_RE = re.compile(
    r"<article[^>]*>(.*?)</article>", re.IGNORECASE | re.DOTALL
)
_MAIN_RE = re.compile(r"<main[^>]*>(.*?)</main>", re.IGNORECASE | re.DOTALL)

# Palabras clave que sugieren que la pregunta necesita información fresca.
# Heurística simple: si aparece alguna, se dispara la búsqueda web.
_FRESH_KEYWORDS = (
    "hoy",
    "ahora",
    "actual",
    "actualmente",
    "último",
    "ultimo",
    "última",
    "ultima",
    "reciente",
    "recientes",
    "noticia",
    "noticias",
    "precio",
    "precios",
    "cotización",
    "cotizacion",
    "clima",
    "tiempo",
    "temperatura",
    "versión",
    "version",
    "lanzamiento",
    "estreno",
    "2024",
    "2025",
    "2026",
    "quién ganó",
    "quien gano",
    "resultado",
    "resultados",
    "marcador",
    "elecciones",
    "dólar",
    "dolar",
    "euro",
    "bitcoin",
    "bolsa",
    "acción",
    "accion",
)

# Frases que piden explícitamente buscar/investigar en internet.
# Se detectan como subcadena (case-insensitive) en el texto del usuario.
_SEARCH_PHRASES = (
    "busca en internet",
    "buscar en internet",
    "búscame en internet",
    "buscame en internet",
    "busca en la web",
    "buscar en la web",
    "busca en google",
    "buscar en google",
    "realiza una búsqueda",
    "realiza una busqueda",
    "realizar una búsqueda",
    "realizar una busqueda",
    "haz una búsqueda",
    "haz una busqueda",
    "hacer una búsqueda",
    "hacer una busqueda",
    "puedes buscar",
    "puedes hacer una búsqueda",
    "puedes hacer una busqueda",
    "puedes investigar",
    "investiga en internet",
    "investigar en internet",
    "investiga en la web",
    "investigar en la web",
    "investiga sobre",
    "investigar sobre",
    "búscalo en internet",
    "búscalo en la web",
    "buscame",
    "búscame",
    "busca información",
    "busca informacion",
    "busca datos",
    "busca sobre",
    "buscar sobre",
    "consulta en internet",
    "consultar en internet",
    "consulta en la web",
    "consultar en la web",
    "checa en internet",
    "revisa en internet",
    "averigua en internet",
    "averiguar en internet",
    "indaga en internet",
    "indagar en internet",
    "encuentra información",
    "encuentra informacion",
    "encuentra en internet",
    "encuentra en la web",
    "dame información sobre",
    "dame informacion sobre",
    "quiero que busques",
    "necesito que busques",
    "necesito que investigues",
    "puedes consultar",
    "puedes averiguar",
    "puedes checar",
    "puedes revisar",
    "puedes encontrar",
    "puedes darme información",
    "puedes darme informacion",
)
```

ai/web_search.py
```python
<<<<<<< SEARCH
def needs_web_search(text: str) -> bool:
    """Heurística: True si el texto parece requerir información actual."""
    lowered = text.lower()
    if any(kw in lowered for kw in _FRESH_KEYWORDS):
        return True
    # Fechas tipo "diciembre 2026" o "de diciembre de 2026".
    if _MONTH_YEAR_RE.search(text):
        return True
    return False


# Meses en español para detectar preguntas con fecha ("diciembre 2026").
_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "setiembre", "octubre",
    "noviembre", "diciembre",
)
_MONTH_YEAR_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(?:de\s+)?(20\d{2})\b",
    re.IGNORECASE,
)


def needs_web_search(text: str) -> bool:
    """Heurística: True si el texto parece requerir información actual."""
    lowered = text.lower()
    if any(kw in lowered for kw in _FRESH_KEYWORDS):
        return True
    # Fechas tipo "diciembre 2026" o "de diciembre de 2026".
    if _MONTH_YEAR_RE.search(text):
        return True
    return False


# Palabras de relleno que no aportan tema a una consulta de noticias.
_FILLER_WORDS = {
    "una", "un", "unos", "unas", "el", "la", "los", "las", "de", "del",
    "que", "qué", "cual", "cuál", "como", "cómo", "cuando", "cuándo",
    "reciente", "recientes", "nueva", "nuevo", "nuevas", "nuevos",
    "actual", "actuales", "hoy", "ahora", "última", "ultima", "últimas",
    "ultimas", "último", "ultimo", "últimos", "ultimos", "hora",
    "noticia", "noticias", "news", "dime", "dame", "muéstrame",
    "muestrame", "enséñame", "ensename", "cuéntame", "cuentame",
    "busca", "buscar", "encuentra", "quiero", "ver", "saber",
    "sobre", "acerca", "algo", "algunas", "algunos", "por", "favor",
    "favor", "me", "te", "se", "lo", "le", "y", "o", "a", "en", "con",
}

# Palabras que indican que el usuario quiere noticias (no un tema concreto).
_NEWS_HINTS = (
    "noticia", "noticias", "última hora", "ultima hora",
    "últimas noticias", "ultimas noticias", "actualidad",
    "qué pasa", "que pasa", "novedades", "titulares",
)


def _looks_like_news_query(query: str) -> bool:
    """True si la consulta pide noticias genéricas (no un tema concreto)."""
    lowered = query.lower()
    if not any(h in lowered for h in _NEWS_HINTS):
        return False
    # Si además hay un tema sustantivo (más allá de relleno), no es genérica.
    tokens = re.findall(r"[a-záéíóúñü]+", lowered)
    meaningful = [t for t in tokens if t not in _FILLER_WORDS and len(t) > 2]
    return len(meaningful) == 0


def _strip_filler(query: str) -> str:
    """Quita palabras de relleno para quedarse con el tema real."""
    tokens = re.findall(r"[A-Za-zÁÉÍÓÚÑÜáéíóúñü0-9]+", query)
    kept = [t for t in tokens if t.lower() not in _FILLER_WORDS]
    return " ".join(kept).strip()


def _enrich_query(query: str) -> str:
    """Limpia la consulta y añade la fecha si es genérica.

    - Quita relleno ('una noticia reciente' -> '').
    - Si queda vacío, usa 'última hora' + fecha para forzar resultados frescos.
    - Si ya incluye un año, no toca.
    """
    q = query.strip()
    if not q:
        return q
    if re.search(r"\b20\d{2}\b", q):
        return q

    cleaned = _strip_filler(q)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if not cleaned:
        # Consulta genérica de noticias: usar término de actualidad + fecha.
        return f"última hora {today}"
    if len(cleaned.split()) <= 2:
        return f"{cleaned} {today}"
    return cleaned


async def search_results(
    query: str, max_results: int = _MAX_RESULTS
) -> list[dict[str, str]]:
    """Devuelve resultados web estructurados (title, body, href, source, date).

    Enruta según el tema:
    - Salud: PubMed + Europe PMC (resúmenes de papers) + web.
    - Ciencia: arXiv + web.
    - Noticias genéricas: DDG news.
    - General: DDG web + Wikipedia.

    No lanza excepción: si una fuente falla, se usan las demás.
    """
    is_news = _looks_like_news_query(query)
    is_health = _looks_like_health_query(query)
    is_science = _looks_like_science_query(query)
    is_tech = _looks_like_tech_query(query)
    enriched = _enrich_query(query)

    # Lanzamos las fuentes relevantes en paralelo.
    tasks: list[asyncio.Future] = []
    if is_health:
        tasks.append(asyncio.create_task(_search_pubmed(enriched, max_results)))
        tasks.append(asyncio.create_task(_search_europepmc(enriched, max_results)))
    if is_science and not is_health:
        tasks.append(asyncio.create_task(_search_arxiv(enriched, max_results)))
    if is_tech:
        tasks.append(asyncio.create_task(_search_github(enriched, max_results)))
        tasks.append(asyncio.create_task(_search_mit(enriched, max_results)))
    if is_news:
        tasks.append(asyncio.create_task(_search_ddg_news(enriched, max_results)))
    # La web general siempre como respaldo (o fuente principal si no hay tema).
    tasks.append(asyncio.create_task(_search_ddg_web(enriched, max_results)))
    if not is_health and not is_science and not is_news and not is_tech:
        tasks.append(asyncio.create_task(_search_wikipedia(enriched, max_results)))

    results = await asyncio.gather(*tasks, return_exceptions=True)

    merged: list[_Source] = []
    seen_urls: set[str] = set()
    for res in results:
        if isinstance(res, Exception):
            logger.info("Fuente de búsqueda falló: %s", res)
            continue
        for src in res:
            key = src.href or src.title
            if not key or key in seen_urls:
                continue
            seen_urls.add(key)
            merged.append(src)

    # Prioriza fuentes académicas/técnicas si el tema lo es.
    if is_health or is_science or is_tech:
        merged.sort(key=_source_priority, reverse=True)

    return [s.to_dict() for s in merged[: max_results * 2]]
```

ai/web_search.py
```python
<<<<<<< SEARCH
def _source_priority(src: _Source) -> int:
    """Puntúa fuentes: papers > wikipedia > web genérica."""
    name = (src.source or "").lower()
    if "pubmed" in name or "europe pmc" in name or "arxiv" in name:
        return 3
    if "wikipedia" in name:
        return 2
    return 1


def _source_priority(src: _Source) -> int:
    """Puntúa fuentes: papers > wikipedia > web genérica."""
    name = (src.source or "").lower()
    if "pubmed" in name or "europe pmc" in name or "arxiv" in name:
        return 3
    if "wikipedia" in name:
        return 2
    return 1


async def _search_ddg_web(query: str, max_results: int) -> list[_Source]:
    try:
        raw = await asyncio.wait_for(
            asyncio.to_thread(_search_sync, query, max_results),
            timeout=_TIMEOUT_S,
        )
    except Exception:
        logger.exception("Búsqueda web DDG falló para %r", query)
        return []
    return [_ddg_to_source(item) for item in raw if item]


async def _search_ddg_news(query: str, max_results: int) -> list[_Source]:
    try:
        raw = await asyncio.wait_for(
            asyncio.to_thread(_search_news_sync, query, max_results),
            timeout=_TIMEOUT_S,
        )
    except Exception:
        logger.exception("Búsqueda de noticias DDG falló para %r", query)
        return []
    return [_ddg_to_source(item) for item in raw if item]


def _ddg_to_source(item: dict) -> _Source:
    return _Source(
        title=(item.get("title") or "").strip(),
        body=(item.get("body") or "").strip(),
        href=(item.get("href") or item.get("url") or "").strip(),
        source=(item.get("source") or "").strip(),
        date=(item.get("date") or "").strip(),
    )


async def _search_pubmed(query: str, max_results: int) -> list[_Source]:
    """Busca en PubMed y devuelve resúmenes de los artículos más relevantes."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
    headers = {"User-Agent": _API_USER_AGENT}
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1) Buscar IDs.
            params = {
                "db": "pubmed",
                "term": query,
                "retmode": "json",
                "retmax": str(max_results),
                "sort": "relevance",
            }
            async with session.get(
                _PUBMED_SEARCH_URL, params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
            ids = data.get("esearchresult", {}).get("idlist", [])
            if not ids:
                return []

            # 2) Resúmenes.
            params2 = {
                "db": "pubmed",
                "id": ",".join(ids),
                "retmode": "json",
            }
            async with session.get(
                _PUBMED_SUMMARY_URL, params=params2, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data2 = await resp.json()
    except Exception:
        logger.exception("PubMed falló para %r", query)
        return []

    result = data2.get("result", {})
    sources: list[_Source] = []
    for pmid in ids:
        item = result.get(pmid)
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        if not title:
            continue
        authors = item.get("authors") or []
        first_author = authors[0].get("name") if authors else ""
        journal = item.get("fulljournalname") or item.get("source") or ""
        pubdate = item.get("pubdate") or ""
        body_parts = []
        if first_author:
            body_parts.append(f"{first_author} et al.")
        if journal:
            body_parts.append(journal)
        if pubdate:
            body_parts.append(pubdate)
        sources.append(
            _Source(
                title=title,
                body=" · ".join(body_parts),
                href=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                source="PubMed",
                date=pubdate,
            )
        )
    return sources


async def _search_europepmc(query: str, max_results: int) -> list[_Source]:
    """Busca en Europe PMC (incluye resúmenes de muchos papers)."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
    headers = {"User-Agent": _API_USER_AGENT}
    params = {
        "query": query,
        "format": "json",
        "pageSize": str(max_results),
        "resultType": "core",
    }
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                _EUROPEPMC_URL, params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
    except Exception:
        logger.exception("Europe PMC falló para %r", query)
        return []

    sources: list[_Source] = []
    for item in data.get("resultList", {}).get("result", []):
        title = (item.get("title") or "").strip()
        if not title:
            continue
        abstract = (item.get("abstractText") or "").strip()
        if len(abstract) > 400:
            abstract = abstract[:400] + "…"
        journal = item.get("journalTitle") or item.get("bookOrReportDetails", {}).get("publisher") or ""
        pubdate = item.get("firstPublicationDate") or item.get("pubYear") or ""
        doi = item.get("doi") or ""
        pmid = item.get("pmid") or ""
        if pmid:
            href = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        elif doi:
            href = f"https://doi.org/{doi}"
        else:
            href = ""
        body_parts = []
        if journal:
            body_parts.append(journal)
        if pubdate:
            body_parts.append(pubdate)
        if abstract:
            body_parts.append(abstract)
        sources.append(
            _Source(
                title=title,
                body=" · ".join(body_parts),
                href=href,
                source="Europe PMC",
                date=pubdate,
            )
        )
    return sources


async def _search_arxiv(query: str, max_results: int) -> list[_Source]:
    """Busca preprints en arXiv (Atom XML)."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
    headers = {"User-Agent": _API_USER_AGENT}
    params = {
        "search_query": f"all:{query}",
        "start": "0",
        "max_results": str(max_results),
        "sortBy": "relevance",
    }
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                _ARXIV_URL, params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                xml = await resp.text()
    except Exception:
        logger.exception("arXiv falló para %r", query)
        return []

    # Parseo simple con regex (evita dependencia de feedparser).
    entries = re.findall(r"<entry>(.*?)</entry>", xml, re.DOTALL)
    sources: list[_Source] = []
    for entry in entries:
        title_m = re.search(r"<title>(.*?)</title>", entry, re.DOTALL)
        summary_m = re.search(r"<summary>(.*?)</summary>", entry, re.DOTALL)
        id_m = re.search(r"<id>(.*?)</id>", entry, re.DOTALL)
        pub_m = re.search(r"<published>(.*?)</published>", entry, re.DOTALL)
        if not title_m:
            continue
        title = _WS_RE.sub(" ", title_m.group(1)).strip()
        summary = _WS_RE.sub(" ", summary_m.group(1)).strip() if summary_m else ""
        if len(summary) > 400:
            summary = summary[:400] + "…"
        href = id_m.group(1).strip() if id_m else ""
        pubdate = pub_m.group(1).strip()[:10] if pub_m else ""
        sources.append(
            _Source(
                title=title,
                body=summary,
                href=href,
                source="arXiv",
                date=pubdate,
            )
        )
    return sources


async def _search_github(query: str, max_results: int) -> list[_Source]:
    """Busca repositorios en GitHub (API pública, sin clave)."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
    headers = {
        "User-Agent": _API_USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    params = {
        "q": query,
        "sort": "stars",
        "order": "desc",
        "per_page": str(max_results),
    }
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://api.github.com/search/repositories",
                params=params,
                headers=headers,
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
    except Exception:
        logger.exception("GitHub falló para %r", query)
        return []

    sources: list[_Source] = []
    for item in data.get("items", []):
        full_name = item.get("full_name") or ""
        if not full_name:
            continue
        desc = (item.get("description") or "").strip()
        stars = item.get("stargazers_count") or 0
        lang = item.get("language") or ""
        license_info = item.get("license") or {}
        license_name = license_info.get("spdx_id") or license_info.get("name") or ""
        body_parts = []
        if desc:
            body_parts.append(desc)
        meta = []
        if lang:
            meta.append(lang)
        if license_name and license_name != "NOASSERTION":
            meta.append(license_name)
        if stars:
            meta.append(f"★ {stars}")
        if meta:
            body_parts.append(" · ".join(meta))
        sources.append(
            _Source(
                title=full_name,
                body=" · ".join(body_parts),
                href=item.get("html_url") or "",
                source="GitHub",
                date=(item.get("updated_at") or "")[:10],
            )
        )
    return sources


async def _search_mit(query: str, max_results: int) -> list[_Source]:
    """Busca en el sitio del MIT (ocw.mit.edu y mit.edu) vía DDG site:."""
    try:
        raw = await asyncio.wait_for(
            asyncio.to_thread(
                _search_sync, f"site:mit.edu {query}", max_results
            ),
            timeout=_TIMEOUT_S,
        )
    except Exception:
        logger.exception("Búsqueda MIT falló para %r", query)
        return []
    sources: list[_Source] = []
    for item in raw:
        src = _ddg_to_source(item)
        if not src.href:
            continue
        src.source = "MIT"
        sources.append(src)
    return sources


async def _search_wikipedia(query: str, max_results: int) -> list[_Source]:
```

ai/web_search.py
```python
<<<<<<< SEARCH
async def fetch_page_text(url: str) -> str:
    """Busca artículos en Wikipedia en español y devuelve sus resúmenes."""
    timeout = aiohttp.ClientTimeout(total=_TIMEOUT_S)
    headers = {"User-Agent": _API_USER_AGENT}
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": str(max_results),
        "format": "json",
    }
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                _WIKIPEDIA_SEARCH_URL, params=params, headers=headers
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
            hits = data.get("query", {}).get("search", [])
            sources: list[_Source] = []
            for hit in hits:
                title = hit.get("title") or ""
                if not title:
                    continue
                # Resumen del artículo.
                summary_url = _WIKIPEDIA_SUMMARY_URL.format(
                    title=quote(title.replace(" ", "_"))
                )
                try:
                    async with session.get(
                        summary_url, headers=headers
                    ) as sresp:
                        if sresp.status != 200:
                            continue
                        sdata = await sresp.json()
                except Exception:
                    continue
                extract = (sdata.get("extract") or "").strip()
                if len(extract) > 400:
                    extract = extract[:400] + "…"
                sources.append(
                    _Source(
                        title=title,
                        body=extract,
                        href=sdata.get("content_urls", {})
                        .get("desktop", {})
                        .get("page", "")
                        or f"https://es.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}",
                        source="Wikipedia",
                    )
                )
            return sources
    except Exception:
        logger.exception("Wikipedia falló para %r", query)
        return []


async def search_context(query: str, max_results: int = _MAX_RESULTS) -> str:
    """Devuelve un bloque de texto con los resultados web para inyectar en el prompt.

    - Si la consulta es de noticias genéricas, usa el endpoint de noticias de
      DDG (devuelve artículos reales con título, fuente y fecha).
    - Si no, usa la búsqueda web normal.
    - Si el fetch está habilitado, añade un extracto del contenido real de las
      páginas más relevantes.

    Lanza excepción si la búsqueda falla; el llamador decide cómo degradar.
    """
    items = await search_results(query, max_results)
    if not items:
        return ""

    # Fetch en paralelo de las primeras N páginas (si está habilitado).
    # Se prefieren URLs de artículo (con ruta) sobre portadas ("/").
    excerpts: dict[str, str] = {}
    if settings.web_fetch_enabled and settings.web_fetch_max_pages > 0:
        candidates = [it["href"] for it in items if it["href"]]
        candidates.sort(key=_url_specificity, reverse=True)
        urls = candidates[: settings.web_fetch_max_pages]
        if urls:
            results = await asyncio.gather(
                *(fetch_page_text(u) for u in urls),
                return_exceptions=True,
            )
            for url, res in zip(urls, results):
                if isinstance(res, str) and res:
                    excerpts[url] = res

    lines: list[str] = []
    for i, item in enumerate(items, start=1):
        header = f"[{i}] {item['title']}"
        meta_parts: list[str] = []
        if item.get("source"):
            meta_parts.append(item["source"])
        if item.get("date"):
            meta_parts.append(item["date"])
        if meta_parts:
            header += f" ({' · '.join(meta_parts)})"
        block = f"{header}\n{item['body']}\n{item['href']}".strip()
        excerpt = excerpts.get(item["href"])
        if excerpt:
            block += f"\n--- Extracto de la página ---\n{excerpt}"
        lines.append(block)
    return "\n\n".join(lines)


async def fetch_page_text(url: str) -> str:
    """Descarga una URL y devuelve texto plano (título + cuerpo) o '' si falla.

    - Respeta el circuit breaker por host.
    - Usa caché TTL por URL.
    - Timeout y reintentos cortos.
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""

    cached = _page_cache.get(url)
    if cached is not None:
        return cached

    host = (urlparse(url).hostname or "").lower()
    if host and _is_host_skipped(host):
        return ""

    text = await _fetch_with_retries(url)
    if text:
        _page_cache.set(url, text)
        if host:
            _record_host_success(host)
    elif host:
        _record_host_failure(host)
    return text


async def _fetch_with_retries(url: str) -> str:
    timeout = aiohttp.ClientTimeout(total=settings.web_fetch_timeout_s)
    headers = {
        "User-Agent": _FETCH_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    }
    last_exc: Exception | None = None
    for attempt in range(_FETCH_RETRIES + 1):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as resp:
                    if resp.status >= 400:
                        raise aiohttp.ClientResponseError(
                            resp.request_info,
                            resp.history,
                            status=resp.status,
                        )
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "html" not in ctype and "text" not in ctype:
                        return ""
                    raw = await resp.content.read(_FETCH_MAX_BYTES)
                    html = raw.decode("utf-8", errors="ignore")
                    return _extract_text(html)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt < _FETCH_RETRIES:
                await asyncio.sleep(_FETCH_BACKOFF_S * (attempt + 1))
                continue
    logger.info("Fetch falló para %s: %s", url, last_exc)
    return ""


def _extract_text(html: str) -> str:
    """Extrae título + titulares + texto plano del HTML.

    Prioriza el contenido real (article/main) y los encabezados h1-h3, que
    suelen ser los titulares de las noticias. Trunca a web_fetch_max_chars.
    """
    title_match = _TITLE_RE.search(html)
    title = _WS_RE.sub(" ", title_match.group(1)).strip() if title_match else ""

    # 1) Titulares: encabezados h1-h3 (lo más útil en portadas de noticias).
    headings: list[str] = []
    for m in _HEADING_RE.finditer(html):
        h = _WS_RE.sub(" ", _TAG_RE.sub(" ", m.group(1))).strip()
        if h and h not in headings:
            headings.append(h)

    # 2) Cuerpo: preferir <article>, luego <main>, luego todo el documento.
    body_html = html
    article_match = _ARTICLE_RE.search(html)
    if article_match:
        body_html = article_match.group(1)
    else:
        main_match = _MAIN_RE.search(html)
        if main_match:
            body_html = main_match.group(1)

    cleaned = _SCRIPT_STYLE_RE.sub(" ", body_html)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()

    limit = settings.web_fetch_max_chars
    parts: list[str] = []
    if title:
        parts.append(title)
    if headings:
        # Los titulares son lo más valioso: van primero y con tope propio.
        head_block = "\n".join(f"• {h}" for h in headings[:15])
        parts.append(head_block)
    if cleaned:
        parts.append(cleaned)

    text = "\n".join(parts).strip()
    return text[:limit]


def _url_specificity(url: str) -> int:
    """Heurística: URLs de artículo (ruta larga) puntúan más que portadas."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return 0
    path = (parsed.path or "").strip("/")
    if not path:
        return 0
    # Más segmentos y más longitud => más probable que sea un artículo.
    return len(path) + path.count("/") * 10


def _is_host_skipped(host: str) -> bool:
    return time.monotonic() < _host_skip_until.get(host, 0.0)


def _record_host_failure(host: str) -> None:
    count = _host_failures.get(host, 0) + 1
    _host_failures[host] = count
    if count >= _CIRCUIT_FAILURES:
        _host_skip_until[host] = time.monotonic() + _CIRCUIT_SECONDS
        logger.warning(
            "Fetch: host %s en pausa %ss tras %d fallos",
            host,
            _CIRCUIT_SECONDS,
            count,
        )


def _record_host_success(host: str) -> None:
    _host_failures.pop(host, None)
    _host_skip_until.pop(host, None)


def _search_sync(query: str, max_results: int) -> list[dict]:
    # ddgs es bloqueante: se ejecuta en un hilo aparte.
    return DDGS().text(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )


def _search_news_sync(query: str, max_results: int) -> list[dict]:
    """Búsqueda en el endpoint de noticias de DDG (artículos reales con fecha)."""
    return DDGS().news(
        query=query,
        safesearch="moderate",
        max_results=max_results,
        backend="auto",
    )
