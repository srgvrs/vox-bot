"""Configuración de pytest: añade la raíz del proyecto a sys.path.

Permite que los tests importen paquetes del proyecto (`ai`, `cogs`, ...)
sin necesidad de instalar el proyecto ni de configurar PYTHONPATH.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
