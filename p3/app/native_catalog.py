"""Native distribution package catalog for packages without AppStream metadata.

The snapshot is collected from the host's own package manager (APT, DNF or
pacman), cached under ``~/.cache/linuxtoys/native-catalog`` and read by the
Rust ``NativeCatalog`` for lazy browse/search. Packages already represented by
an AppStream native component are filtered out when the Rust catalog is built,
so only native packages without AppStream metadata appear in the standalone
Native Packages "Other Packages" subcategory.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import _catalog_rs
from .atomic_io import atomic_write_json
from .compat import get_linuxtoys_cache_dir, get_system_compat_keys

CACHE_DIR = Path(get_linuxtoys_cache_dir()) / "native-catalog"
PACKAGES_PATH = CACHE_DIR / "packages.json"
STATE_PATH = CACHE_DIR / "state.json"
SNAPSHOT_SCHEMA = 1
REFRESH_SECONDS = 14 * 24 * 60 * 60
FAILURE_RETRY_SECONDS = 6 * 60 * 60
QUERY_TIMEOUT = 180

_NATIVE_FAMILIES = {
    "debian": "_debian_packages",
    "ubuntu": "_debian_packages",
    "tuxedo": "_debian_packages",
    "fedora": "_fedora_packages",
    "rhel": "_fedora_packages",
    "arch": "_arch_packages",
    "cachy": "_arch_packages",
    "manjaro": "_arch_packages",
    "suse": "_suse_packages",
    "solus": "_solus_packages",
}
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BLOCKED_HOST_KEYS = frozenset({
    "ostree",
    "ublue",
    "steamos",
    "dakota",
    "gnomeos",
    "kde-linux",
})

_LOGGER = logging.getLogger(__name__)

_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_CATALOG = None
_CATALOG_KEY = None
_NATIVE_BADGE = None


def _compat_keys() -> set[str]:
    try:
        return set(get_system_compat_keys())
    except Exception:
        return set()


def supported() -> bool:
    """Whether this host has a native package catalog LinuxToys may offer."""
    keys = _compat_keys()
    if _BLOCKED_HOST_KEYS.intersection(keys):
        return False
    return any(builder for key, builder in _NATIVE_FAMILIES.items() if key in keys)


def _read_state() -> dict:
    try:
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _snapshot_valid() -> bool:
    try:
        return PACKAGES_PATH.is_file() and PACKAGES_PATH.stat().st_size > 2
    except OSError:
        return False


def cache_needs_refresh(now: float | None = None) -> bool:
    if not supported():
        return False
    now = time.time() if now is None else float(now)
    if not _snapshot_valid():
        return True
    state = _read_state()
    try:
        updated = float(state.get("updated") or PACKAGES_PATH.stat().st_mtime)
    except (OSError, TypeError, ValueError):
        return True
    failed = bool(state.get("failed"))
    limit = FAILURE_RETRY_SECONDS if failed else REFRESH_SECONDS
    return now - updated >= limit


def enabled() -> bool:
    """Whether the Native Packages category should be offered."""
    return supported() and _snapshot_valid()


def _run(
    command: list[str], timeout: int = QUERY_TIMEOUT, *, utf8: bool = False
) -> str | None:
    env = os.environ.copy()
    if utf8:
        # eopkg 4.x/5.x encodes its output using the locale; a forced C locale
        # aborts on any non-ASCII package summary instead of listing packages.
        locale_value = (
            env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
        )
        if "utf" not in locale_value.lower():
            env["LC_ALL"] = "C.UTF-8"
            env["LANG"] = "C.UTF-8"
        env["PYTHONIOENCODING"] = "utf-8"
    else:
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _record(packages: dict, name: str, summary: str = "", version: str = "") -> None:
    name = str(name or "").strip()
    if not name:
        return
    existing = packages.get(name)
    if existing is not None:
        if not existing.get("summary") and summary:
            existing["summary"] = str(summary).strip()
        if not existing.get("version") and version:
            existing["version"] = str(version).strip()
        return
    packages[name] = {
        "name": name,
        "summary": str(summary or "").strip(),
        "version": str(version or "").strip(),
    }


def _debian_packages() -> dict:
    packages: dict[str, dict] = {}
    output = _run(["apt-cache", "dumpavail"], timeout=QUERY_TIMEOUT)
    if output:
        name = summary = version = ""
        for raw_line in [*output.splitlines(), ""]:
            line = raw_line.rstrip("\r")
            if not line.strip():
                if name:
                    _record(packages, name, summary, version)
                name = summary = version = ""
                continue
            if line.startswith("Package:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("Version:") and not version:
                version = line.split(":", 1)[1].strip()
            elif line.startswith("Description-en:") and not summary:
                summary = line.split(":", 1)[1].strip()
            elif line.startswith("Description:") and not summary:
                summary = line.split(":", 1)[1].strip()
    if packages:
        return packages

    output = _run(["apt-cache", "pkgnames"], timeout=QUERY_TIMEOUT) or ""
    for line in output.splitlines():
        _record(packages, line)
    installed = _run(
        ["dpkg-query", "-W", "-f=${Package}\t${Version}\n"], timeout=60
    ) or ""
    for line in installed.splitlines():
        parts = line.split("\t", 1)
        name = parts[0].split(":", 1)[0] if parts else ""
        if name:
            existing = packages.get(name)
            _record(packages, name, "", parts[1].strip() if existing is None and len(parts) > 1 else "")
            if existing is not None and len(parts) > 1 and not existing.get("version"):
                existing["version"] = parts[1].strip()
    return packages


def _fedora_packages() -> dict:
    packages: dict[str, dict] = {}
    query = [
        "repoquery",
        "--available",
        "--qf",
        "%{name}\t%{version}\t%{summary}\n",
    ]
    binary = "dnf5" if shutil.which("dnf5") else ("dnf" if shutil.which("dnf") else "")
    output = None
    if binary:
        command = [binary, "--quiet", *query] if binary == "dnf5" else [binary, *query]
        output = _run([*command, "--cacheonly"], timeout=60)
        if not output or not output.strip():
            output = _run(command, timeout=QUERY_TIMEOUT)
    if output:
        for line in output.splitlines():
            parts = line.split("\t")
            if not parts:
                continue
            name = parts[0].strip()
            version = parts[1].strip() if len(parts) > 1 else ""
            summary = "\t".join(parts[2:]).strip() if len(parts) > 2 else ""
            _record(packages, name, summary, version)
    installed = _run(
        ["rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}\t%{SUMMARY}\n"], timeout=60
    ) or ""
    for line in installed.splitlines():
        parts = line.split("\t")
        if not parts:
            continue
        name = parts[0].strip()
        version = parts[1].strip() if len(parts) > 1 else ""
        summary = "\t".join(parts[2:]).strip() if len(parts) > 2 else ""
        _record(packages, name, summary, version)
    return packages


def _arch_descriptions() -> dict[str, str]:
    output = _run(["pacman", "-Si", "--color", "never"], timeout=QUERY_TIMEOUT)
    if not output:
        return {}
    summaries: dict[str, str] = {}
    name = ""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            name = ""
            continue
        if " : " not in line:
            continue
        key, value = line.split(" : ", 1)
        key = key.strip()
        value = value.strip()
        if key == "Name":
            name = value
        elif key == "Description" and name and name not in summaries:
            summaries[name] = value
    return summaries


def _arch_packages() -> dict:
    packages: dict[str, dict] = {}
    descriptions = _arch_descriptions()
    output = _run(["pacman", "-Sl", "--color", "never"], timeout=QUERY_TIMEOUT) or ""
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name = parts[1]
        version = parts[2]
        _record(packages, name, descriptions.get(name, ""), version)
    installed = _run(["pacman", "-Q", "--color", "never"], timeout=60) or ""
    for line in installed.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, version = parts[0], parts[1]
        _record(packages, name, descriptions.get(name, ""), version)
    return packages


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", text)


def _suse_packages() -> dict:
    packages: dict[str, dict] = {}
    command = [
        "zypper",
        "--xmlout",
        "--non-interactive",
        "--no-refresh",
        "search",
        "--type",
        "package",
        "--details",
    ]
    output = _run(command, timeout=QUERY_TIMEOUT)
    if not output or not output.strip():
        output = _run(
            [
                "zypper",
                "--xmlout",
                "--non-interactive",
                "search",
                "--type",
                "package",
                "--details",
            ],
            timeout=QUERY_TIMEOUT,
        )
    if output:
        try:
            root = ET.fromstring(output)
        except ET.ParseError:
            root = None
        if root is not None:
            for solvable in root.iter("solvable"):
                if str(solvable.get("kind") or "").strip().lower() not in ("", "package"):
                    continue
                name = solvable.get("name") or ""
                summary = solvable.get("summary") or ""
                edition = solvable.get("edition") or solvable.get("version") or ""
                _record(packages, name, summary, edition)
    if not packages:
        # Plain output fallback: status | name | summary | type.
        output = _run(
            [
                "zypper",
                "--non-interactive",
                "--no-refresh",
                "search",
                "--type",
                "package",
            ],
            timeout=QUERY_TIMEOUT,
        ) or ""
        for line in output.splitlines():
            if "|" not in line:
                continue
            columns = [column.strip() for column in line.split("|")]
            if len(columns) < 3:
                continue
            name = columns[1]
            summary = columns[2]
            if name.lower() in ("name", "solvable"):
                continue
            _record(packages, name, summary)
    installed = _run(
        ["rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}\t%{SUMMARY}\n"], timeout=60
    ) or ""
    for line in installed.splitlines():
        parts = line.split("\t")
        if not parts:
            continue
        name = parts[0].strip()
        version = parts[1].strip() if len(parts) > 1 else ""
        summary = "\t".join(parts[2:]).strip() if len(parts) > 2 else ""
        _record(packages, name, summary, version)
    return packages


def _eopkg_list(command: str) -> list[tuple[str, str]]:
    output = _run(
        ["eopkg", "--no-color", command], timeout=QUERY_TIMEOUT, utf8=True
    )
    if not output:
        output = _run(["eopkg", command], timeout=QUERY_TIMEOUT, utf8=True)
    rows: list[tuple[str, str]] = []
    for raw_line in _strip_ansi(output or "").splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("repository :"):
            continue
        if " - " in line:
            name, summary = line.split(" - ", 1)
        else:
            name, summary = line, ""
        name = name.strip()
        if not name or " " in name:
            continue
        rows.append((name, summary.strip()))
    return rows


def _solus_packages() -> dict:
    packages: dict[str, dict] = {}
    for name, summary in _eopkg_list("list-available"):
        _record(packages, name, summary)
    for name, summary in _eopkg_list("list-installed"):
        _record(packages, name, summary)
    return packages


_BUILDERS = {
    "_debian_packages": _debian_packages,
    "_fedora_packages": _fedora_packages,
    "_arch_packages": _arch_packages,
    "_suse_packages": _suse_packages,
    "_solus_packages": _solus_packages,
}


def _discover_packages() -> dict:
    keys = _compat_keys()
    for key in sorted(_NATIVE_FAMILIES, key=lambda value: (value not in keys, value)):
        if key in keys:
            builder = _BUILDERS.get(_NATIVE_FAMILIES[key])
            if builder is not None:
                return builder()
    return {}


def load_or_refresh(force: bool = False) -> dict:
    """Refresh the cached native package snapshot (call from a worker).

    Discovery runs under a dedicated refresh lock, never under ``_LOCK``:
    package-manager queries (apt-cache/pacman/dnf/eopkg) can take seconds to
    minutes, and foreground catalog reads (search/browse) must never wait for a
    background refresh. ``_LOCK`` only protects in-memory cache publication.
    """
    if not supported():
        return {"success": False, "changed": False, "count": 0}
    with _REFRESH_LOCK:
        with _LOCK:
            if not force and not cache_needs_refresh():
                return {
                    "success": True,
                    "changed": False,
                    "count": len(_read_packages_snapshot()),
                }
        before = None
        try:
            stat = PACKAGES_PATH.stat()
            before = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            before = None
        packages = _discover_packages()
        now = int(time.time())
        if not packages:
            _LOGGER.warning(
                "Native package discovery returned no packages for compat keys %s",
                sorted(_compat_keys()),
            )
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                atomic_write_json(
                    STATE_PATH,
                    {"schema": SNAPSHOT_SCHEMA, "updated": now, "failed": True},
                )
            except Exception:
                pass
            return {"success": False, "changed": False, "count": 0}
        rows = sorted(
            packages.values(),
            key=lambda item: str(item.get("name") or "").casefold(),
        )
        payload = {"schema": SNAPSHOT_SCHEMA, "packages": rows}
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_json(PACKAGES_PATH, payload)
            atomic_write_json(
                STATE_PATH,
                {"schema": SNAPSHOT_SCHEMA, "updated": now, "failed": False},
            )
        except Exception:
            return {"success": False, "changed": False, "count": 0}
        _clear_catalog()
        after = None
        try:
            stat = PACKAGES_PATH.stat()
            after = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            after = None
        return {
            "success": True,
            "changed": before != after,
            "count": len(rows),
        }


def _read_packages_snapshot() -> list[dict]:
    try:
        value = json.loads(PACKAGES_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(value, dict):
        rows = value.get("packages")
    else:
        rows = value
    return rows if isinstance(rows, list) else []


def _clear_catalog() -> None:
    global _CATALOG, _CATALOG_KEY
    with _LOCK:
        _CATALOG = None
        _CATALOG_KEY = None


def _excluded_packages() -> tuple[str, ...]:
    """Package names already represented by AppStream native components."""
    try:
        from . import appstream_parser
    except Exception:
        return ()
    try:
        with appstream_parser._CACHE_LOCK:
            context = appstream_parser._LAST_LOAD_CONTEXT
        if context is None:
            return ()
        catalog = appstream_parser._runtime_catalog(*context)
        names = catalog.native_package_names()
        return tuple(sorted(str(name) for name in (names or ()) if str(name).strip()))
    except Exception:
        return ()


def _catalog():
    global _CATALOG, _CATALOG_KEY
    if not enabled():
        return None
    catalog_class = getattr(_catalog_rs, "NativeCatalog", None)
    if catalog_class is None:
        return None
    try:
        stat = PACKAGES_PATH.stat()
        snapshot_key = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None
    excluded = _excluded_packages()
    key = (snapshot_key, excluded)
    with _LOCK:
        if _CATALOG is not None and _CATALOG_KEY == key:
            return _CATALOG
    # Build the Rust catalog without holding _LOCK so a foreground search
    # cannot block a background refresh's cache publication (or vice versa).
    try:
        catalog = catalog_class(os.fspath(PACKAGES_PATH), list(excluded))
    except Exception:
        return None
    with _LOCK:
        if _CATALOG is not None and _CATALOG_KEY == key:
            return _CATALOG
        _CATALOG = catalog
        _CATALOG_KEY = key
        return _CATALOG


def _native_badge() -> str:
    global _NATIVE_BADGE
    if _NATIVE_BADGE is None:
        try:
            from . import appstream_parser

            _NATIVE_BADGE = appstream_parser._native_distro_badge() or ""
        except Exception:
            _NATIVE_BADGE = ""
    return _NATIVE_BADGE


def _materialize(entry: dict | None) -> dict | None:
    if not isinstance(entry, dict):
        return None
    info = dict(entry)
    if not info.get("name"):
        return None
    badge = _native_badge()
    if badge and not info.get("native_distro_badge"):
        info["native_distro_badge"] = badge
    return info


class NativeEntriesView:
    """Lazy sequence over the Rust native package catalog."""

    def __init__(self, catalog):
        self._catalog = catalog
        self._length = int(len(catalog))

    def __len__(self) -> int:
        return self._length

    def __getitem__(self, key):
        if isinstance(key, slice):
            start, stop, step = key.indices(self._length)
            if step != 1:
                return [self[index] for index in range(start, stop, step)]
            if stop <= start:
                return []
            return [
                item
                for item in (
                    _materialize(entry)
                    for entry in self._catalog.browse(start, stop - start)
                )
                if item is not None
            ]
        index = int(key)
        if index < 0:
            index += self._length
        if index < 0 or index >= self._length:
            raise IndexError(index)
        entries = self._catalog.browse(index, 1)
        if not entries:
            raise IndexError(index)
        item = _materialize(entries[0])
        if item is None:
            raise IndexError(index)
        return item


def browse_entries(limit: int = 0, offset: int = 0):
    """Return a lazy view (default) or a bounded slice of native packages."""
    catalog = _catalog()
    if catalog is None:
        return []
    limit = int(limit or 0)
    offset = max(0, int(offset or 0))
    if limit <= 0 and offset == 0:
        return NativeEntriesView(catalog)
    return [
        item
        for item in (
            _materialize(entry) for entry in catalog.browse(offset, limit)
        )
        if item is not None
    ]


def search_entries(
    query: str, limit: int = 100, fuzzy: bool = False
) -> list[tuple[dict, int]]:
    catalog = _catalog()
    if catalog is None:
        return []
    value = str(query or "").strip()
    if not value:
        return []
    matches = (
        catalog.search_fuzzy(value, int(limit))
        if fuzzy
        else catalog.search(value, int(limit))
    )
    results = []
    for entry, score in matches:
        item = _materialize(entry)
        if item is not None:
            results.append((item, int(score)))
    return results
