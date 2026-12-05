"""Homebrew core formula snapshot for the shared AppStream-style catalog."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.request import Request, urlopen

from . import _catalog_rs
from .atomic_io import atomic_write_bytes

from .atomic_io import atomic_write_bytes, atomic_write_json

CACHE_DIR = Path(os.path.expanduser("~/.cache/linuxtoys/homebrew-catalog"))
FORMULA_PATH = CACHE_DIR / "formula.json"
SIGNAL_PATH = CACHE_DIR / "source-changed"
DEPENDENCY_PATH = CACHE_DIR / "dependency-graph.json"
API_URL = "https://formulae.brew.sh/api/formula.json"
POPULARITY_URL = "https://formulae.brew.sh/api/analytics/install-on-request/homebrew-core/365d.json"
MAX_AGE = 14 * 24 * 60 * 60
MAX_BYTES = 64 * 1024 * 1024
_LOCK = threading.RLock()
_DEPENDENCY_LOCK = threading.RLock()
logger = logging.getLogger(__name__)
_VALIDATED_SNAPSHOT = None
_DEPENDENCY_GRAPH = {"loaded": False, "graph": None}
_CHAIN_LIMIT = 20
# Installed-state checks resolve Brew once per catalog entry; PATH probing
# across tens of thousands of rows is expensive, so cache the discovery briefly
# and let install flows invalidate it when Brew may have appeared mid-session.
_EXECUTABLE_CACHE = {"path": None, "checked": 0.0}
_EXECUTABLE_CACHE_TTL = 30.0


def invalidate_executable_cache():
    """Forget the discovered Brew executable so a newly installed copy is seen."""
    _EXECUTABLE_CACHE.update({"path": None, "checked": 0.0})


def brew_executable():
    """Discover Brew without relying on a desktop session's inherited PATH."""
    now = time.monotonic()
    cached = _EXECUTABLE_CACHE
    if cached["checked"] and now - cached["checked"] < _EXECUTABLE_CACHE_TTL:
        return cached["path"]

    prefix = os.environ.get("HOMEBREW_PREFIX", "")
    candidates = [
        shutil.which("brew"),
        os.path.join(prefix, "bin", "brew") if prefix else None,
        "/home/linuxbrew/.linuxbrew/bin/brew",
        os.path.expanduser("~/.linuxbrew/bin/brew"),
        os.path.expanduser("~/.brew/bin/brew"),
        os.path.expanduser("~/.hb/bin/brew"),
    ]
    found = None
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            found = os.path.abspath(candidate)
            break
    _EXECUTABLE_CACHE.update({"path": found, "checked": now})
    return found


def enabled():
    # Presence is authoritative. No opt-in flag can leave a removed Brew enabled.
    return brew_executable() is not None


def linux_arch():
    from .architecture import label
    return label("homebrew")


def availability_fingerprint():
    executable = brew_executable()
    try:
        signal = SIGNAL_PATH.stat().st_mtime_ns
    except OSError:
        signal = 0
    return (executable, signal)


def fingerprint():
    executable = brew_executable()
    if executable is None:
        return "unavailable"
    try:
        st = FORMULA_PATH.stat()
        snapshot = (st.st_size, st.st_mtime_ns)
    except OSError:
        snapshot = None
    try:
        st = (CACHE_DIR / "popularity.json").stat()
        popularity = (st.st_size, st.st_mtime_ns)
    except OSError:
        popularity = None
    return json.dumps([executable, linux_arch(), snapshot, popularity], separators=(",", ":"))


def _valid_rows(rows):
    return isinstance(rows, list) and bool(rows) and all(
        isinstance(row, dict) and isinstance(row.get("name"), str)
        and bool(row["name"].strip()) for row in rows
    )


