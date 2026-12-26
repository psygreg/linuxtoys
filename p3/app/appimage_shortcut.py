"""Heal AppImage desktop shortcuts when self-updates rename the AppImage.

Some AppImage applications update themselves by writing a new versioned file
next to the old one and removing the old file. Desktop entries and PATH links
that point at the old absolute path then break. LinuxToys-owned shortcuts point
at a generated launcher under ``~/.local/share/linuxtoys/appimage-launchers``
that resolves the newest sibling AppImage in the same directory. The repair
pass also converts existing LinuxToys shortcuts and updates the Exec/TryExec
path of third-party shortcuts (for example Gear Lever entries).
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.atomic_io import atomic_write_text
else:
    from .atomic_io import atomic_write_text


APPIMAGE_SUFFIX = ".appimage"
LINUXTOYS_DESKTOP_PREFIX = "linuxtoys-"
_LAUNCHER_DIR = Path(".local/share/linuxtoys/appimage-launchers")
_VERSION_DIGITS_RE = re.compile(r"\d+")
_SEPARATORS_RE = re.compile(r"[-_.\s]+")

_LAUNCHER_TEMPLATE = '''#!/bin/sh
# LinuxToys AppImage launcher for __APP_NAME__.
original=__ORIGINAL__
if [ -f "$original" ]; then
    exec "$original" "$@"
fi
dir=$(dirname -- "$original")
base=$(basename -- "$original")
key() {
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]' |
        sed -e 's/\\.appimage$//' -e 's/[0-9][0-9]*//g' \\
            -e 's/[-_. ][-_. ]*/-/g' -e 's/^-//' -e 's/-$//'
}
wanted=$(key "$base")
newest=""
newest_mtime=-1
for candidate in "$dir"/*; do
    [ -f "$candidate" ] || continue
    cand_base=$(basename -- "$candidate")
    case "$cand_base" in
        *.[Aa][Pp][Pp][Ii][Mm][Aa][Gg][Ee]) ;;
        *) continue ;;
    esac
    [ "$(key "$cand_base")" = "$wanted" ] || continue
    mtime=$(stat -c %Y -- "$candidate" 2>/dev/null) || continue
    case "$mtime" in
        ""|*[!0-9]*) continue ;;
    esac
    if [ "$mtime" -gt "$newest_mtime" ]; then
        newest=$candidate
        newest_mtime=$mtime
    fi
done
if [ -z "$newest" ]; then
    printf '%s: no AppImage found for %s\\n' __APP_NAME__ "$original" >&2
    exit 127
fi
exec "$newest" "$@"
'''


def applications_dir() -> Path:
    return Path.home() / ".local/share/applications"


def bin_dir() -> Path:
    return Path.home() / ".local/bin"


def launcher_dir() -> Path:
    return Path.home() / _LAUNCHER_DIR


def safe_app_id(value) -> str:
    safe = re.sub(r"[^a-z0-9._-]+", "-", str(value or "").strip().lower())
    return safe.strip("-") or "application"


def appimage_family_key(path_or_name) -> str:
    """Version-agnostic family key for an AppImage filename."""
    name = Path(str(path_or_name)).name.casefold()
    if name.endswith(APPIMAGE_SUFFIX):
        name = name[: -len(APPIMAGE_SUFFIX)]
    name = _VERSION_DIGITS_RE.sub("", name)
    return _SEPARATORS_RE.sub("-", name).strip("-")


def is_appimage_path(value) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("/")
        and value.casefold().endswith(APPIMAGE_SUFFIX)
    )


def resolve_current(appimage) -> Path | None:
    """Return the existing AppImage, or the newest sibling after a rename."""
    path = Path(str(appimage))
    try:
        if path.is_file():
            return path
    except OSError:
        pass
    return resolve_replacement(path)


def resolve_replacement(appimage) -> Path | None:
    """Find the newest sibling AppImage in the same directory as ``appimage``."""
    original = Path(str(appimage))
    key = appimage_family_key(original)
    if not key:
        return None
    try:
        entries = list(original.parent.iterdir())
    except OSError:
        return None
    candidates = []
    for entry in entries:
        if not entry.name.casefold().endswith(APPIMAGE_SUFFIX):
            continue
        if entry.name == original.name:
            continue
        try:
            if not entry.is_file() or appimage_family_key(entry.name) != key:
                continue
            candidates.append(
                (entry.stat().st_mtime_ns, entry.name.casefold(), entry)
            )
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def launcher_path(app_id) -> Path:
    return launcher_dir() / safe_app_id(app_id)


def _launcher_original_path(launcher: Path) -> Path:
    return launcher.with_name(launcher.name + ".original")


def create_launcher(appimage, app_id=None) -> Path:
    """Write a self-healing launcher for ``appimage`` and return its path."""
    target = Path(str(appimage))
    if not target.is_absolute():
        target = target.resolve()
    launcher = launcher_path(app_id or target.name)
    source = _LAUNCHER_TEMPLATE.replace("__ORIGINAL__", shlex.quote(str(target)))
    source = source.replace("__APP_NAME__", shlex.quote(target.name))
    atomic_write_text(launcher, source, mode=0o755)
    atomic_write_text(
        _launcher_original_path(launcher), str(target) + "\n", mode=0o644
    )
    return launcher


def read_launcher_original(launcher) -> str:
    try:
        return _launcher_original_path(Path(str(launcher))).read_text(
            encoding="utf-8", errors="replace"
        ).strip()
    except OSError:
        return ""


def iter_launchers() -> list[Path]:
    directory = launcher_dir()
    if not directory.is_dir():
        return []
    launchers = []
    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or entry.name.endswith(".original"):
            continue
        if entry.name.endswith(".tmp") or ".tmp." in entry.name:
            continue
        launchers.append(entry)
    return launchers


def find_launcher_for_target(appimage) -> Path | None:
    """Return an existing launcher whose AppImage family matches ``appimage``."""
    target = Path(str(appimage))
    target_name = target.name.casefold()
    target_real = os.path.realpath(str(target))
    key = appimage_family_key(target)
    for launcher in iter_launchers():
        original = read_launcher_original(launcher)
        if not original:
            continue
        original_path = Path(original)
        if original_path.name.casefold() == target_name:
            return launcher
        if os.path.realpath(original) == target_real:
            return launcher
        current = resolve_current(original_path)
        if current is not None:
            if current.name.casefold() == target_name:
                return launcher
            if os.path.realpath(str(current)) == target_real:
                return launcher
        if key and appimage_family_key(original_path.name) == key:
            return launcher
    return None


def _quote_exec_arg(value: str) -> str:
    if value and all(ch.isalnum() or ch in "/._-+:=@%," for ch in value):
        return value
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
    )
    return f'"{escaped}"'


def _normalize_replacements(replacements) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for old, new in (replacements or {}).items():
        if not old or not new:
            continue
        old_text = str(old)
        new_text = str(new)
        normalized[old_text] = new_text
        real_old = os.path.realpath(old_text)
        normalized.setdefault(real_old, new_text)
    return normalized


def _mapped_path(value: str, mapping: dict[str, str]) -> str | None:
    if value in mapping:
        return mapping[value]
    if is_appimage_path(value):
        real = os.path.realpath(value)
        if real in mapping:
            return mapping[real]
    return None


def _rewrite_exec_value(value: str, mapping: dict[str, str]) -> str:
    try:
        tokens = shlex.split(value, posix=True)
    except ValueError:
        return value
    changed = False
    rewritten = []
    for token in tokens:
        replacement = _mapped_path(token, mapping)
        if replacement is not None:
            rewritten.append(replacement)
            changed = True
        else:
            rewritten.append(token)
    if not changed:
        return value
    return " ".join(_quote_exec_arg(token) for token in rewritten)


def rewrite_desktop_paths(desktop_path, replacements) -> bool:
    """Rewrite Exec/TryExec AppImage paths in a desktop entry."""
    path = Path(str(desktop_path))
    mapping = _normalize_replacements(replacements)
    if not mapping:
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    output = []
    changed = False
    in_main = False
    in_action = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_main = stripped == "[Desktop Entry]"
            in_action = stripped.startswith("[Desktop Action ")
            output.append(raw_line)
            continue
        if (in_main or in_action) and stripped.startswith("Exec="):
            original = raw_line.split("=", 1)[1]
            rewritten = _rewrite_exec_value(original.strip(), mapping)
            if rewritten != original.strip():
                raw_line = "Exec=" + rewritten
                changed = True
        elif in_main and stripped.startswith("TryExec="):
            value = raw_line.split("=", 1)[1].strip().strip('"').strip("'")
            replacement = _mapped_path(value, mapping)
            if replacement is not None:
                raw_line = "TryExec=" + replacement
                changed = True
        output.append(raw_line)
    if not changed:
        return False
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    content = "\n".join(output)
    if text.endswith("\n"):
        content += "\n"
    atomic_write_text(path, content, mode=mode)
    return True


def desktop_entry_appimage_paths(desktop_path) -> set[str]:
    """Return absolute AppImage paths referenced by Exec/TryExec."""
    path = Path(str(desktop_path))
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    paths: set[str] = set()
    in_main = False
    in_action = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_main = stripped == "[Desktop Entry]"
            in_action = stripped.startswith("[Desktop Action ")
            continue
        if not (in_main or in_action) or not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        if key == "Exec":
            try:
                tokens = shlex.split(value.strip(), posix=True)
            except ValueError:
                tokens = []
            for token in tokens:
                if is_appimage_path(token):
                    paths.add(token)
        elif key == "TryExec" and in_main:
            value = value.strip().strip('"').strip("'")
            if is_appimage_path(value):
                paths.add(value)
    return paths


def _refresh_desktop_database() -> None:
    tool = shutil.which("update-desktop-database")
    if not tool:
        return
    directory = applications_dir()
    if not directory.is_dir():
        return
    try:
        subprocess.run(
            [tool, str(directory)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def repair_shortcuts() -> list[tuple[str, str, str]]:
    """Repair stale AppImage shortcuts and PATH links. Returns changes made."""
    repaired: list[tuple[str, str, str]] = []
    apps_dir = applications_dir()
    if apps_dir.is_dir():
        for desktop_path in sorted(apps_dir.glob("*.desktop")):
            paths = desktop_entry_appimage_paths(desktop_path)
            replacements: dict[str, str] = {}
            for raw_path in sorted(paths):
                path = Path(raw_path)
                if path.is_file():
                    continue
                replacement = resolve_replacement(path)
                if replacement is None:
                    continue
                if desktop_path.name.startswith(LINUXTOYS_DESKTOP_PREFIX):
                    app_id = desktop_path.stem[len(LINUXTOYS_DESKTOP_PREFIX):]
                    launcher = find_launcher_for_target(path)
                    if launcher is None:
                        launcher = create_launcher(
                            path, app_id or path.stem
                        )
                    new_target = str(launcher)
                else:
                    new_target = str(replacement)
                replacements[raw_path] = new_target
                repaired.append((str(desktop_path), raw_path, new_target))
            if replacements:
                rewrite_desktop_paths(desktop_path, replacements)

    bin_directory = bin_dir()
    if bin_directory.is_dir():
        for link in sorted(bin_directory.iterdir()):
            try:
                if not link.is_symlink():
                    continue
                raw_target = os.readlink(link)
            except OSError:
                continue
            if not is_appimage_path(raw_target) or Path(raw_target).is_file():
                continue
            replacement = resolve_replacement(Path(raw_target))
            if replacement is None:
                continue
            launcher = find_launcher_for_target(raw_target)
            if launcher is None:
                launcher = find_launcher_for_target(replacement)
            new_target = str(launcher) if launcher is not None else str(replacement)
            try:
                if os.readlink(link) == new_target:
                    continue
                os.unlink(link)
                os.symlink(new_target, link)
            except OSError:
                continue
            repaired.append((str(link), raw_target, new_target))

    if repaired:
        _refresh_desktop_database()
    return repaired


def repair_in_background():
    """Run :func:`repair_shortcuts` on a daemon thread (never as root)."""
    try:
        if os.geteuid() == 0:
            return None
    except AttributeError:
        return None

    def worker():
        try:
            repair_shortcuts()
        except Exception:
            pass

    thread = threading.Thread(
        target=worker, daemon=True, name="linuxtoys-appimage-shortcuts"
    )
    thread.start()
    return thread


def find_launchers_for_target(appimage) -> list[Path]:
    """Return launchers associated with ``appimage`` (basename or family)."""
    target = Path(str(appimage))
    target_name = target.name.casefold()
    target_real = os.path.realpath(str(target))
    key = appimage_family_key(target)
    matches = []
    for launcher in iter_launchers():
        original = read_launcher_original(launcher)
        if not original:
            continue
        original_path = Path(original)
        if original_path.name.casefold() == target_name:
            matches.append(launcher)
            continue
        if os.path.realpath(original) == target_real:
            matches.append(launcher)
            continue
        current = resolve_current(original_path)
        if current is not None and (
            current.name.casefold() == target_name
            or os.path.realpath(str(current)) == target_real
        ):
            matches.append(launcher)
            continue
        if key and appimage_family_key(original_path.name) == key:
            matches.append(launcher)
    return matches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create")
    create_parser.add_argument("appimage")
    create_parser.add_argument("app_id", nargs="?")

    rewrite_parser = subparsers.add_parser("rewrite-desktop")
    rewrite_parser.add_argument("desktop")
    rewrite_parser.add_argument("old")
    rewrite_parser.add_argument("new")

    subparsers.add_parser("repair")

    resolve_parser = subparsers.add_parser("resolve")
    resolve_parser.add_argument("appimage")

    find_parser = subparsers.add_parser("find-launchers")
    find_parser.add_argument("appimage")

    args = parser.parse_args(argv)
    if args.command == "create":
        if not Path(args.appimage).is_file():
            print(f"AppImage not found: {args.appimage}", file=sys.stderr)
            return 1
        print(create_launcher(args.appimage, args.app_id))
        return 0
    if args.command == "rewrite-desktop":
        return 0 if rewrite_desktop_paths(
            args.desktop, {args.old: args.new}
        ) else 1
    if args.command == "repair":
        repaired = repair_shortcuts()
        for changed_path, old, new in repaired:
            print(f"{changed_path}: {old} -> {new}")
        return 0
    if args.command == "resolve":
        resolved = resolve_current(args.appimage)
        if resolved is None:
            return 1
        print(resolved)
        return 0
    if args.command == "find-launchers":
        for launcher in find_launchers_for_target(args.appimage):
            print(launcher)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
