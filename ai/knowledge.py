"""Índice BM25 de libros locales en data/knowledge/libros/."""
from __future__ import annotations

import logging
import unicodedata
from pathlib import Path
from typing import Any

from rank_bm25 import BM25Okapi

logger = logging.getLogger(__name__)

_LIBROS_DIR = Path("data/knowledge/libros")
_CHUNK_SIZE = 1000
_CHUNK_OVERLAP = 150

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


def _partir_en_fragmentos(texto: str) -> list[str]:
    """Parte el texto en fragmentos de ~1000 caracteres con 150 de solape."""
    if not texto:
        return []
    fragmentos: list[str] = []
    inicio = 0
    largo = len(texto)
    paso = _CHUNK_SIZE - _CHUNK_OVERLAP
    while inicio < largo:
        fin = min(inicio + _CHUNK_SIZE, largo)
        fragmentos.append(texto[inicio:fin])
        if fin >= largo:
            break
        inicio += paso
    return fragmentos


def construir_indice() -> int:
    """Reconstruye el índice BM25 desde data/knowledge/libros/.

    Devuelve el número de fragmentos indexados. No lanza excepciones.
    """
    global _bm25, _chunks
    try:
        _LIBROS_DIR.mkdir(parents=True, exist_ok=True)
        chunks: list[tuple[str, int, str]] = []
        for ruta in sorted(_LIBROS_DIR.glob("*.txt")):
            try:
                contenido = ruta.read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                logger.warning("No se pudo leer %s: %s", ruta, exc)
                continue
            for n, fragmento in enumerate(_partir_en_fragmentos(contenido), start=1):
                chunks.append((ruta.stem, n, fragmento))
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


def buscar_libros(consulta: str, k: int = 4) -> str:
    """Devuelve los k mejores fragmentos para la consulta.

    Formato: "[libro #n] texto". Nunca lanza excepciones.
    """
    try:
        if _bm25 is None or not _chunks:
            return "ERROR: no hay libros indexados."
        tokens = _tokenizar(consulta or "")
        if not tokens:
            return "ERROR: consulta vacía."
        k = max(1, min(int(k), len(_chunks)))
        indices = _bm25.get_top_n(tokens, list(range(len(_chunks))), n=k)
        partes: list[str] = []
        for idx in indices:
            libro, n, texto = _chunks[idx]
            partes.append(f"[{libro} #{n}] {texto.strip()}")
        return "\n\n".join(partes)
    except Exception as exc:
        logger.exception("Error en buscar_libros: %s", exc)
        return f"ERROR: {exc}"
