"""Índice BM25 de libros locales en data/knowledge/libros/."""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub
from rank_bm25 import BM25Okapi

from ai import estado

logger = logging.getLogger(__name__)

_LIBROS_DIR = Path("data/knowledge/libros")
_CATALOGO_PATH = _LIBROS_DIR / "catalogo.json"
_ESTADO_PATH = Path("data/estado.json")
_CHUNK_TARGET = 1800
_CHUNK_MAX = 2600
# Solapamiento entre fragmentos consecutivos para no cortar diálogos.
_CHUNK_OVERLAP = 300
# Si un archivo tiene menos líneas en blanco que este umbral, se asume texto
# con saltos de línea duros y se parte por frases en lugar de por párrafos.
_MIN_BLANK_LINES = 3

# Umbral mínimo de score BM25 para aceptar un fragmento como coincidencia.
# Un score de 0.0 significa que NINGÚN token de la consulta aparece en el
# fragmento; se rechaza siempre. Ajustar al alza si los datos reales muestran
# que consultas legítimas puntúan muy bajo (ver script de diagnóstico).
_MIN_SCORE = 0.0

# Tope de fragmentos devueltos (hits + vecinos) para no explotar el contexto.
_MAX_FRAGMENTOS_DEVUELTOS = 12

# Estado del índice en memoria.
_bm25: BM25Okapi | None = None
_chunks: list[tuple[str, int, str]] = []  # (libro, n_fragmento, texto)
_chunks_norm: list[str] = []  # texto normalizado (con stemming) de cada fragmento

# Códigos ISO 639-1 -> nombre del idioma en español.
_IDIOMAS_ES: dict[str, str] = {
    "en": "inglés",
    "es": "español",
    "fr": "francés",
    "de": "alemán",
    "it": "italiano",
    "pt": "portugués",
    "ru": "ruso",
    "ja": "japonés",
    "zh": "chino",
    "la": "latín",
    "el": "griego",
    "ar": "árabe",
    "nl": "neerlandés",
    "sv": "sueco",
    "pl": "polaco",
}


def _idioma_a_espanol(codigo: str) -> str:
    """Convierte un código de idioma (en, es, fr...) a su nombre en español.

    Acepta también variantes tipo 'en-US' o 'eng'. Si no se reconoce,
    devuelve el código tal cual.
    """
    if not codigo:
        return ""
    base = codigo.strip().lower().replace("_", "-").split("-")[0]
    if base in _IDIOMAS_ES:
        return _IDIOMAS_ES[base]
    # Códigos ISO 639-2/3 frecuentes.
    alias = {"eng": "en", "spa": "es", "fra": "fr", "fre": "fr", "deu": "de",
             "ger": "de", "ita": "it", "por": "pt", "lat": "la"}
    if base in alias:
        return _IDIOMAS_ES[alias[base]]
    return codigo.strip()


def biblioteca_activa() -> bool:
    """True si la biblioteca local está activada.

    Lee data/estado.json (clave "biblioteca") vía ai.estado. Si la clave no
    existe, usa la variable de entorno BIBLIOTECA_ACTIVA (default "1").
    """
    valor = estado.leer("biblioteca", None)
    if valor is not None:
        return bool(valor)
    env = os.getenv("BIBLIOTECA_ACTIVA", "1").strip().lower()
    return env not in ("0", "false", "no", "off", "")


def set_biblioteca(valor: bool) -> None:
    """Guarda el estado de la biblioteca en data/estado.json (fusionando claves)."""
    estado.guardar("biblioteca", bool(valor))
    logger.info("Biblioteca local %s.", "activada" if valor else "desactivada")


