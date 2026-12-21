"""Índice BM25 de libros locales en data/knowledge/libros/."""
from __future__ import annotations

import logging
import unicodedata
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub
from rank_bm25 import BM25Okapi

logger = logging.getLogger(__name__)

_LIBROS_DIR = Path("data/knowledge/libros")
_CHUNK_TARGET = 1800
_CHUNK_MAX = 2600
# Solapamiento entre fragmentos consecutivos para no cortar diálogos.
_CHUNK_OVERLAP = 300
# Si un archivo tiene menos líneas en blanco que este umbral, se asume texto
# con saltos de línea duros y se parte por frases en lugar de por párrafos.
_MIN_BLANK_LINES = 3

# Estado del índice en memoria.
_bm25: BM25Okapi | None = None
_chunks: list[tuple[str, int, str]] = []  # (libro, n_fragmento, texto)


def _normalizar(texto: str) -> str:
    """Minúsculas y sin acentos para tokenizar de forma consistente."""
    nfkd = unicodedata.normalize("NFKD", texto)
    sin_acentos = "".join(c for c in nfkd if not unicodedata.combining(c))
    return sin_acentos.lower()


def _tokenizar(texto: str) -> list[str]:
    return _normalizar(texto).split()


def _partir_por_frases(texto: str) -> list[str]:
    """Divide un texto en frases aproximadas usando signos de puntuación."""
    import re

    piezas = re.split(r"(?<=[.!?…])\s+", texto)
    return [p.strip() for p in piezas if p.strip()]


def _cortar_bloque(bloque: str, maximo: int) -> list[str]:
    """Corta un bloque demasiado largo por frases (o por caracteres si hace falta)."""
    if len(bloque) <= maximo:
        return [bloque]
    frases = _partir_por_frases(bloque)
    if not frases:
        return [bloque[i : i + maximo] for i in range(0, len(bloque), maximo)]
    resultado: list[str] = []
    actual = ""
    for frase in frases:
        if len(frase) > maximo:
            if actual:
                resultado.append(actual)
                actual = ""
            for i in range(0, len(frase), maximo):
                resultado.append(frase[i : i + maximo])
            continue
        candidato = f"{actual} {frase}".strip() if actual else frase
        if len(candidato) <= maximo:
            actual = candidato
        else:
            if actual:
                resultado.append(actual)
            actual = frase
    if actual:
        resultado.append(actual)
    return resultado


def _agrupar_parrafos(parrafos: list[str]) -> list[str]:
    """Une párrafos consecutivos hasta ~_CHUNK_TARGET caracteres (máx. _CHUNK_MAX).

    Añade solapamiento entre fragmentos consecutivos para no cortar
    diálogos o escenas a la mitad.
    """
    fragmentos: list[str] = []
    actual = ""
    for parrafo in parrafos:
        parrafo = parrafo.strip()
        if not parrafo:
            continue
        if len(parrafo) > _CHUNK_MAX:
            if actual:
                fragmentos.append(actual)
                actual = ""
            fragmentos.extend(_cortar_bloque(parrafo, _CHUNK_MAX))
            continue
        candidato = f"{actual}\n\n{parrafo}" if actual else parrafo
        if len(candidato) <= _CHUNK_TARGET:
            actual = candidato
        elif len(candidato) <= _CHUNK_MAX and not actual:
            actual = candidato
        else:
            if actual:
                fragmentos.append(actual)
                # Solapamiento: arrastrar la cola del fragmento anterior.
                cola = actual[-_CHUNK_OVERLAP:] if len(actual) > _CHUNK_OVERLAP else actual
                actual = f"{cola}\n\n{parrafo}"
            else:
                actual = parrafo
    if actual:
        fragmentos.append(actual)
    return fragmentos


def _partir_en_fragmentos(texto: str) -> list[str]:
    """Parte el texto en fragmentos por párrafos (o por frases si no hay líneas en blanco)."""
    if not texto or not texto.strip():
        return []
    import re

    # Detectar si el archivo tiene suficientes líneas en blanco para fiarse de párrafos.
    lineas_en_blanco = len(re.findall(r"\n\s*\n", texto))
    if lineas_en_blanco < _MIN_BLANK_LINES:
        # Texto con saltos de línea duros: partir por frases y agrupar.
        frases = _partir_por_frases(texto)
        return _agrupar_parrafos(frases)
    parrafos = re.split(r"\n\s*\n", texto)
    return _agrupar_parrafos(parrafos)


def leer_epub(ruta: Path) -> str:
    """Extrae el texto de un EPUB (p, h1, h2, h3, li) unido con doble salto."""
    libro = epub.read_epub(str(ruta))
    partes: list[str] = []
    for item in libro.get_items_of_type(ITEM_DOCUMENT):
        try:
            contenido = item.get_content()
        except Exception as exc:
            logger.warning("No se pudo leer un documento de %s: %s", ruta.name, exc)
            continue
        if not contenido:
            continue
        soup = BeautifulSoup(contenido, "html.parser")
        for tag in soup.find_all(["p", "h1", "h2", "h3", "li"]):
            texto = tag.get_text(" ", strip=True)
            if texto:
                partes.append(texto)
    return "\n\n".join(partes)


