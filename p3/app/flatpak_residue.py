#!/usr/bin/env python3
"""Residual user data of uninstalled apps.

Uninstalling an app never removes its per-user data directories, so apps the
user no longer has installed keep littering personal storage. For Flatpak
apps the leftover lives at ~/.var/app/<AppID>; other apps are detected by
exact name matches in ~/.config, ~/.cache, ~/.local/share and hidden
~/.<name> directories in $HOME. The GUI offers a "Remove data" action on
such an app's page (app_page.py), and the MCP server exposes the same cleanup
to AI agents (mcp_server.py). This module is the single source of truth for
that cleanup's safety rules — both callers import it so their behavior never
drifts apart:

- Identity: AppStream IDs for Flatpak applications are normally the Flatpak
  app ID, taken from the bundle ref when present; candidates are regex-gated
  to a reference-style ID shape, and a legacy trailing .desktop suffix is
  dropped only from AppStream component IDs.
- Boundary: Flatpak cleanup only touches ~/.var/app/<AppID>. Other apps only
  match direct children of the four data directories whose name equals the
  app's name, package name or AppStream identifier (case-insensitively), and
  hidden ~/.<name> entries never overlap the standard home directories.
- Removal: a symlink at the boundary is unlinked, not followed — the link
  itself is residual data; a directory is removed recursively; anything else
  left on the boundary is unlinked. Nothing outside it is ever touched.
"""

import os
import re
import shutil
from pathlib import Path

# Flatpak application IDs are dot-separated reference-style names (like
# org.videolan.VLC). Requiring a dot keeps single bare words, hidden/dot-prefixed
# entries and traversal fragments from ever becoming an identity.
FLATPAK_APP_ID_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+$")


def flatpak_data_identity(info):
    """Return a safe Flatpak application ID for ~/.var/app/<ID>, or ""."""
    info = info if isinstance(info, dict) else {}
    if str(info.get("appstream_source", "") or "").strip() != "flatpak":
        return ""

    # The bundle ref (app/<ID>/<arch>/<branch>) is the authoritative app ID;
    # an ID such as org.telegram.desktop legitimately ends in ".desktop".
    ref_parts = str(info.get("flatpak_ref", "") or "").strip().split("/")
    if len(ref_parts) >= 2 and ref_parts[0] == "app" and FLATPAK_APP_ID_RE.fullmatch(ref_parts[1]):
        return ref_parts[1]

    # Without a ref, explicit app IDs are used verbatim; only the AppStream
    # component IDs may carry a legacy trailing ".desktop" suffix.
    for key in ("flatpak_id", "package-name", "appstream_id", "id"):
        value = str(info.get(key, "") or "").strip()
        if key in ("appstream_id", "id") and value.endswith(".desktop"):
            value = value[:-8]
        if FLATPAK_APP_ID_RE.fullmatch(value):
            return value
    return ""


def flatpak_data_path(app_id):
    """Build, but never resolve through, the only directory we may remove."""
    if not app_id:
        return None
    base = Path.home() / ".var" / "app"
    target = base / app_id
    # app_id validation already forbids '/' and traversal. Keep this explicit
    # guard too so future changes to the ID parser cannot broaden the deletion
    # boundary behind this function's back.
    try:
        if target.parent != base or target.name != app_id:
            return None
    except (OSError, ValueError):
        return None
    return target


# Standard per-user data directories searched for non-Flatpak apps.
APP_DATA_DIRS = (".config", ".cache", ".local/share")
# Hidden home entries that are never app data even if a name collides.
RESERVED_HIDDEN_NAMES = frozenset(
    {"config", "cache", "local", "var", "ssh", "gnupg", "dbus", "fonts"}
)


def _valid_candidate(value):
    value = str(value or "").strip()
    if (
        not value
        or value in (".", "..")
        or value.startswith(".")
        or "/" in value
        or "\\" in value
        or "\0" in value
    ):
        return ""
    return value


def _flatten_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _flatten_strings(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _flatten_strings(item)


def app_data_candidates(info):
    """Case-folded directory names that exactly identify this app's data."""
    info = info if isinstance(info, dict) else {}
    source = str(info.get("appstream_source") or "").strip()
    if not source and not info.get("is_appstream_entry"):
        return set()

    names = set()
    for key in ("appstream_id", "id"):
        value = _valid_candidate(info.get(key))
        if not value:
            continue
        names.add(value.casefold())
        if value.endswith(".desktop"):
            stripped = _valid_candidate(value[:-8])
            if stripped:
                names.add(stripped.casefold())
    for key in ("package-name", "package_name", "snap_name"):
        for raw in _flatten_strings(info.get(key)):
            value = _valid_candidate(raw)
            if value:
                names.add(value.casefold())
    name = _valid_candidate(info.get("name"))
    if name:
        names.add(name.casefold())
    return names


def _scan_direct_children(base, candidates, results):
    try:
        entries = list(os.scandir(base))
    except OSError:
        return
    for entry in entries:
        if entry.name.casefold() not in candidates:
            continue
        try:
            if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                results.append(Path(entry.path))
        except OSError:
            continue


def app_data_paths(info):
    """Existing residual data directories for a non-Flatpak app entry."""
    candidates = app_data_candidates(info)
    if not candidates:
        return []
    home = Path.home()
    results = []
    for rel in APP_DATA_DIRS:
        _scan_direct_children(home / rel, candidates, results)

    try:
        entries = list(os.scandir(home))
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        if not name.startswith("."):
            continue
        stem = name[1:]
        if stem.casefold() not in candidates or stem.casefold() in RESERVED_HIDDEN_NAMES:
            continue
        try:
            if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                results.append(Path(entry.path))
        except OSError:
            continue
    results.sort(key=str)
    return results


def residual_data_paths(info):
    """Existing residual data paths for any app entry (Flatpak or other)."""
    info = info if isinstance(info, dict) else {}
    identity = flatpak_data_identity(info)
    if identity:
        target = flatpak_data_path(identity)
        return [target] if residual_data_present(target) else []
    return app_data_paths(info)


def residual_data_present(target):
    """Whether the residual path exists; never follows symlinks."""
    if target is None:
        return False
    try:
        return os.path.lexists(target)
    except OSError:
        return False


def remove_residual_data(target):
    """Remove the residual path; returns None on success or an error string.

    A symlink is unlinked rather than followed: the link itself is residual
    data, and its destination is outside what this cleanup may ever touch.
    """
    try:
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        elif os.path.lexists(target):
            target.unlink()
    except OSError as exc:
        return str(exc)
    return None
