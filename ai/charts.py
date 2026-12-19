"""Renderizado de gráficas simples a PNG con matplotlib (backend Agg).

- Usa la API orientada a objetos (Figure + FigureCanvasAgg), no pyplot:
  pyplot mantiene estado global y no es seguro con hilos.
- El render se ejecuta en asyncio.to_thread; un Semaphore limita cuántos
  se ejecutan a la vez para no saturar CPU/RAM.
- Si el spec es inválido, render_chart devuelve None y el llamador
  responde solo con el texto (sin error al usuario).
"""
import asyncio
import json
import logging
import math
import re
import uuid
from pathlib import Path
from typing import Any

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from config import settings

logger = logging.getLogger(__name__)

# Bloque fenced que el modelo emite para pedir una gráfica.
_CHART_BLOCK_RE = re.compile(
    r"```chart\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE
)

# Palabras que activan el prompt de gráficas (sin gastar tokens siempre).
_CHART_KEYWORDS = (
    "gráfica",
    "grafica",
    "gráfico",
    "grafico",
    "chart",
    "diagrama",
    "plot",
)

_MAX_POINTS = 50
_MAX_LABEL_CHARS = 200
_MAX_TITLE_CHARS = 200
_ALLOWED_TYPES = ("bar", "line", "pie")

# Limita renders simultáneos (CPU/RAM en una laptop modesta).
_render_sem = asyncio.Semaphore(2)


def needs_chart(text: str) -> bool:
    """Heurística: True si el texto parece pedir una gráfica."""
    lowered = text.lower()
    return any(kw in lowered for kw in _CHART_KEYWORDS)


def extract_chart_spec(text: str) -> tuple[str, dict[str, Any] | None]:
    """Separa el bloque ```chart``` del texto.

    Devuelve (texto_sin_bloque, spec) o (texto_original, None) si no hay
    bloque o el JSON es inválido. Nunca lanza excepción.
    """
    match = _CHART_BLOCK_RE.search(text)
    if not match:
        return text, None
    raw = match.group(1).strip()
    try:
        spec = json.loads(raw)
    except (ValueError, TypeError):
        logger.info("Gráfica: JSON inválido, se ignora el bloque")
        return text, None
    if not isinstance(spec, dict):
        logger.info("Gráfica: spec no es un objeto, se ignora")
        return text, None
    cleaned = text[: match.start()] + text[match.end():]
    return cleaned.strip(), spec


def _validate_spec(spec: dict[str, Any]) -> dict[str, Any] | None:
    """Valida y normaliza el spec. Devuelve None si algo no cuadra."""
    kind = str(spec.get("type", "")).strip().lower()
    if kind not in _ALLOWED_TYPES:
        return None

    labels = spec.get("labels")
    values = spec.get("values")
    if not isinstance(labels, list) or not isinstance(values, list):
        return None
    if not labels or len(labels) != len(values):
        return None
    if len(labels) > _MAX_POINTS:
        return None

    clean_labels: list[str] = []
    for label in labels:
        if not isinstance(label, (str, int, float)):
            return None
        text = str(label).strip()
        if not text:
            return None
        clean_labels.append(text[:_MAX_LABEL_CHARS])

    clean_values: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        fval = float(value)
        if not math.isfinite(fval):
            return None
        clean_values.append(fval)

    if kind == "pie" and any(v < 0 for v in clean_values):
        return None

    title = str(spec.get("title", "") or "").strip()[:_MAX_TITLE_CHARS]
    xlabel = str(spec.get("xlabel", "") or "").strip()[:_MAX_LABEL_CHARS]
    ylabel = str(spec.get("ylabel", "") or "").strip()[:_MAX_LABEL_CHARS]

    return {
        "type": kind,
        "title": title,
        "xlabel": xlabel,
        "ylabel": ylabel,
        "labels": clean_labels,
        "values": clean_values,
    }


def _render_sync(spec: dict[str, Any], out_path: Path) -> None:
    """Renderiza el spec a PNG. Bloqueante: llamar desde to_thread."""
    fig = Figure(figsize=(8, 4.5), dpi=110)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    kind = spec["type"]
    labels = spec["labels"]
    values = spec["values"]

    if kind == "bar":
        ax.bar(labels, values)
        ax.set_xlabel(spec["xlabel"])
        ax.set_ylabel(spec["ylabel"])
    elif kind == "line":
        ax.plot(labels, values, marker="o")
        ax.set_xlabel(spec["xlabel"])
        ax.set_ylabel(spec["ylabel"])
    elif kind == "pie":
        ax.pie(values, labels=labels, autopct="%1.1f%%")
        ax.axis("equal")

    if spec["title"]:
        ax.set_title(spec["title"])

    fig.tight_layout()
    fig.savefig(out_path, format="png")


async def render_chart(spec: dict[str, Any]) -> Path | None:
    """Valida y renderiza el spec a un PNG en temp/. None si es inválido."""
    clean = _validate_spec(spec)
    if clean is None:
        logger.info("Gráfica: spec inválido, se ignora")
        return None

    temp_dir = settings.temp_dir
    temp_dir.mkdir(parents=True, exist_ok=True)
    out_path = temp_dir / f"chart_{uuid.uuid4().hex}.png"

    async with _render_sem:
        try:
            await asyncio.to_thread(_render_sync, clean, out_path)
        except Exception:
            logger.exception("Gráfica: fallo al renderizar")
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
    return out_path