def leer_archivo(f: Path) -> str:
    """Lee un .txt o .epub y devuelve su texto plano."""
    ext = f.suffix.lower()
    if ext == ".epub":
        return leer_epub(f)
    if ext == ".txt":
        import re

        texto = f.read_text(encoding="utf-8", errors="ignore")
        # Recorta el bloque de licencia de Project Gutenberg si está presente.
        m = re.search(r"\*\*\* START OF .*?\*\*\*(.*?)\*\*\* END OF", texto, re.S)
        if m:
            texto = m.group(1)
        return texto
    raise ValueError(f"Extensión no soportada: {ext}")


def construir_indice() -> int:
    """Reconstruye el índice BM25 desde data/knowledge/libros/.

    Devuelve el número de fragmentos indexados. No lanza excepciones.
    """
    global _bm25, _chunks
    try:
        _LIBROS_DIR.mkdir(parents=True, exist_ok=True)
        chunks: list[tuple[str, int, str]] = []
        rutas = sorted(
            p
            for p in _LIBROS_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in (".txt", ".epub")
        )
        for ruta in rutas:
            try:
                contenido = leer_archivo(ruta)
            except Exception as exc:
                logger.warning(
                    "No se pudo leer %s (se omite): %s", ruta.name, exc
                )
                continue
            fragmentos = _partir_en_fragmentos(contenido)
            for n, fragmento in enumerate(fragmentos, start=1):
                chunks.append((ruta.stem, n, fragmento))
            logger.info(
                "Libro %s: %d fragmentos indexados.", ruta.name, len(fragmentos)
            )
        if not chunks:
            _bm25 = None
            _chunks = []
            logger.info("Índice de libros vacío (sin .txt en %s).", _LIBROS_DIR)
            return 0
        corpus = [_tokenizar(texto) for _, _, texto in chunks]
        _bm25 = BM25Okapi(corpus)
        _chunks = chunks
        logger.info("Índice de libros construido: %d fragmentos.", len(chunks))
        return len(chunks)
    except Exception as exc:
        logger.exception("Error construyendo el índice de libros: %s", exc)
        _bm25 = None
        _chunks = []
        return 0


def _buscar_por_cobertura(tokens: list[str], k: int) -> list[int]:
    """Devuelve índices de fragmentos que contienen TODOS los tokens.

    Útil para consultas con varios nombres propios (p. ej. "Satan Beelzebub"):
    BM25 puede devolver fragmentos con solo uno de los términos, pero un
    diálogo entre dos personajes requiere ambos en el mismo fragmento.
    """
    if len(tokens) < 2:
        return []
    tokens_set = set(tokens)
    candidatos: list[tuple[int, int]] = []
    for idx, (_, _, texto) in enumerate(_chunks):
        texto_tokens = set(_tokenizar(texto))
        if tokens_set <= texto_tokens:
            # Preferir fragmentos más cortos (más densos en los términos).
            candidatos.append((len(texto), idx))
    candidatos.sort()
    return [idx for _, idx in candidatos[:k]]


def buscar_libros(consulta: str, k: int = 6) -> str:
    """Devuelve los k mejores fragmentos para la consulta.

    Estrategia:
    1. Si la consulta tiene varios tokens, primero busca fragmentos que
       contengan TODOS los términos (cobertura completa). Esto es clave para
       diálogos entre personajes (p. ej. "Satan Beelzebub").
    2. Completa con los mejores resultados de BM25.

    Formato: "[libro #n] texto". Nunca lanza excepciones.
    """
    try:
        if _bm25 is None or not _chunks:
            return "ERROR: no hay libros indexados."
        tokens = _tokenizar(consulta or "")
        if not tokens:
            return "ERROR: consulta vacía."
        k = max(1, min(int(k), len(_chunks)))

        indices: list[int] = []
        vistos: set[int] = set()

        # 1) Cobertura completa (todos los términos en el mismo fragmento).
        for idx in _buscar_por_cobertura(tokens, k):
            if idx not in vistos:
                indices.append(idx)
                vistos.add(idx)

        # 2) Rellenar con BM25 hasta k.
        if len(indices) < k:
            bm25_indices = _bm25.get_top_n(
                tokens, list(range(len(_chunks))), n=k
            )
            for idx in bm25_indices:
                if idx not in vistos:
                    indices.append(idx)
                    vistos.add(idx)
                if len(indices) >= k:
                    break

        partes: list[str] = []
        for idx in indices[:k]:
            libro, n, texto = _chunks[idx]
            partes.append(f"[{libro} #{n}] {texto.strip()}")
        return "\n\n".join(partes)
    except Exception as exc:
        logger.exception("Error en buscar_libros: %s", exc)
        return f"ERROR: {exc}"
