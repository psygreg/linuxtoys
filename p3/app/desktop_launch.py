"""Resolve installed catalog apps to launchable desktop entries.

AppStream metadata only guarantees a ``launchable`` desktop id for some
sources (notably Flatpak). Native packages, Nix packages, Snaps and AppImages
still ship desktop entries or installed executables whose identity matches the
catalog entry, so resolve those as well instead of limiting the Open action to
Flatpak.
"""

from __future__ import annotations

import logging
import os
import shlex
import threading
from pathlib import Path

from gi.repository import Gio, GLib

from . import installed_packages

logger = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
_DESKTOP_CACHE = {"signature": None, "entries": (), "dirs": ()}


def _desktop_app_from_id(desktop_id):
    desktop_id = str(desktop_id or "").strip()
    if not desktop_id:
        return None
    try:
        return Gio.DesktopAppInfo.new(desktop_id)
    except (TypeError, AttributeError):
        return None


def _desktop_app_from_path(path):
    try:
        return Gio.DesktopAppInfo.new_from_filename(str(path))
    except (TypeError, AttributeError):
        return None


def _candidate_desktop_ids(info):
    """Yield plausible desktop ids for every source option of an entry."""
    from . import appimage_shortcut, flatpak_residue

    seen = set()

    def add(value):
        value = str(value or "").strip()
        if not value:
            return
        for candidate in (value, value.casefold()):
            if candidate and candidate not in seen:
                seen.add(candidate)
                yield candidate

    def yield_identity(value):
        value = str(value or "").strip()
        if not value:
            return
        yield from add(value)
        if value.endswith(".desktop"):
            yield from add(value[:-8])
        else:
            yield from add(value + ".desktop")
        if value.startswith("nix:"):
            yield from add(value[4:])
        if value.startswith("appimage.community."):
            yield from add(value.split(".", 2)[-1])
        safe = appimage_shortcut.safe_app_id(value)
        if safe:
            yield from add(f"linuxtoys-{safe}.desktop")

    try:
        sources = list(installed_packages.source_entries(info))
    except Exception:
        sources = [info]
    for source in sources:
        if not isinstance(source, dict):
            continue
        launchable = source.get("appstream_launchable")
        if launchable:
            yield from add(launchable)
    try:
        identities = flatpak_residue.app_identity_names(info)
    except Exception:
        identities = set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in (
            "appstream_launchable",
            "appstream_id",
            "id",
            "registry_name",
            "package-name",
            "snap_name",
            "nix_name",
            "homebrew_name",
            "name",
        ):
            value = source.get(key)
            if isinstance(value, (list, tuple, set)):
                values = value
            else:
                values = (value,)
            for item in values:
                yield from yield_identity(item)
        source_identities = set()
        try:
            source_identities = flatpak_residue.app_identity_names(source)
        except Exception:
            pass
        identities.update(source_identities)
    for identity in sorted(identities or ()):
        yield from yield_identity(identity)


