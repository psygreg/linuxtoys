"""Development-only Featured geometry debugging, enabled by LINUXTOYS_FEATURED_DEBUG_LOG."""

import os
import threading
import time

_LOG_PATH = os.environ.get("LINUXTOYS_FEATURED_DEBUG_LOG", "").strip()
_START = time.monotonic()


def featured_debug_enabled():
    return bool(_LOG_PATH)


def _format_value(value):
    if isinstance(value, dict):
        return "{" + ", ".join(
            f"{key}={_format_value(item)}" for key, item in value.items()
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_format_value(item) for item in value) + "]"
    if isinstance(value, set):
        try:
            ordered = sorted(value, key=repr)
        except Exception:
            ordered = list(value)
        return "{" + ", ".join(_format_value(item) for item in ordered) + "}"
    text = repr(value)
    if len(text) > 400:
        text = text[:397] + "..."
    return text


def log_featured_debug(event, **fields):
    if not _LOG_PATH:
        return
    try:
        pieces = " ".join(
            f"{key}={_format_value(value)}" for key, value in fields.items()
        )
        elapsed = time.monotonic() - _START
        line = (
            f"{time.strftime('%Y-%m-%d %H:%M:%S')} +{elapsed:8.3f}s "
            f"[{threading.current_thread().name}] {event}"
        )
        if pieces:
            line += " " + pieces
        with open(_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass


def featured_debug_snapshot(window):
    """Return state/geometry readings without letting debug code break the app."""
    try:
        return _featured_debug_snapshot(window)
    except Exception as error:
        return {"snapshot_error": repr(error)}


def _featured_debug_snapshot(window):
    """Return cheap state/geometry readings that are safe to log anywhere."""
    def allocation(widget):
        if widget is None:
            return None
        return (
            int(widget.get_allocated_width()),
            int(widget.get_allocated_height()),
        )

    view = getattr(window, "categories_view", None)
    menu = getattr(window, "categories_flowbox", None)
    container = getattr(window, "featured_scripts_container", None)
    grid = getattr(window, "random_scripts_flowbox", None)
    revealer = getattr(window, "featured_scripts_revealer", None)

    snapshot = {
        "win_alloc": allocation(window),
        "win_size": tuple(window.get_size()),
        "scale": window.get_scale_factor(),
        "active": bool(window.is_active()),
        "focus_flag": getattr(window, "_window_focused", None),
        "view": allocation(view),
        "menu": allocation(menu),
        "menu_margins": (
            menu.get_margin_top(),
            menu.get_margin_bottom(),
        ) if menu is not None else None,
        "menu_children": len(menu.get_children()) if menu is not None else None,
        "container": allocation(container),
        "grid": allocation(grid),
        "children": len(grid.get_children()) if grid is not None else None,
        "reveal": (
            revealer.get_reveal_child(),
            revealer.get_child_revealed(),
        ) if revealer is not None else None,
        "override": getattr(window, "_featured_row_budget_override", None),
        "pending_geom": getattr(
            window, "_featured_geometry_changed_pending", None
        ),
        "pending_alloc": getattr(
            window, "_featured_waiting_for_allocation", None
        ),
        "deferred": getattr(window, "_featured_resize_deferred", None),
        "last_view": getattr(window, "_featured_viewport_allocation", None),
        "last_layout": getattr(window, "_featured_last_layout", None),
        "metrics": getattr(window, "_featured_layout_metrics", None),
        "overflow_pending": getattr(window, "_featured_overflow_pending", None),
        "last_shave": getattr(window, "_featured_last_shave_state", None),
        "pool_complete": getattr(window, "_featured_pool_complete", None),
        "scripts": len(getattr(window, "all_scripts", ()) or ()),
        "eligible_cache": (
            len(getattr(window, "_featured_eligibility_cache", (None, None))[1] or ())
            if getattr(window, "_featured_eligibility_cache", None)
            else None
        ),
        "timer": bool(getattr(window, "random_scripts_refresh_timer", None)),
        "swap_timer": bool(getattr(window, "_featured_swap_timer", None)),
        "resize_timer": bool(getattr(window, "_featured_resize_timer", None)),
        "startup_complete": getattr(
            window, "_categories_startup_transition_complete", None
        ),
        "language": getattr(window, "_language_transition_active", None),
    }
    return snapshot