def cargar_catalogo() -> dict[str, dict[str, str]]:
    """Lee data/knowledge/libros/catalogo.json si existe.

    Devuelve un dict {stem: {titulo, autor, idioma, descripcion}}. Si el
    archivo no existe o está mal formado, devuelve {} (nunca lanza).
    """
    try:
        if not _CATALOGO_PATH.is_file():
            return {}
        data = json.loads(_CATALOGO_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            logger.warning("catalogo.json no es un objeto; se ignora.")
            return {}
        limpio: dict[str, dict[str, str]] = {}
        for clave, valor in data.items():
            if not isinstance(valor, dict):
                continue
            limpio[str(clave)] = {
                "titulo": str(valor.get("titulo") or ""),
                "autor": str(valor.get("autor") or ""),
                "idioma": str(valor.get("idioma") or ""),
                "descripcion": str(valor.get("descripcion") or ""),
            }
        return limpio
    except Exception as exc:
        logger.warning("No se pudo leer catalogo.json: %s", exc)
        return {}


def listar_libros_info() -> list[dict[str, str]]:
    """Devuelve la info de cada libro en data/knowledge/libros/.

    Cada entrada tiene al menos 'stem' (nombre del archivo sin extensión) y
    'titulo'. Si el libro está en catalogo.json, se añaden autor, idioma y
    descripcion. Si no, 'titulo' es el stem y los demás campos van vacíos.
    """
    try:
        if not _LIBROS_DIR.is_dir():
            return []
        catalogo = cargar_catalogo()
        resultado: list[dict[str, str]] = []
        for p in sorted(_LIBROS_DIR.iterdir()):
            if not p.is_file() or p.suffix.lower() not in (".txt", ".epub"):
                continue
            stem = p.stem
            meta = catalogo.get(stem, {})
            resultado.append(
                {
                    "stem": stem,
                    "titulo": meta.get("titulo") or stem,
                    "autor": meta.get("autor") or "",
                    "idioma": meta.get("idioma") or "",
                    "descripcion": meta.get("descripcion") or "",
                }
            )
        return resultado
    except OSError as exc:
        logger.warning("No se pudo listar libros: %s", exc)
        return []


def _normalizar(texto: str) -> str:
    """Minúsculas y sin acentos para tokenizar de forma consistente."""
    nfkd = unicodedata.normalize("NFKD", texto)
    sin_acentos = "".join(c for c in nfkd if not unicodedata.combining(c))
    return sin_acentos.lower()


def _stem_palabra(palabra: str) -> str:
    """Stem muy simple: quita la 's' final en palabras de más de 3 letras."""
    if len(palabra) > 3 and palabra.endswith("s"):
        return palabra[:-1]
    return palabra


def norm(texto: str) -> str:
    """Normaliza para comparar citas: minúsculas, sin acentos y stem simple."""
    base = _normalizar(texto)
    return " ".join(_stem_palabra(p) for p in base.split())


def metadatos(f: Path, texto: str) -> dict[str, str]:
    """Extrae título, autor e idioma de un libro.

    - EPUB: metadatos Dublin Core vía ebooklib (title, creator, language).
    - TXT: líneas "Title:", "Author:", "Language:" del encabezado de
      Project Gutenberg. Se leen del texto ORIGINAL (antes de recortar entre
      START y END), por eso `texto` debe ser el contenido completo del archivo.
    - Fallback: el nombre del archivo (stem) como título.

    Devuelve un dict con las claves 'titulo', 'autor', 'idioma' (siempre
    presentes; cadena vacía si no se encontró). Nunca lanza.
    """
    titulo = ""
    autor = ""
    idioma = ""
    try:
        ext = f.suffix.lower()
        if ext == ".epub":
            try:
                libro = epub.read_epub(str(f))
                titulos = libro.get_metadata("DC", "title")
                if titulos:
                    titulo = str(titulos[0][0]).strip()
                creadores = libro.get_metadata("DC", "creator")
                if creadores:
                    autor = str(creadores[0][0]).strip()
                idiomas = libro.get_metadata("DC", "language")
                if idiomas:
                    idioma = str(idiomas[0][0]).strip()
            except Exception as exc:
                logger.warning("No se pudieron leer metadatos EPUB de %s: %s", f.name, exc)
        elif ext == ".txt":
            # Leer solo el encabezado (primeras ~200 líneas) del texto original.
            cabecera = "\n".join(texto.splitlines()[:200])
            m = re.search(r"^\s*Title:\s*(.+)$", cabecera, re.M | re.I)
            if m:
                titulo = m.group(1).strip()
            m = re.search(r"^\s*Author:\s*(.+)$", cabecera, re.M | re.I)
            if m:
                autor = m.group(1).strip()
            m = re.search(r"^\s*Language:\s*(.+)$", cabecera, re.M | re.I)
            if m:
                idioma = m.group(1).strip()
    except Exception as exc:
        logger.warning("Error extrayendo metadatos de %s: %s", f.name, exc)

    if not titulo:
        titulo = f.stem
    if idioma:
        idioma = _idioma_a_espanol(idioma)
    return {"titulo": titulo, "autor": autor, "idioma": idioma}


def actualizar_catalogo(nuevos: dict[str, dict[str, str]]) -> None:
    """Fusiona `nuevos` en data/knowledge/libros/catalogo.json.

    - No sobrescribe entradas existentes (usa setdefault por clave).
    - Si el archivo no existe, lo crea.
    - Si está mal formado, lo trata como vacío (no lanza).
    - Solo escribe si hay cambios reales.
    """
    try:
        existente: dict[str, Any] = {}
        if _CATALOGO_PATH.is_file():
            try:
                data = json.loads(_CATALOGO_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    existente = data
            except Exception as exc:
                logger.warning("catalogo.json mal formado; se recrea: %s", exc)
                existente = {}
        cambios = False
        for stem, meta in nuevos.items():
            if stem in existente:
                continue
            existente[stem] = {
                "titulo": meta.get("titulo", ""),
                "autor": meta.get("autor", ""),
                "idioma": meta.get("idioma", ""),
                "descripcion": meta.get("descripcion", ""),
            }
            cambios = True
        if not cambios:
            return
        _CATALOGO_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CATALOGO_PATH.write_text(
            json.dumps(existente, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info(
            "catalogo.json actualizado con %d entradas nuevas.", len(nuevos)
        )
    except Exception as exc:
        logger.warning("No se pudo actualizar catalogo.json: %s", exc)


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


def partir(texto: str) -> list[str]:
    """Parte el texto en fragmentos por párrafos (o por frases si no hay líneas en blanco).

    Punto único de troceado: lo usan tanto `construir_indice()` como
    `buscar_libros()` para que los números de fragmento coincidan siempre.
    """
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


# Alias retrocompatible.
_partir_en_fragmentos = partir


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
        texto = f.read_text(encoding="utf-8", errors="ignore")
        # Recorta el bloque de licencia de Project Gutenberg si está presente.
        m = re.search(r"\*\*\* START OF .*?\*\*\*(.*?)\*\*\* END OF", texto, re.S)
        if m:
            texto = m.group(1)
        return texto
    raise ValueError(f"Extensión no soportada: {ext}")


def leer_archivo_con_metadatos(f: Path) -> tuple[str, dict[str, str]]:
    """Lee un libro y devuelve (texto_plano, metadatos).

    Para TXT, los metadatos se extraen del texto ORIGINAL (antes de recortar
    entre START y END), porque el encabezado de Gutenberg está fuera del
    bloque de contenido.
    """
    ext = f.suffix.lower()
    if ext == ".epub":
        texto = leer_epub(f)
        return texto, metadatos(f, texto)
    if ext == ".txt":
        original = f.read_text(encoding="utf-8", errors="ignore")
        meta = metadatos(f, original)
        m = re.search(r"\*\*\* START OF .*?\*\*\*(.*?)\*\*\* END OF", original, re.S)
        texto = m.group(1) if m else original
        return texto, meta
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
        nuevos_meta: dict[str, dict[str, str]] = {}
        for ruta in rutas:
            try:
                contenido, meta = leer_archivo_con_metadatos(ruta)
            except Exception as exc:
                logger.warning(
                    "No se pudo leer %s (se omite): %s", ruta.name, exc
                )
                continue
            nuevos_meta[ruta.stem] = meta
            fragmentos = partir(contenido)
            for n, fragmento in enumerate(fragmentos, start=1):
                chunks.append((ruta.stem, n, fragmento))
            logger.info(
                "Libro %s: %d fragmentos indexados.", ruta.name, len(fragmentos)
            )
        if nuevos_meta:
            actualizar_catalogo(nuevos_meta)
        if not chunks:
            _bm25 = None
            _chunks = []
            _chunks_norm = []
            logger.info("Índice de libros vacío (sin .txt en %s).", _LIBROS_DIR)
            return 0
        corpus = [_tokenizar(texto) for _, _, texto in chunks]
        _bm25 = BM25Okapi(corpus)
        _chunks = chunks
        _chunks_norm = [norm(texto) for _, _, texto in chunks]
        logger.info("Índice de libros construido: %d fragmentos.", len(chunks))
        return len(chunks)
    except Exception as exc:
        logger.exception("Error construyendo el índice de libros: %s", exc)
        _bm25 = None
        _chunks = []
        _chunks_norm = []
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


def _vecinos(indices: list[int]) -> list[int]:
    """Añade el fragmento anterior y el siguiente de cada índice.

    Los fragmentos vecinos dan contexto (p. ej. el inicio de un diálogo que
    empieza en el fragmento anterior). Se deduplican y se ordenan por
    (libro, n) para que la lectura sea coherente.
    """
    ampliados: set[int] = set()
    for idx in indices:
        ampliados.add(idx)
        if idx - 1 >= 0:
            ampliados.add(idx - 1)
        if idx + 1 < len(_chunks):
            ampliados.add(idx + 1)
    return sorted(ampliados, key=lambda i: (_chunks[i][0], _chunks[i][1]))


def cita_valida(respuesta: str, contexto: str) -> bool:
    """True si TODAS las citas entre comillas de >=6 palabras existen en el contexto.

    - Extrae los tramos entre comillas dobles ("..."), comillas tipográficas
      (“...”) y comillas simples ('...') de la respuesta.
    - Ignora los tramos con menos de 6 palabras (citas cortas, nombres, etc.).
    - Normaliza ambos textos con `norm` (minúsculas, sin acentos) y comprueba
      que cada cita aparezca como subcadena del contexto normalizado.
    - Si no hay citas largas, devuelve True.
    """
    if not respuesta:
        return True
    patrones = [
        r'"([^"]{1,})"',
        r"“([^”]{1,})”",
        r"'([^']{1,})'",
    ]
    citas: list[str] = []
    for pat in patrones:
        for m in re.finditer(pat, respuesta):
            cita = m.group(1).strip()
            if len(cita.split()) >= 6:
                citas.append(cita)
    if not citas:
        return True
    ctx_norm = norm(contexto or "")
    for cita in citas:
        # Partir la cita por elisiones ("..." o "…") y validar cada segmento
        # de 6+ palabras por separado contra el contexto.
        segmentos = re.split(r"\.\.\.|…", cita)
        for seg in segmentos:
            seg = seg.strip()
            if len(seg.split()) < 6:
                continue
            if norm(seg) not in ctx_norm:
                return False
    return True


def _titulo_libro(stem: str) -> str:
    """Devuelve el título real del libro (catálogo) o el stem si no hay."""
    try:
        catalogo = cargar_catalogo()
        titulo = catalogo.get(stem, {}).get("titulo") or ""
        return titulo or stem
    except Exception:
        return stem


def buscar_libros(consulta: str, k: int = 6) -> tuple[str, list[str]]:
    """Devuelve (texto, ids_principales) para la consulta.

    - `k` es el número de COINCIDENCIAS (hits) a buscar, no el número de
      fragmentos devueltos: cada hit arrastra su fragmento anterior y el
      siguiente como contexto, así que el texto puede contener hasta
      `3 * k` fragmentos (con tope `_MAX_FRAGMENTOS_DEVUELTOS`).
    - `texto`: los hits + sus vecinos, en formato "[libro #n] texto".
      Vacío ("") si no hay ninguna coincidencia con score > `_MIN_SCORE`.
    - `ids_principales`: los hits por score (SIN vecinos), ordenados de
      mayor a menor score, máximo 3, con el título real del libro.
      Formato: "Título #n". Vacío si no hay coincidencias.

    Estrategia:
    1. Si la consulta tiene varios tokens, primero busca fragmentos que
       contengan TODOS los términos (cobertura completa).
    2. Completa con los mejores resultados de BM25 (con boost x3 si el
       fragmento contiene la frase completa de la consulta normalizada).
    3. Descarta hits con score <= `_MIN_SCORE` (0.0 = ningún token de la
       consulta aparece en el fragmento).
    4. Añade el fragmento anterior y el siguiente de cada hit para dar
       contexto, con tope `_MAX_FRAGMENTOS_DEVUELTOS`.

    Nunca lanza excepciones.
    """
    try:
        if _bm25 is None or not _chunks:
            return "ERROR: no hay libros indexados.", []
        tokens = _tokenizar(consulta or "")
        if not tokens:
            return "ERROR: consulta vacía.", []
        k = max(1, min(int(k), len(_chunks)))

        indices: list[int] = []
        vistos: set[int] = set()

        # 1) Cobertura completa (todos los términos en el mismo fragmento).
        for idx in _buscar_por_cobertura(tokens, k):
            if idx not in vistos:
                indices.append(idx)
                vistos.add(idx)

        # 2) Rellenar con BM25 hasta k, con boost x3 si el fragmento contiene
        #    la frase completa de la consulta normalizada (2+ palabras).
        scores = _bm25.get_scores(tokens)
        if len(indices) < k:
            frase = norm(consulta or "")
            usar_boost = len(frase.split()) >= 2
            if usar_boost:
                for i, texto_norm in enumerate(_chunks_norm):
                    if frase in texto_norm:
                        scores[i] *= 3
            ordenados = sorted(
                range(len(_chunks)), key=lambda i: scores[i], reverse=True
            )
            for idx in ordenados:
                if len(indices) >= k:
                    break
                if idx in vistos:
                    continue
                # Rechazar coincidencias sin relevancia real.
                if scores[idx] <= _MIN_SCORE:
                    break
                indices.append(idx)
                vistos.add(idx)

        # Si no hay ningún hit con score > umbral, devolver vacío.
        if not indices:
            logger.info(
                "buscar_libros consulta=%r k=%d sin coincidencias (umbral=%s)",
                consulta,
                k,
                _MIN_SCORE,
            )
            return "", []

        # Principales: los hits ordenados por score descendente (sin vecinos).
        principales = sorted(indices, key=lambda i: scores[i], reverse=True)
        ids_principales: list[str] = []
        for idx in principales[:3]:
            libro, n, _ = _chunks[idx]
            ids_principales.append(f"{_titulo_libro(libro)} #{n}")

        # 3) Añadir vecinos para dar contexto, con tope.
        indices_con_vecinos = _vecinos(indices)[:_MAX_FRAGMENTOS_DEVUELTOS]

        ids_devueltos = [
            f"{_chunks[i][0]}#{_chunks[i][1]}" for i in indices_con_vecinos
        ]
        logger.info(
            "buscar_libros consulta=%r k=%d hits=%d devueltos=%d ids=%s principales=%s",
            consulta,
            k,
            len(indices),
            len(indices_con_vecinos),
            ", ".join(ids_devueltos),
            ", ".join(ids_principales),
        )

        partes: list[str] = []
        for idx in indices_con_vecinos:
            libro, n, texto = _chunks[idx]
            partes.append(f"[{libro} #{n}] {texto.strip()}")
        return "\n\n".join(partes), ids_principales
    except Exception as exc:
        logger.exception("Error en buscar_libros: %s", exc)
        return f"ERROR: {exc}", []
