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

import ctypes.util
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

# Shared service/runtime data directories look like app data by name but belong
# to system components that may still be installed without a matching app
# entry. Only expose them for cleanup when the owning components are gone.
_SYSTEM_DATA_FEATURES = (
    (
        ("pulse", "pulseaudio"),
        ("pulse", "pulse-simple"),
        ("pulseaudio", "pipewire-pulse", "pactl"),
    ),
    (("pipewire",), ("pipewire-0.3",), ("pipewire", "pipewire-pulse")),
    (("dconf",), ("dconf", "gio-2.0"), ()),
    (("fontconfig",), ("fontconfig",), ()),
    (("systemd",), ("systemd",), ()),
    (("qtvirtualkeyboard",), ("Qt6VirtualKeyboard", "Qt5VirtualKeyboard"), ()),
    (("qalculate",), ("qalculate",), ("qalculate-qt", "qalculate-gtk")),
    (("obexd",), ("bluetooth",), ("obexd", "bluetoothd")),
    (("ibus",), ("ibus-1.0",), ("ibus-daemon",)),
)
# WINE/Proton create and rely on ~/.mono too, Java software uses JNA
# caches, and Intel's ice Ethernet driver stores data under ~/.local/share/ice;
# never offer these for cleanup.
ALWAYS_PROTECTED_DATA_NAMES = frozenset({"mono", "jna", "ice"})


def protected_system_data_names():
    """Return data-directory names owned by still-present system features."""
    protected = set(ALWAYS_PROTECTED_DATA_NAMES)
    for names, libraries, commands in _SYSTEM_DATA_FEATURES:
        present = False
        for library in libraries:
            try:
                if ctypes.util.find_library(library):
                    present = True
                    break
            except Exception:
                continue
        if not present:
            present = any(shutil.which(command) for command in commands)
        if present:
            protected.update(names)
    return protected


def _is_protected_system_path(path, protected_names):
    if not protected_names:
        return False
    name = path.name
    if name.startswith("."):
        name = name[1:]
    return name.casefold() in protected_names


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


def app_identity_names(info):
    """Case-folded package/app identifiers that can mark this entry installed."""
    info = info if isinstance(info, dict) else {}
    names = set()

    def add(value):
        value = _valid_candidate(value)
        if value:
            names.add(value.casefold())
            if value.endswith(".desktop"):
                stripped = _valid_candidate(value[:-8])
                if stripped:
                    names.add(stripped.casefold())

    for key in ("appstream_id", "id", "flatpak_id", "nix_name", "homebrew_name"):
        add(info.get(key))
    for key in ("package-name", "package_name", "snap_name"):
        for raw in _flatten_strings(info.get(key)):
            add(raw)
    identity = flatpak_data_identity(info)
    if identity:
        names.add(identity.casefold())
    for option in info.get("source_options") or ():
        if isinstance(option, dict):
            names.update(app_identity_names(option))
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
    protected = protected_system_data_names()
    return [
        path for path in results
        if not _is_protected_system_path(path, protected)
    ]


def residual_data_paths(info):
    """Existing residual data paths for any app entry (Flatpak or other)."""
    info = info if isinstance(info, dict) else {}
    identity = flatpak_data_identity(info)
    if identity:
        target = flatpak_data_path(identity)
        if not residual_data_present(target):
            return []
        if _is_protected_system_path(target, protected_system_data_names()):
            return []
        return [target]
    return app_data_paths(info)


def residual_data_names():
    """Snapshot every residual name present at the expected locations.

    Returns ``(flatpak_ids, name_paths)`` where ``flatpak_ids`` holds direct
    child names of ``~/.var/app`` and ``name_paths`` maps case-folded names
    from the standard data directories and hidden home entries to their paths.
    """
    home = Path.home()
    flatpak_ids = set()
    try:
        entries = list(os.scandir(home / ".var" / "app"))
    except OSError:
        entries = []
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False) or entry.is_symlink():
                flatpak_ids.add(entry.name)
        except OSError:
            continue

    name_paths = {}
    for rel in APP_DATA_DIRS:
        try:
            entries = list(os.scandir(home / rel))
        except OSError:
            continue
        for entry in entries:
            try:
                if not (entry.is_dir(follow_symlinks=False) or entry.is_symlink()):
                    continue
            except OSError:
                continue
            name_paths.setdefault(entry.name.casefold(), []).append(Path(entry.path))

    try:
        entries = list(os.scandir(home))
    except OSError:
        entries = []
    for entry in entries:
        name = entry.name
        if not name.startswith("."):
            continue
        stem = name[1:]
        folded = stem.casefold()
        if folded in RESERVED_HIDDEN_NAMES:
            continue
        try:
            if not (entry.is_dir(follow_symlinks=False) or entry.is_symlink()):
                continue
        except OSError:
            continue
        name_paths.setdefault(folded, []).append(Path(entry.path))
    return flatpak_ids, name_paths


def leftover_data_paths(info, flatpak_ids, name_paths, protected_names=None):
    """Residual paths for one entry using a pre-scanned directory snapshot."""
    info = info if isinstance(info, dict) else {}
    if protected_names is None:
        protected_names = protected_system_data_names()
    identity = flatpak_data_identity(info)
    if identity:
        if identity not in flatpak_ids:
            return []
        target = flatpak_data_path(identity)
        if not residual_data_present(target):
            return []
        if _is_protected_system_path(target, protected_names):
            return []
        return [target]

    candidates = app_data_candidates(info)
    if not candidates:
        return []
    paths = []
    seen = set()
    for candidate in candidates:
        for path in name_paths.get(candidate, ()):
            if path in seen or not residual_data_present(path):
                continue
            if _is_protected_system_path(path, protected_names):
                continue
            seen.add(path)
            paths.append(path)
    paths.sort(key=str)
    return paths


def find_leftover_entries(entries, is_installed=None, names_snapshot=None):
    """Return ``(entry, paths)`` pairs for uninstalled apps with residual data.

    ``is_installed`` lets callers reject entries that are still present while
    leaving matching rules here as the single source of truth.
    """
    if names_snapshot is None:
        flatpak_ids, name_paths = residual_data_names()
    else:
        flatpak_ids, name_paths = names_snapshot
    if not flatpak_ids and not name_paths:
        return []
    protected_names = protected_system_data_names()
    results = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("appstream_source") or "").strip()
        if not source and not entry.get("is_appstream_entry"):
            continue
        paths = leftover_data_paths(
            entry, flatpak_ids, name_paths, protected_names=protected_names
        )
        if not paths:
            continue
        if is_installed is not None and is_installed(entry):
            continue
        results.append((entry, paths))
    results.sort(key=lambda item: str(item[0].get("name") or "").casefold())
    return results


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
