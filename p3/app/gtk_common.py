"""
Shared GTK initialization and reusable GUI helpers.
"""

from __future__ import annotations
import os
from typing import Optional
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Vte", "2.91")

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango, Vte

# File-backed card icons are reused across category, search and Featured views.
# Cache decoded/scaled pixbufs for the current file revision.
_PIXBUF_CACHE = {}
_PIXBUF_CACHE_BYTES = 0
_PIXBUF_CACHE_MAX_BYTES = 16 * 1024 * 1024
_PIXBUF_CACHE_MAX_ENTRIES = 256

# Symbolic icons. These ship in Adwaita's deprecated `symbolic/legacy` tree,
# which newer GNOME no longer installs, so they go missing on many desktops.
# XSI (xapp-symbolic-icons) is a theme-independent (hicolor) replacement built
# for GTK apps outside GNOME. We prefer the `xsi-` name and fall back to the
# original Adwaita name so the icon resolves wherever either set is present.
#
# Mappings are transcribed from XSI's authoritative data file
# (`/usr/share/xapp/xsi-adwaita-symbolic.info`): entries not listed keep the
# same suffix (e.g. emblem-ok -> xsi-emblem-ok-symbolic); the four renamed
# below map to a different XSI suffix.
XSI_ICON_MAP = {
    "application-x-addon": "addon",
    "system-reboot": "reboot",
    "system-search": "search",
    # No XSI "web"/globe icon exists; a link glyph is the closest match for the
    # commerce (buy / subscribe / website) button.
    "emblem-web": "insert-link",
}

# Memoized availability of each candidate icon name.
_ICON_AVAILABILITY: dict[str, bool] = {}

def _has_icon(icon_name: str) -> bool:
    """Return whether the active icon theme can resolve ``icon_name``."""
    cached = _ICON_AVAILABILITY.get(icon_name)
    if cached is None:
        try:
            cached = bool(Gtk.IconTheme.get_default().has_icon(icon_name))
        except Exception:
            cached = False
        _ICON_AVAILABILITY[icon_name] = cached
    return cached

def resolve_symbolic_icon(name: str) -> str:
    """Return the best available icon name for a ``*-symbolic`` icon.

    Prefers the XSI equivalent (``xsi-<map>-symbolic``) and falls back to the
    original Adwaita name when XSI is not installed. Non-symbolic names are
    returned unchanged.
    """
    if not name or not name.endswith("-symbolic"):
        return name

    base = name[: -len("-symbolic")]
    xsi_name = "xsi-{}-symbolic".format(XSI_ICON_MAP.get(base, base))
    if _has_icon(xsi_name):
        return xsi_name
    return name

def get_toplevel_window(widget: Gtk.Widget) -> Optional[Gtk.Window]:
    """Return the widget's top-level GTK window when available."""
    toplevel = widget.get_toplevel()

    if isinstance(toplevel, Gtk.Window):
        return toplevel

    return None


def widget_within(widget: Gtk.Widget, root: Gtk.Widget) -> bool:
    """Whether ``widget`` is ``root`` or sits inside its subtree."""
    node = widget
    while node is not None:
        if node is root:
            return True
        try:
            node = node.get_parent()
        except (AttributeError, RuntimeError):
            node = None
    return False

def _pixbuf_file_signature(path: str):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _pixbuf_byte_size(pixbuf: GdkPixbuf.Pixbuf) -> int:
    try:
        return max(0, int(pixbuf.get_rowstride())) * max(0, int(pixbuf.get_height()))
    except Exception:
        return 0


def load_scaled_pixbuf(
    path: str,
    width: int,
    height: int,
    preserve_aspect_ratio: bool = True,
) -> Optional[GdkPixbuf.Pixbuf]:
    """Load and memoize a scaled image for the current file revision.

    The cache is bounded by decoded byte size, not just entry count: RGBA
    pixbufs are far larger than their compressed source files.
    """
    global _PIXBUF_CACHE_BYTES
    if not path:
        return None

    real_path = os.path.realpath(path)
    signature = _pixbuf_file_signature(real_path)
    if signature is None:
        return None

    cache_key = (
        real_path,
        signature,
        int(width),
        int(height),
        bool(preserve_aspect_ratio),
    )
    cached = _PIXBUF_CACHE.pop(cache_key, None)
    if cached is not None:
        _PIXBUF_CACHE[cache_key] = cached
        return cached

    try:
        pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
            real_path,
            width,
            height,
            preserve_aspect_ratio,
        )
    except GLib.Error:
        return None

    for key in tuple(_PIXBUF_CACHE):
        if key[0] == real_path and key[2:] == cache_key[2:] and key != cache_key:
            old = _PIXBUF_CACHE.pop(key, None)
            if old is not None:
                _PIXBUF_CACHE_BYTES = max(
                    0, _PIXBUF_CACHE_BYTES - _pixbuf_byte_size(old)
                )

    size = _pixbuf_byte_size(pixbuf)
    if size > _PIXBUF_CACHE_MAX_BYTES // 2:
        return pixbuf
    # Plain dict preserves insertion order; evict oldest entries first.
    while _PIXBUF_CACHE and (
        len(_PIXBUF_CACHE) >= _PIXBUF_CACHE_MAX_ENTRIES
        or _PIXBUF_CACHE_BYTES + size > _PIXBUF_CACHE_MAX_BYTES
    ):
        oldest_key = next(iter(_PIXBUF_CACHE))
        old = _PIXBUF_CACHE.pop(oldest_key)
        _PIXBUF_CACHE_BYTES = max(0, _PIXBUF_CACHE_BYTES - _pixbuf_byte_size(old))
    _PIXBUF_CACHE[cache_key] = pixbuf
    _PIXBUF_CACHE_BYTES += size
    return pixbuf

def escape_markup(value: object) -> str:
    """Safely convert a value for use in Pango markup."""
    return GLib.markup_escape_text(str(value or ""))

__all__ = [
    "Gdk",
    "GdkPixbuf",
    "GLib",
    "Gtk",
    "Pango",
    "Vte",
    "XSI_ICON_MAP",
    "escape_markup",
    "get_toplevel_window",
    "load_scaled_pixbuf",
    "resolve_symbolic_icon",
    "widget_within",
]