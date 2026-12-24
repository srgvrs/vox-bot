"""Herramientas adicionales del chatbot: read_url, wikipedia y calculate.

Todas devuelven texto compacto listo para el modelo y nunca lanzan
excepciones hacia el bucle de herramientas: en caso de fallo devuelven
un string que empieza por ``ERROR:``.
"""
from __future__ import annotations

import ast
import asyncio
import ipaddress
import logging
import math
import operator
import re
import socket
from typing import Any
from urllib.parse import quote, urlparse

from ai.web_search.fetch import fetch_page_text
from ai.web_search.wikipedia import (
    WikipediaError,
    get_summary,
    search_titles,
)
from chatbot.tool_types import ToolContext

logger = logging.getLogger(__name__)

# --- read_url --------------------------------------------------------------

_READ_URL_MAX_CHARS = 4000
_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".lan",
    ".home.arpa",
)


def _is_public_host_sync(host: str) -> bool:
    """True si `host` resuelve solo a IPs públicas (sin red interna)."""
    host = host.lower().rstrip(".")
    if not host or host in ("localhost", "localhost.localdomain"):
        return False
    if host.endswith(_BLOCKED_HOST_SUFFIXES):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


async def _is_safe_public_url(url: str) -> bool:
    """Valida esquema y que el host sea público y resoluble."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname or ""
    if not host:
        return False
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_is_public_host_sync, host), timeout=3.0
        )
    except (asyncio.TimeoutError, OSError):
        return False


async def read_url_handler(
    url: str,
    consulta: str | None = None,
    *,
    ctx: ToolContext | None = None,
) -> str:
    """Lee una URL pública y devuelve su texto principal."""
    url = (url or "").strip()
    if not url:
        return "ERROR: falta 'url'."
    if not url.lower().startswith(("http://", "https://")):
        return "ERROR: la URL debe empezar por http:// o https://."
    if not await _is_safe_public_url(url):
        return (
            "ERROR: URL no permitida (host interno, no resoluble o "
            "esquema inválido)."
        )
    query = (consulta or (ctx.user_text if ctx else "") or "").strip()
    try:
        texto = await fetch_page_text(
            url, query=query, max_chars=_READ_URL_MAX_CHARS
        )
    except Exception as exc:  # red de seguridad: el handler nunca lanza
        logger.warning("read_url falló para %s: %s", url, exc)
        return f"ERROR: no se pudo leer la URL ({type(exc).__name__})."
    texto = (texto or "").strip()
    if not texto:
        return f"ERROR: no se pudo extraer texto útil de {url}."
    # Formato compatible con `_collect_fuentes`: cabecera `[n] título`
    # y la URL al final del bloque.
    return f"[1] {url}\n{texto}\n{url}"


# --- wikipedia -------------------------------------------------------------


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _title_matches(query: str, title: str) -> bool:
    q = _collapse_spaces(query).lower()
    t = _collapse_spaces(title).lower()
    return bool(q and (q in t or t in q))


def _article_url(title: str) -> str:
    return "https://es.wikipedia.org/wiki/" + quote(
        title.replace(" ", "_"), safe=""
    )


async def wikipedia_handler(
    consulta: str,
    *,
    ctx: ToolContext | None = None,
) -> str:
    """Busca en Wikipedia en español y devuelve un resumen o opciones."""
    q = (consulta or "").strip()
    if not q:
        return "ERROR: falta 'consulta'."
    try:
        hits = await search_titles(q, limit=3)
    except WikipediaError as exc:
        logger.warning("Wikipedia search falló para %r: %s", q, exc)
        return f"ERROR: Wikipedia no disponible ({exc})."
    if not hits:
        return f"ERROR: sin resultados en Wikipedia para {q!r}."

    if len(hits) > 1 and not _title_matches(q, hits[0].title):
        opciones: list[str] = []
        for i, hit in enumerate(hits[:3], start=1):
            snippet = _collapse_spaces(
                re.sub(r"<[^>]+>", " ", hit.snippet or "")
            )
            bloque = f"[{i}] {hit.title}"
            if snippet:
                bloque += f"\n{snippet}"
            bloque += f"\n{_article_url(hit.title)}"
            opciones.append(bloque)
        return "\n\n".join(opciones)

    top = hits[0]
    try:
        summary = await get_summary(top.title)
    except WikipediaError as exc:
        logger.warning("Wikipedia summary falló para %r: %s", top.title, exc)
        return f"ERROR: Wikipedia no disponible ({exc})."
    if summary is None:
        return f"ERROR: no encontré el artículo {top.title!r} en Wikipedia."

    extract = _collapse_spaces(summary.extract)
    if len(extract) > 1800:
        extract = extract[:1800].rstrip() + "…"
    lineas = [f"[1] {summary.title}"]
    if summary.description:
        lineas.append(_collapse_spaces(summary.description))
    lineas.append(extract)
    lineas.append(summary.url)
    return "\n".join(lineas)


# --- calculate -------------------------------------------------------------

_MAX_EXPR_LEN = 300
_MAX_EXPONENT = 1000

_BIN_OPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_FUNCS: dict[str, Any] = {
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "log": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
    "fabs": math.fabs,
    "round": round,
    "abs": abs,
    "min": min,
    "max": max,
}
_CONSTANTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
}


def _eval_node(node: ast.AST) -> int | float:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(
            node.value, (int, float)
        ):
            raise ValueError("solo se permiten números")
        return node.value
    if isinstance(node, ast.BinOp):
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise ValueError("operador no permitido")
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(float(right)) > _MAX_EXPONENT:
            raise ValueError("exponente demasiado grande")
        return op(left, right)
    if isinstance(node, ast.UnaryOp):
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise ValueError("operador unario no permitido")
        return op(_eval_node(node.operand))
    if isinstance(node, ast.Name):
        if node.id in _CONSTANTS:
            return _CONSTANTS[node.id]
        raise ValueError(f"nombre no permitido: {node.id}")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
            raise ValueError("función no permitida")
        if node.keywords:
            raise ValueError("no se permiten argumentos con nombre")
        args = [_eval_node(arg) for arg in node.args]
        return _FUNCS[node.func.id](*args)
    raise ValueError("expresión no permitida")


def _format_number(value: int | float) -> str:
    if isinstance(value, bool):
        raise ValueError("resultado inválido")
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        raise ValueError("resultado no finito")
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.12g}"


async def calculate_handler(
    expression: str,
    *,
    ctx: ToolContext | None = None,
) -> str:
    """Evalúa una expresión matemática de forma segura."""
    expr = (expression or "").strip()
    if not expr:
        return "ERROR: falta 'expression'."
    if len(expr) > _MAX_EXPR_LEN:
        return "ERROR: expresión demasiado larga."
    try:
        tree = ast.parse(expr, mode="eval")
        value = _eval_node(tree.body)
        return f"Resultado: {_format_number(value)}"
    except ZeroDivisionError:
        return "ERROR: división entre cero."
    except (OverflowError, ValueError, TypeError, SyntaxError) as exc:
        return f"ERROR: expresión inválida ({exc})."
    except Exception as exc:  # red de seguridad: el handler nunca lanza
        logger.warning("calculate falló para %r: %s", expr, exc)
        return f"ERROR: no se pudo calcular ({type(exc).__name__})."
