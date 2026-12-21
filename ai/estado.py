"""Estado persistente en data/estado.json (claves fusionadas)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_ESTADO_PATH = Path("data/estado.json")


def _leer_todo() -> dict[str, Any]:
    """Lee el JSON completo. Devuelve {} si no existe o está mal formado."""
    try:
        if not _ESTADO_PATH.is_file():
            return {}
        data = json.loads(_ESTADO_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("No se pudo leer estado.json: %s", exc)
        return {}


def leer(clave: str, default: Any = None) -> Any:
    """Devuelve el valor de `clave` en estado.json, o `default` si no existe."""
    data = _leer_todo()
    if clave in data:
        return data[clave]
    return default


def guardar(clave: str, valor: Any) -> None:
    """Guarda `clave` en estado.json fusionando con las claves existentes."""
    try:
        data = _leer_todo()
        data[clave] = valor
        _ESTADO_PATH.parent.mkdir(parents=True, exist_ok=True)
        _ESTADO_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("No se pudo guardar estado.json: %s", exc)