def _application_dirs():
    home = Path.home()
    dirs = [
        home / ".local" / "share" / "applications",
        home / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
        home / ".nix-profile" / "share" / "applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path("/var/lib/snapd/desktop/applications"),
        Path("/run/current-system/sw/share/applications"),
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
    ]
    for raw in (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"):
        raw = raw.strip()
        if raw:
            dirs.append(Path(raw) / "applications")
    result = []
    seen = set()
    for directory in dirs:
        key = str(directory)
        if key not in seen:
            seen.add(key)
            result.append(directory)
    return tuple(result)


def _alnum_norm(value):
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _parse_exec_tokens(value):
    try:
        tokens = shlex.split(value, posix=True)
    except ValueError:
        tokens = str(value).split()
    return [token for token in tokens if token and not token.startswith("%")]


def _desktop_index():
    from . import appimage_shortcut

    dirs = _application_dirs()
    signature_parts = []
    for directory in dirs:
        try:
            stat = directory.stat()
            signature_parts.append((str(directory), stat.st_mtime_ns))
        except OSError:
            continue
    signature = tuple(signature_parts)
    with _CACHE_LOCK:
        if _DESKTOP_CACHE["signature"] == signature:
            return _DESKTOP_CACHE["dirs"], _DESKTOP_CACHE["entries"]
        entries = []
        for directory in dirs:
            try:
                paths = sorted(directory.glob("*.desktop"))
            except OSError:
                continue
            for path in paths:
                try:
                    stat = path.stat()
                    with path.open("r", encoding="utf-8", errors="replace") as handle:
                        text = handle.read(65536)
                except OSError:
                    continue
                commands = []
                for line in text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith(("Exec=", "TryExec=")):
                        commands.append(stripped.split("=", 1)[1].strip())
                tokens = []
                for command in commands:
                    tokens.extend(_parse_exec_tokens(command))
                token_names = set()
                token_families = set()
                appimage_norms = set()
                for token in tokens:
                    if token.startswith("/"):
                        name = Path(token).name
                    else:
                        name = token
                    name_cf = name.casefold()
                    token_names.add(name_cf)
                    if name_cf.endswith(".appimage"):
                        token_families.add(appimage_shortcut.appimage_family_key(name))
                        appimage_norms.add(_alnum_norm(name[: -len(".appimage")]))
                entries.append({
                    "path": path,
                    "stem": path.stem.casefold(),
                    "tokens": tokens,
                    "token_names": token_names,
                    "token_families": token_families,
                    "appimage_norms": appimage_norms,
                    "text_cf": text.casefold(),
                    "mtime": stat.st_mtime_ns,
                })
        _DESKTOP_CACHE.update(signature=signature, entries=entries, dirs=dirs)
        return dirs, entries


def _identity_keys(info):
    from . import appimage_shortcut

    keys = set()
    families = set()
    alnum = set()

    def add(value):
        value = str(value or "").strip()
        if not value:
            return
        candidates = {value, value.casefold()}
        if value.endswith(".desktop"):
            candidates.add(value[:-8])
            candidates.add(value[:-8].casefold())
        else:
            candidates.add(value + ".desktop")
        for candidate in candidates:
            if candidate:
                key = candidate.casefold()
                keys.add(key)
                safe = appimage_shortcut.safe_app_id(candidate)
                if safe and safe != "application":
                    keys.add(f"linuxtoys-{safe}")
                    keys.add(f"linuxtoys-{safe}.desktop")
                families.add(appimage_shortcut.appimage_family_key(key))
                norm = _alnum_norm(value)
                if len(norm) >= 3:
                    alnum.add(norm)

    for source_key in ("appstream_launchable", "appstream_id", "id", "registry_name",
                       "package-name", "snap_name", "nix_name", "homebrew_name", "name"):
        value = info.get(source_key)
        if isinstance(value, (list, tuple, set)):
            for item in value:
                add(item)
        else:
            add(value)
    return keys, families, alnum


def _scan_desktop_entries(info):
    keys, identity_families, identity_alnum = _identity_keys(info)
    if not keys:
        return None
    _dirs, entries = _desktop_index()
    for entry in entries:
        if entry["stem"] in keys:
            app = _desktop_app_from_path(entry["path"])
            if app is not None:
                return app
        if entry["token_names"] & keys:
            app = _desktop_app_from_path(entry["path"])
            if app is not None:
                return app
        if entry["token_families"] & identity_families:
            app = _desktop_app_from_path(entry["path"])
            if app is not None:
                return app
        for norm in identity_alnum:
            if any(norm in token or token in norm for token in entry["appimage_norms"]):
                app = _desktop_app_from_path(entry["path"])
                if app is not None:
                    return app
                break
    return None


def _registry_appimage_path(info):
    """Return the installed AppImage path tracked for this entry, if any."""
    from . import appimage_catalog, appimage_shortcut, registry_utils

    candidate_ids = set()
    for value in (
        info.get("id"),
        info.get("appstream_id"),
        appimage_catalog.tracked_app_id(info),
    ):
        value = str(value or "").strip()
        if value:
            candidate_ids.add(value.casefold())
    if not candidate_ids:
        return None
    try:
        registry = registry_utils.parse_registry_file()
    except Exception:
        return None
    latest = None
    for _script_name, executions in registry.items():
        for timestamp, operations in executions:
            app_ids = {
                operation.split(None, 2)[1].casefold()
                for operation in operations
                if operation.startswith("appimage-release ") and len(operation.split()) >= 2
            }
            if not (app_ids & candidate_ids):
                continue
            filename = ""
            for operation in reversed(operations):
                if operation.startswith("appimage ") and not operation.startswith("appimage rm "):
                    parts = operation.split()[1:]
                    if parts:
                        filename = parts[-1]
                        break
            if not filename:
                continue
            if latest is None or str(timestamp or "") >= latest[0]:
                latest = (str(timestamp or ""), filename)
    if latest is None:
        return None
    filename = latest[1]
    candidate = Path(filename)
    if not candidate.is_absolute():
        candidate = Path.home() / "AppImages" / filename
    return appimage_shortcut.resolve_current(candidate)


def _desktop_for_path(path):
    target = Path(str(path).casefold())
    target_name = target.name
    _dirs, entries = _desktop_index()
    for entry in entries:
        if target_name in entry["token_names"] or str(target) in entry["text_cf"]:
            app = _desktop_app_from_path(entry["path"])
            if app is not None:
                return app
    return None


def resolve_desktop_app(info):
    """Return a launchable Gio.AppInfo for an installed catalog entry."""
    if not isinstance(info, dict) or not info.get("is_appstream_entry"):
        return None
    installed_info = None
    try:
        installed_info = installed_packages.installed_source(info)
    except Exception:
        pass
    if installed_info is not None:
        app = _desktop_app_from_id(installed_info.get("appstream_launchable"))
        if app is not None:
            return app
    for desktop_id in _candidate_desktop_ids(info):
        app = _desktop_app_from_id(desktop_id)
        if app is not None:
            return app
    app = _scan_desktop_entries(info)
    if app is not None:
        return app
    path = _registry_appimage_path(info)
    if path is not None:
        app = _desktop_for_path(str(path))
        if app is not None:
            return app
        try:
            return Gio.AppInfo.create_from_commandline(
                str(path), None, Gio.AppInfoCreateFlags.NONE
            )
        except (GLib.Error, TypeError) as exc:  # pragma: no cover - runtime guard
            logger.warning("Unable to build AppImage launcher for %s: %s", path, exc)
    return None


def launch_app(info):
    app = resolve_desktop_app(info)
    if app is None:
        return False
    try:
        app.launch([], None)
        return True
    except Exception as exc:
        logger.warning(
            "Unable to launch catalog application %s: %s",
            (info or {}).get("appstream_id") or (info or {}).get("name") or "",
            exc,
        )
        return False
