"""Load development-only debug helpers from dev/debug.py on demand."""

import importlib.util
import os
from pathlib import Path

_LOG_ENV_VAR = "LINUXTOYS_FEATURED_DEBUG_LOG"


def _load_dev_debug():
    if not os.environ.get(_LOG_ENV_VAR, "").strip():
        return None
    debug_path = Path(__file__).resolve().parents[2] / "dev" / "debug.py"
    if not debug_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "_linuxtoys_dev_debug", debug_path
        )
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        return None


_dev_debug = _load_dev_debug()


def featured_debug_enabled():
    if _dev_debug is None:
        return False
    return bool(_dev_debug.featured_debug_enabled())


def log_featured_debug(event, **fields):
    if _dev_debug is None:
        return
    _dev_debug.log_featured_debug(event, **fields)


def featured_debug_snapshot(window):
    if _dev_debug is None:
        return {}
    return _dev_debug.featured_debug_snapshot(window)
