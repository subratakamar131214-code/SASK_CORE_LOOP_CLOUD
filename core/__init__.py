"""Core package for SASK v2.0-autonomy new subsystems.

The original root-level ``core.py`` is loaded into this package namespace so
existing ``from core import ...`` callers keep working while new subsystems
live under ``core.*``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_LEGACY_PATH = Path(__file__).resolve().parent.parent / "core.py"
_spec = importlib.util.spec_from_file_location("core._legacy", _LEGACY_PATH)
if _spec is not None and _spec.loader is not None:
    _module = importlib.util.module_from_spec(_spec)
    import sys as _sys
    _sys.modules[_spec.name] = _module
    _spec.loader.exec_module(_module)
    globals().update({key: value for key, value in _module.__dict__.items() if not key.startswith("__")})
    __all__ = getattr(_module, "__all__", [name for name in _module.__dict__ if not name.startswith("_")])
else:  # pragma: no cover - defensive only
    __all__ = []