def valid_snapshot():
    """Validate cached metadata on a worker, including empty/corrupt snapshots."""
    global _VALIDATED_SNAPSHOT
    try:
        stat = FORMULA_PATH.stat()
        token = (os.fspath(FORMULA_PATH), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if _VALIDATED_SNAPSHOT == token:
            return True
        if not 0 < stat.st_size <= MAX_BYTES:
            return False
        valid = _catalog_rs.AppStreamGeneration.homebrew_snapshot_valid(
            os.fspath(FORMULA_PATH), MAX_BYTES)
        if valid:
            _VALIDATED_SNAPSHOT = token
        return valid
    except (OSError, ValueError, UnicodeError):
        return False


def cached_path():
    """Return valid local metadata; never download. Call on a worker."""
    return FORMULA_PATH if enabled() and valid_snapshot() else None


def binary_snapshot_available():
    """Cheap UI readiness check; the worker performs full binary validation."""
    if not enabled():
        return False
    try:
        source = FORMULA_PATH.stat()
        binary = FORMULA_PATH.with_suffix(f".{linux_arch()}.bin").stat()
        return source.st_size > 0 and binary.st_size > 0 and binary.st_mtime_ns >= source.st_mtime_ns
    except OSError:
        return False


def needs_refresh():
    if not enabled():
        return False
    if not valid_snapshot():
        return True
    try:
        return (time.time() - FORMULA_PATH.stat().st_mtime >= MAX_AGE
                or SIGNAL_PATH.exists() and SIGNAL_PATH.stat().st_mtime_ns > FORMULA_PATH.stat().st_mtime_ns)
    except OSError:
        return True


def load_or_refresh(force=False):
    """Fetch only with Brew present; retain the last valid snapshot on failure."""
    # A refresh is the point where a Brew installed since the last snapshot
    # should become visible, so do not reuse a cached discovery result.
    invalidate_executable_cache()
    if not enabled():
        return None
    with _LOCK:
        try:
            fresh = not needs_refresh()
        except OSError:
            fresh = False
        if force or not fresh:
            try:
                if not enabled():
                    return None
                request = Request(API_URL, headers={"User-Agent": "LinuxToys", "Accept": "application/json"})
                with urlopen(request, timeout=30) as response:
                    data = response.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise ValueError("Homebrew metadata exceeds the size limit")
                rows = json.loads(data)
                if not _valid_rows(rows):
                    raise ValueError("Invalid Homebrew formula metadata")
                if not enabled():
                    return None
                atomic_write_bytes(FORMULA_PATH, data, fsync=True)
            except Exception as error:
                logger.warning("Homebrew metadata refresh failed; retaining cached data: %s", error)
        return cached_path()


def _popularity_counts(payload):
    formulae = payload.get("formulae") if isinstance(payload, dict) else None
    if not isinstance(formulae, dict) or not formulae:
        raise ValueError("Invalid Homebrew analytics metadata")
    counts = {}
    for name, records in formulae.items():
        if not isinstance(name, str) or not isinstance(records, list):
            continue
        total = 0
        for record in records:
            if not isinstance(record, dict):
                continue
            count = str(record.get("count", "")).replace(",", "").strip()
            if count.isdigit():
                total += int(count)
        counts[name] = total
    if not counts:
        raise ValueError("Empty Homebrew analytics metadata")
    return counts


def refresh_popularity(force=False):
    """Fetch requested-install totals on a worker, retaining previous rankings."""
    if not enabled():
        return
    path = CACHE_DIR / "popularity.json"
    with _LOCK:
        temporary = None
        try:
            if not force and path.is_file() and time.time() - path.stat().st_mtime < MAX_AGE:
                try:
                    with path.open(encoding="utf-8") as handle:
                        cached = json.load(handle)
                except (OSError, ValueError):
                    cached = None
                if isinstance(cached, dict) and cached and all(
                        isinstance(v, int) and v >= 0 for v in cached.values()):
                    return
            request = Request(POPULARITY_URL, headers={"User-Agent": "LinuxToys", "Accept": "application/json"})
            with urlopen(request, timeout=30) as response:
                data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("Homebrew analytics exceeds the size limit")
            counts = _popularity_counts(json.loads(data))
            if not enabled():
                return
            atomic_write_json(path, counts, separators=(",", ":"), fsync=True)
        except Exception as error:
            logger.warning("Homebrew popularity refresh failed; retaining cached rankings: %s", error)
        finally:
            if temporary:
                os.unlink(temporary)


def installed_names():
    """Observe all formulae, including packages installed outside LinuxToys."""
    executable = brew_executable()
    if not executable:
        return set()
    try:
        result = subprocess.run(
            [executable, "list", "--formula", "-1"], text=True,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
            check=False, env={**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"},
        )
        if result.returncode:
            return set()
        return {line.strip().casefold() for line in result.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


def _formula_dependencies(formula):
    """Return the direct installed dependencies declared by one formula.

    Homebrew's ``runtime_dependencies`` carries the full runtime closure, with
    ``declared_directly`` marking the edges belonging to this formula. Older
    Brew releases omit that marker, so their formula metadata is used instead.
    """
    installed = [
        entry for entry in formula.get("installed") or ()
        if isinstance(entry, dict)
    ]
    runtime = []
    direct_marker_seen = False
    for entry in installed:
        for dependency in entry.get("runtime_dependencies") or ():
            if not isinstance(dependency, dict):
                continue
            name = str(
                dependency.get("full_name") or dependency.get("name") or ""
            ).strip()
            if "declared_directly" in dependency:
                direct_marker_seen = True
                if not dependency.get("declared_directly"):
                    continue
            if name:
                runtime.append(name)
    if runtime or direct_marker_seen:
        return runtime

    declared = []
    for key in ("dependencies", "recommended_dependencies"):
        for dependency in formula.get(key) or ():
            name = str(dependency or "").strip()
            if name:
                declared.append(name)
    return declared


def _entry_installed_on_request(entry):
    """Read direct-install state across current and legacy Brew JSON."""
    if "installed_on_request" in entry:
        return bool(entry.get("installed_on_request"))
    if "installed_as_dependency" in entry:
        return not bool(entry.get("installed_as_dependency"))
    return False


def _parse_dependency_graph(payload):
    """Build the installed-formula graph from ``brew info --json=v2`` output."""
    rows = payload.get("formulae") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Invalid Homebrew installed metadata")

    formulae = {}
    aliases = {}
    raw_dependencies = {}
    for formula in rows:
        if not isinstance(formula, dict):
            continue
        name = str(formula.get("name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        full_name = str(formula.get("full_name") or name).strip() or name
        installed = [
            entry for entry in formula.get("installed") or ()
            if isinstance(entry, dict)
        ]
        installed_on_request = any(
            _entry_installed_on_request(entry) for entry in installed
        )
        formulae[key] = {
            "name": name,
            "full_name": full_name,
            "installed_on_request": installed_on_request,
            "dependencies": [],
        }
        raw_dependencies[key] = _formula_dependencies(formula)
        for alias in (
            name,
            full_name,
            *(formula.get("aliases") or ()),
            *(formula.get("oldnames") or ()),
        ):
            alias = str(alias or "").strip()
            if alias:
                aliases[alias.casefold()] = key

    for key, dependencies in raw_dependencies.items():
        resolved = set()
        for dependency in dependencies:
            dependency_key = aliases.get(
                dependency.casefold(), dependency.casefold()
            )
            if dependency_key in formulae and dependency_key != key:
                resolved.add(dependency_key)
        formulae[key]["dependencies"] = sorted(resolved)

    return {"version": 1, "formulae": formulae, "aliases": aliases}


def _valid_dependency_graph(graph):
    if not isinstance(graph, dict):
        return False
    formulae = graph.get("formulae")
    aliases = graph.get("aliases")
    if not isinstance(formulae, dict) or not isinstance(aliases, dict):
        return False
    return all(
        isinstance(record, dict)
        and isinstance(record.get("dependencies"), list)
        for record in formulae.values()
    )


def _read_dependency_graph():
    try:
        graph = json.loads(DEPENDENCY_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return graph if _valid_dependency_graph(graph) else None


def dependency_graph():
    """Return the cached installed-formula graph without invoking Brew.

    The graph is collected on the installed-packages refresh worker and persisted
    next to the other Homebrew caches, so removal checks on the UI thread stay
    fast and still work before the first refresh of a session.
    """
    with _DEPENDENCY_LOCK:
        if _DEPENDENCY_GRAPH["loaded"]:
            return _DEPENDENCY_GRAPH["graph"]
        graph = _read_dependency_graph()
        if graph is None:
            graph = {"version": 1, "formulae": {}, "aliases": {}}
        _DEPENDENCY_GRAPH["graph"] = graph
        _DEPENDENCY_GRAPH["loaded"] = True
        return graph


def refresh_dependency_graph():
    """Collect installed formula dependencies from Brew and persist them.

    Runs on the installed-packages refresh worker. Any failure keeps the
    previous graph, because a transient Brew problem must not turn dependency
    protection off.
    """
    executable = brew_executable()
    if not executable:
        return dependency_graph()
    try:
        result = subprocess.run(
            [executable, "info", "--json=v2", "--installed"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
            env={**os.environ, "HOMEBREW_NO_AUTO_UPDATE": "1"},
        )
        if result.returncode:
            return dependency_graph()
        graph = _parse_dependency_graph(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, UnicodeError) as error:
        logger.warning("Homebrew dependency refresh failed: %s", error)
        return dependency_graph()

    try:
        atomic_write_json(DEPENDENCY_PATH, graph, separators=(",", ":"), fsync=True)
    except OSError as error:
        logger.warning("Could not persist Homebrew dependency graph: %s", error)
    with _DEPENDENCY_LOCK:
        _DEPENDENCY_GRAPH["graph"] = graph
        _DEPENDENCY_GRAPH["loaded"] = True
    return graph


def _reverse_dependencies(formulae):
    reverse = {}
    for name, record in formulae.items():
        for dependency in record.get("dependencies") or ():
            if dependency in formulae:
                reverse.setdefault(dependency, set()).add(name)
    return reverse


def _dependency_chains(start, formulae, reverse):
    """Shortest dependency paths from *start* up to top-level formulae."""
    chains = []

    def walk(node, path, seen):
        if len(chains) >= _CHAIN_LIMIT:
            return
        parents = sorted(reverse.get(node, ()), key=str.casefold)
        record = formulae.get(node) or {}
        if not parents or record.get("installed_on_request"):
            chains.append(path)
            return
        for parent in parents:
            if parent in seen:
                continue
            walk(parent, [*path, parent], seen | {parent})

    walk(start, [start], {start})
    return chains


def dependency_details(package):
    """Describe installed Homebrew dependents for one formula.

    Returns ``None`` when the formula is not in the installed graph. The
    ``dependents`` list holds direct installed dependents; ``chains`` holds the
    paths from each dependent up to the package that was explicitly installed.
    """
    name = str(package or "").strip()
    if not name:
        return None
    graph = dependency_graph()
    formulae = graph.get("formulae") or {}
    aliases = graph.get("aliases") or {}
    key = aliases.get(name.casefold(), name.casefold())
    record = formulae.get(key)
    if record is None:
        return None

    reverse = _reverse_dependencies(formulae)
    dependents = sorted(reverse.get(key, ()), key=str.casefold)
    chains = []
    seen_chains = set()
    for dependent in dependents:
        for chain in _dependency_chains(dependent, formulae, reverse):
            token = tuple(chain)
            if token not in seen_chains:
                seen_chains.add(token)
                chains.append(chain)
    return {
        "package": str(record.get("name") or name),
        "full_name": str(record.get("full_name") or record.get("name") or name),
        "installed_on_request": bool(record.get("installed_on_request")),
        "dependents": dependents,
        "chains": chains,
    }


def materialize_install(info):
    """Create a script only for the queued formula, using normal shell helpers."""
    name = str(info.get("homebrew_name") or info.get("package-name") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.@-]*", name):
        raise ValueError("Invalid Homebrew formula name")
    fd, path = tempfile.mkstemp(prefix="linuxtoys-homebrew-", suffix=".sh")
    import shlex
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write('#!/usr/bin/env bash\n# architectures: x86_64, aarch64\nset -eo pipefail\nsource "$SCRIPT_DIR/libs/linuxtoys.bash"\n'
                     'source "$SCRIPT_DIR/libs/packages.bash"\n'
                     f'pkg_brew {shlex.quote(name)}\n')
    os.chmod(path, 0o700)
    payload = dict(info)
    payload["path"] = path
    return payload
