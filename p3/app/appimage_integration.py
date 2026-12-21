#!/usr/bin/env python3
"""Extract desktop metadata and icons embedded in an AppImage.

The AppImage is never executed or mounted. Its SquashFS payload is read
read-only with unsquashfs, then the root desktop entry and an icon are copied
to a persistent icon directory for LinuxToys' own launcher integration.
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SQUASHFS_MAGIC = b"hsqs"
IMAGE_EXTENSIONS = (".png", ".svg", ".svgz", ".xpm", ".ico", ".jpg", ".jpeg", ".webp")
HICOLOR_SIZES = ("512x512", "256x256", "128x128", "96x96", "64x64", "48x48")


def find_squashfs_offset(data: bytes) -> int | None:
    """Return the byte offset of the first SquashFS superblock magic."""
    return data.find(SQUASHFS_MAGIC)


def _squashfs_offsets(path: Path) -> list[int]:
    """Find candidate SquashFS offsets without loading the whole AppImage."""
    candidates: list[int] = []
    overlap = len(SQUASHFS_MAGIC) - 1
    chunk_size = 1024 * 1024
    with path.open("rb") as handle:
        base = 0
        tail = b""
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            window = tail + chunk
            start = 0
            while True:
                index = window.find(SQUASHFS_MAGIC, start)
                if index < 0:
                    break
                offset = base - len(tail) + index
                if offset >= 0 and offset not in candidates:
                    candidates.append(offset)
                start = index + 1
            tail = window[-overlap:] if overlap else b""
            base += len(chunk)
    # Real AppImage payloads are normally aligned; try those first.
    return sorted(candidates, key=lambda value: (value % 512 != 0, value))


def _unsquashfs_available() -> str | None:
    return shutil.which("unsquashfs")


def _extract_appdir(appimage: Path, destination: Path) -> Path:
    unsquashfs = _unsquashfs_available()
    if not unsquashfs:
        raise RuntimeError("unsquashfs is not installed (install squashfs-tools)")
    offsets = _squashfs_offsets(appimage)
    if not offsets:
        raise RuntimeError("no SquashFS payload found in AppImage")
    last_error = ""
    for offset in offsets[:36]:
        root = destination / "squashfs-root"
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        result = subprocess.run(
            [
                unsquashfs,
                "-no-progress",
                "-no-xattrs",
                "-o",
                str(offset),
                "-d",
                str(root),
                str(appimage),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=300,
            check=False,
        )
        if result.returncode == 0 and root.is_dir():
            return root
        last_error = (result.stderr or result.stdout or "").strip()
    detail = f": {last_error}" if last_error else ""
    raise RuntimeError(f"could not extract AppImage SquashFS payload{detail}")


def _find_root_desktop(appdir: Path) -> Path | None:
    entries = sorted(
        entry
        for entry in appdir.iterdir()
        if entry.is_file() and entry.suffix.lower() == ".desktop"
    )
    for entry in entries:
        try:
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _desktop_has_main_group(text):
            return entry
    return None


def _desktop_has_main_group(text: str) -> bool:
    for line in text.splitlines():
        if line.strip() == "[Desktop Entry]":
            return True
    return False


def _parse_desktop(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    in_main = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_main = line == "[Desktop Entry]"
            continue
        if not in_main or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key not in values:
            values[key] = value.strip()
    return values


def _icon_magic_ok(path: Path) -> bool:
    try:
        head = path.read_bytes()[:512].lstrip()
    except OSError:
        return False
    if not head:
        return False
    return (
        head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith(b"<svg")
        or head.startswith(b"<?xml")
        or head.startswith(b"GIF8")
        or head.startswith(b"\xff\xd8")
        or head.startswith(b"RIFF")
    )


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _copy_icon(source: Path, icon_dir: Path, stem: str) -> Path | None:
    if not source.is_file() or not _icon_magic_ok(source):
        return None
    suffix = source.suffix.lower()
    if suffix not in IMAGE_EXTENSIONS and source.name != ".DirIcon":
        suffix = ".png"
    if source.name == ".DirIcon":
        suffix = _detect_image_suffix(source) or ".png"
    safe_stem = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in stem).strip("._-")
    if not safe_stem:
        safe_stem = "app"
    destination = icon_dir / f"{safe_stem}-icon{suffix}"
    try:
        shutil.copy2(source, destination)
    except OSError:
        return None
    return destination


def _detect_image_suffix(path: Path) -> str | None:
    try:
        head = path.read_bytes()[:32].lstrip()
    except OSError:
        return None
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"<svg") or head.startswith(b"<?xml"):
        return ".svg"
    if head.startswith(b"GIF8"):
        return ".gif"
    if head.startswith(b"\xff\xd8"):
        return ".jpg"
    return None


def _diricon_target(appdir: Path) -> Path | None:
    diricon = appdir / ".DirIcon"
    if not diricon.exists():
        return None
    try:
        if diricon.is_symlink():
            target = (appdir / os.readlink(diricon)).resolve()
            if _is_inside(target, appdir) and target.is_file():
                return target
            return None
        if not diricon.is_file():
            return None
        if _icon_magic_ok(diricon):
            return diricon
        raw = diricon.read_bytes()[:1024]
        if len(raw) <= 1024 and b"\n" not in raw.rstrip(b"\n"):
            linked = raw.decode("utf-8", errors="ignore").strip()
            if linked and not os.path.isabs(linked):
                target = (appdir / linked).resolve()
                if _is_inside(target, appdir) and target.is_file():
                    return target
            elif linked:
                target = Path(linked).resolve()
                if _is_inside(target, appdir) and target.is_file():
                    return target
    except OSError:
        return None
    return None


def _icon_candidates(appdir: Path, desktop_icon: str) -> list[Path]:
    names: list[str] = []
    raw = desktop_icon.strip().strip('"').strip("'")
    if raw:
        candidate = raw
        lowered = candidate.lower()
        for extension in (".svgz", ".svg", ".png", ".xpm", ".ico", ".jpg", ".jpeg", ".webp"):
            if lowered.endswith(extension):
                candidate = candidate[: -len(extension)]
                break
        candidate = os.path.basename(candidate)
        if candidate and candidate not in names:
            names.append(candidate)
    candidates: list[Path] = []
    diricon = _diricon_target(appdir)
    if diricon is not None:
        candidates.append(diricon)
    for name in names:
        for extension in (".svg", ".png", ".svgz", ".xpm"):
            candidates.append(appdir / f"{name}{extension}")
        candidates.append(appdir / "usr/share/icons/hicolor/scalable/apps" / f"{name}.svg")
        for size in HICOLOR_SIZES:
            for extension in (".png", ".svg"):
                candidates.append(
                    appdir / "usr/share/icons/hicolor" / size / "apps" / f"{name}{extension}"
                )
        candidates.extend(
            [
                appdir / f"usr/share/pixmaps/{name}.png",
                appdir / f"usr/share/pixmaps/{name}.svg",
            ]
        )
    return candidates


def _find_icon(appdir: Path, desktop_icon: str, icon_dir: Path) -> Path | None:
    stem = desktop_icon or appdir.name
    seen: set[Path] = set()
    for candidate in _icon_candidates(appdir, desktop_icon):
        if candidate in seen:
            continue
        seen.add(candidate)
        copied = _copy_icon(candidate, icon_dir, stem)
        if copied is not None:
            return copied
    return None


def _quote_exec_arg(value: str) -> str:
    if value and all(ch.isalnum() or ch in "/._-+:=@" for ch in value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
    return f'"{escaped}"'


def _rewrite_exec(original: str, appimage: Path) -> str:
    env_assignments: list[str] = []
    trailing: list[str] = []
    try:
        tokens = shlex.split(original, posix=True)
    except ValueError:
        tokens = []
    index = 0
    if tokens and os.path.basename(tokens[0]) == "env":
        index = 1
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("-"):
                index += 1
                continue
            if "=" in token and not token.startswith("="):
                env_assignments.append(token)
                index += 1
                continue
            index += 1
            break
    elif tokens:
        index = 1
    trailing = tokens[index:]
    parts = ["env", *env_assignments] if env_assignments else []
    parts.append(_quote_exec_arg(str(appimage)))
    parts.extend(_quote_exec_arg(token) for token in trailing)
    return " ".join(parts)


def _rewrite_desktop(
    text: str,
    appimage: Path,
    icon_path: Path | None,
    desktop_values: dict[str, str],
    appimage_name: str,
) -> str:
    lines = text.splitlines()
    output: list[str] = []
    main_group = False
    action_group = False
    seen_keys: set[str] = set()
    original_exec = desktop_values.get("Exec", "")
    rewritten_exec = _rewrite_exec(original_exec, appimage)
    fallback_name = desktop_values.get("Name") or appimage_name
    for raw_line in lines:
        stripped = raw_line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if main_group:
                output.extend(
                    _missing_main_keys(
                        seen_keys,
                        rewritten_exec,
                        icon_path,
                        appimage,
                        fallback_name,
                    )
                )
            main_group = stripped == "[Desktop Entry]"
            action_group = stripped.startswith("[Desktop Action ")
            output.append(raw_line)
            continue
        if (main_group or action_group) and stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key == "Exec":
                if action_group:
                    output.append(f"Exec={_rewrite_exec(stripped.split('=', 1)[1].strip(), appimage)}")
                else:
                    output.append(f"Exec={rewritten_exec}")
                seen_keys.add(key)
                continue
            if key == "Icon" and icon_path is not None:
                output.append(f"Icon={icon_path}")
                if main_group:
                    seen_keys.add(key)
                continue
            if main_group and key in ("TryExec", "Type"):
                if key == "TryExec":
                    output.append(f"TryExec={str(appimage)}")
                else:
                    output.append("Type=Application")
                seen_keys.add(key)
                continue
            if main_group:
                seen_keys.add(key)
        output.append(raw_line)
    if main_group:
        output.extend(
            _missing_main_keys(
                seen_keys,
                rewritten_exec,
                icon_path,
                appimage,
                fallback_name,
            )
        )
    return "\n".join(output).rstrip("\n") + "\n"


def _missing_main_keys(
    seen_keys: set[str],
    rewritten_exec: str,
    icon_path: Path | None,
    appimage: Path,
    fallback_name: str,
) -> list[str]:
    additions: list[str] = []
    if "Type" not in seen_keys:
        additions.append("Type=Application")
    if "Name" not in seen_keys:
        additions.append(f"Name={fallback_name}")
    if "Exec" not in seen_keys:
        additions.append(f"Exec={rewritten_exec}")
    if "TryExec" not in seen_keys:
        additions.append(f"TryExec={appimage}")
    if "Icon" not in seen_keys:
        additions.append(f"Icon={icon_path}" if icon_path else "Icon=application-x-executable")
    return additions


def _strip_scalar(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def extract(appimage: Path, icon_dir: Path) -> dict[str, str]:
    if not appimage.is_file():
        raise RuntimeError(f"AppImage not found: {appimage}")
    if not _unsquashfs_available():
        raise RuntimeError("unsquashfs is not installed (install squashfs-tools)")
    icon_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="linuxtoys-appimage-") as workdir:
        appdir = _extract_appdir(appimage, Path(workdir))
        desktop_file = _find_root_desktop(appdir)
        if desktop_file is None:
            raise RuntimeError("no desktop entry found in AppImage root")
        desktop_text = desktop_file.read_text(encoding="utf-8", errors="replace")
        values = _parse_desktop(desktop_text)
        icon_path = _find_icon(appdir, values.get("Icon", ""), icon_dir)
        appimage_name = values.get("Name") or appimage.stem
        icon_value = str(icon_path) if icon_path else values.get("Icon", "")
        # Re-run icon lookup when the original Icon= was a themed name: use it
        # as the stem for the persistent copy name if needed.
        if icon_path is not None and values.get("Icon"):
            # Keep the copied filename stable and descriptive.
            icon_value = str(icon_path)
        rewritten = _rewrite_desktop(
            desktop_text,
            appimage.resolve(),
            icon_path,
            values,
            appimage_name,
        )
        desktop_output = icon_dir / "app.desktop"
        desktop_output.write_text(rewritten, encoding="utf-8")
        return {
            "desktop_path": str(desktop_output),
            "name": _strip_scalar(values.get("Name") or appimage_name),
            "comment": _strip_scalar(values.get("Comment", "")),
            "icon": _strip_scalar(icon_value),
            "categories": _strip_scalar(values.get("Categories", "")),
            "terminal": _strip_scalar(values.get("Terminal", "")),
            "wmclass": _strip_scalar(values.get("StartupWMClass", "")),
        }


def _emit_metadata(metadata: dict[str, str]) -> None:
    chunks: list[bytes] = []
    for key in ("desktop_path", "name", "comment", "icon", "categories", "terminal", "wmclass"):
        value = metadata.get(key, "").replace("\0", "")
        chunks.append(key.encode("utf-8") + b"\0" + value.encode("utf-8") + b"\0")
    sys.stdout.buffer.write(b"".join(chunks))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    extract_parser = subparsers.add_parser("extract", help="extract desktop metadata and icon")
    extract_parser.add_argument("appimage", type=Path)
    extract_parser.add_argument("icon_dir", type=Path)
    args = parser.parse_args(argv)
    if args.command == "extract":
        try:
            metadata = extract(args.appimage, args.icon_dir)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"appimage_integration: {exc}", file=sys.stderr)
            return 1
        _emit_metadata(metadata)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
