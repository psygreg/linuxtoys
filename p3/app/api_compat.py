"""Library/script API compatibility for live-synchronized catalogs.

The scripts catalog is synchronized independently of the application release.
When the application's Bash libraries gain, change or remove a function, a
script in the live catalog that uses that function may depend on behaviour the
installed application does not ship yet. This module compares the libraries
installed with the running app against the current ``master`` libraries and
hides catalog entries whose referenced functions changed after the release
baseline recorded by ``p3/update_version.py``.

Remote state is cached in the LinuxToys cache directory. A refresh asks GitHub
for the current ``master`` HEAD; when it matches the cached comparison commit,
no library files are downloaded. A changed HEAD lists ``p3/libs`` once and only
changed blobs are fetched, so later checks work in deltas instead of
downloading the whole library tree. Failures keep the previous state and never
block the application: the release version gate remains the authority for
installations that cannot update.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Mapping

from .atomic_io import atomic_write_json
from .dev_mode import is_dev_mode_enabled
from .release_base import RELEASE_BASE_COMMIT

try:
    from .updater import __version__ as APP_VERSION
except Exception:  # pragma: no cover - updater package is always shipped
    APP_VERSION = ""

SCHEMA = 3
STATE_FILENAME = "library-api.json"

_REPO_OWNER = "psygreg"
_REPO_NAME = "linuxtoys"
_LIBS_PATH = "p3/libs"
_GITHUB_API = f"https://api.github.com/repos/{_REPO_OWNER}/{_REPO_NAME}"
_RAW_BASE = f"https://raw.githubusercontent.com/{_REPO_OWNER}/{_REPO_NAME}"
_NETWORK_TIMEOUT = 8

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FUNCTION_START_RE = re.compile(
    r"(?m)^[ \t]*(?:"
    r"(?:function[ \t]+)([A-Za-z_][A-Za-z0-9_]*)[ \t]*(?:\([ \t]*\))?"
    r"|([A-Za-z_][A-Za-z0-9_]*)[ \t]*\([ \t]*\)"
    r")[ \t]*(?:\n[ \t]*)?\{"
)

_STATE_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_STATE: dict[str, Any] | None = None
_STATE_SIGNATURE: tuple[int, int] | None = None

# Functions the materialized repository/AppStream scripts themselves invoke.
# Hook scripts and inline overrides are scanned separately.
_INSTALL_TYPE_FUNCTIONS: dict[str, frozenset[str]] = {
    "git": frozenset({"pkg_fromrelease"}),
    "tar": frozenset({"pkg_fromrelease"}),
    "bin": frozenset({"pkg_fromrelease"}),
    "make": frozenset({"pkg_make"}),
    "flathub": frozenset({"pkg_flat"}),
    "snap": frozenset({"pkg_snap"}),
    "native": frozenset({"pkg_install"}),
    "url": frozenset({"pkg_fromurl"}),
    "external": frozenset({"die"}),
}
_DEPENDENCY_FUNCTIONS: dict[str, frozenset[str]] = {
    "native": frozenset({"pkg_install"}),
    "flathub": frozenset({"pkg_flat"}),
    "homebrew": frozenset({"pkg_brew"}),
    "snap": frozenset({"pkg_snap"}),
}


def _libs_dir() -> Path:
    """Return the Bash libraries shipped with this application."""
    return Path(__file__).resolve().parent.parent / "libs"


def _state_path() -> str:
    """Return the persistent comparison cache path for this host."""
    try:
        from .compat import get_linuxtoys_cache_dir

        cache_dir = get_linuxtoys_cache_dir()
    except Exception:
        cache_dir = os.path.expanduser("~/.cache/linuxtoys")
    return os.path.join(cache_dir, STATE_FILENAME)


def _release_base() -> str:
    return str(RELEASE_BASE_COMMIT or "").strip()


def _app_version() -> str:
    return str(APP_VERSION or "").strip()


def _normalize_function_body(body: str) -> str:
    """Normalize line endings/trailing spaces so formatting-only edits are stable."""
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip("\n")


def _mask_bash(text: str) -> str:
    """Blank strings, comments and here-document bodies while preserving offsets.

    Function discovery must not mistake braces inside messages, comments or
    generated files for structure. Newlines are preserved so line-anchored
    function declarations keep working.
    """
    out = list(text)
    length = len(text)
    index = 0
    quote = ""
    heredocs: list[tuple[str, bool]] = []

    while index < length:
        char = text[index]

        if quote:
            if quote in ("'", '"', "`") and char == "\\" and quote != "'":
                if char != "\n":
                    out[index] = " "
                if index + 1 < length:
                    if text[index + 1] != "\n":
                        out[index + 1] = " "
                    index += 2
                else:
                    index += 1
                continue
            if char == quote:
                quote = ""
            if char != "\n":
                out[index] = " "
            index += 1
            continue

        if char in ("'", '"', "`"):
            quote = char
            out[index] = " "
            index += 1
            continue

        if char == "\\":
            out[index] = " "
            if index + 1 < length and text[index + 1] != "\n":
                out[index + 1] = " "
                index += 2
            else:
                index += 1
            continue

        if char == "#" and (
            index == 0 or text[index - 1] in " \t\n;|&"
        ):
            while index < length and text[index] != "\n":
                out[index] = " "
                index += 1
            continue

        if (
            char == "<"
            and index + 1 < length
            and text[index + 1] == "<"
            and not (index + 2 < length and text[index + 2] == "<")
        ):
            cursor = index + 2
            strip_tabs = False
            if cursor < length and text[cursor] == "-":
                strip_tabs = True
                cursor += 1
            while cursor < length and text[cursor] in " \t":
                cursor += 1

            delimiter_chars: list[str] = []
            delimiter_quote = ""
            while cursor < length:
                current = text[cursor]
                if delimiter_quote:
                    if current == delimiter_quote:
                        delimiter_quote = ""
                    elif (
                        delimiter_quote == '"'
                        and current == "\\"
                        and cursor + 1 < length
                    ):
                        delimiter_chars.append(text[cursor + 1])
                        cursor += 1
                    else:
                        delimiter_chars.append(current)
                else:
                    if current in ("'", '"'):
                        delimiter_quote = current
                    elif current in " \t\n;|&()<>":
                        break
                    elif current == "\\" and cursor + 1 < length:
                        delimiter_chars.append(text[cursor + 1])
                        cursor += 1
                    else:
                        delimiter_chars.append(current)
                cursor += 1

            delimiter = "".join(delimiter_chars)
            # ``(( x << bits ))`` is an arithmetic shift, not a here-document.
            # Real delimiters in the shipped libraries are words/quoted words.
            if delimiter and (delimiter[0].isalpha() or delimiter[0] in "_\\'\""):
                heredocs.append((delimiter, strip_tabs))
                index = cursor
                continue
            # Not a here-document: keep scanning the operator's operands.
            index += 2
            continue

        if char == "\n" and heredocs:
            index += 1
            while heredocs:
                delimiter, strip_tabs = heredocs.pop(0)
                while index < length:
                    line_end = text.find("\n", index)
                    if line_end == -1:
                        line_end = length
                    line = text[index:line_end]
                    comparison = line.lstrip("\t") if strip_tabs else line
                    mask_end = min(line_end + 1, length)
                    for position in range(index, mask_end):
                        if text[position] != "\n":
                            out[position] = " "
                    index = line_end + 1 if line_end < length else length
                    if comparison == delimiter:
                        break
            continue

        index += 1

    return "".join(out)


def parse_functions(text: str) -> dict[str, str]:
    """Return top-level Bash function names mapped to normalized body hashes."""
    if not text:
        return {}

    masked = _mask_bash(text)
    functions: dict[str, str] = {}
    occupied_until = -1

    for match in _FUNCTION_START_RE.finditer(masked):
        if match.start() < occupied_until:
            continue
        brace = masked.find("{", match.start(), match.end())
        if brace == -1:
            continue

        depth = 0
        end = -1
        for position in range(brace, len(masked)):
            current = masked[position]
            if current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    end = position
                    break
        if end == -1:
            continue

        name = match.group(1) or match.group(2)
        if not name:
            continue
        body = text[match.start():end + 1]
        functions[name] = hashlib.sha256(
            _normalize_function_body(body).encode("utf-8")
        ).hexdigest()
        occupied_until = end + 1

    return functions


def _read_library_texts() -> dict[str, str]:
    """Return every shipped ``*.bash`` library keyed by filename."""
    texts: dict[str, str] = {}
    try:
        files = sorted(_libs_dir().glob("*.bash"))
    except OSError:
        return texts
    for path in files:
        if not path.is_file():
            continue
        try:
            texts[path.name] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
    return texts


def _library_snapshots(texts: Mapping[str, str]) -> dict[str, dict[str, str]]:
    return {name: parse_functions(text) for name, text in texts.items()}


def _git_blob_sha(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data, usedforsecurity=False).hexdigest()


def _compute_unsafe(
    local: Mapping[str, Mapping[str, str]],
    remote: Mapping[str, Mapping[str, str]],
) -> frozenset[str]:
    """Return functions whose definition differs between baseline and remote."""
    names: set[str] = set()
    for functions in local.values():
        names.update(functions)
    for functions in remote.values():
        names.update(functions)

    unsafe: set[str] = set()
    for name in names:
        local_hashes = frozenset(
            functions[name]
            for functions in local.values()
            if name in functions
        )
        remote_hashes = frozenset(
            functions[name]
            for functions in remote.values()
            if name in functions
        )
        if local_hashes != remote_hashes:
            unsafe.add(name)
    return frozenset(unsafe)


def _state_signature(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _read_state_file(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return None
    if not isinstance(data.get("base_commit"), str):
        return None
    if not isinstance(data.get("files"), dict):
        return None
    unsafe = data.get("unsafe_functions")
    if not isinstance(unsafe, list):
        return None
    data["unsafe_functions"] = [value for value in unsafe if isinstance(value, str)]
    baseline_files = data.get("baseline_files")
    if baseline_files is not None:
        if not isinstance(baseline_files, dict):
            return None
        data["baseline_files"] = {
            str(path): str(sha)
            for path, sha in baseline_files.items()
            if isinstance(path, str) and isinstance(sha, str)
        }
    else:
        data["baseline_files"] = {}
    return data


def _load_state() -> dict[str, Any] | None:
    """Read the persistent state, reusing it until the file changes on disk."""
    global _STATE, _STATE_SIGNATURE

    path = _state_path()
    signature = _state_signature(path)
    with _STATE_LOCK:
        if _STATE is not None and _STATE_SIGNATURE == signature:
            return _STATE
        if signature is None:
            _STATE = None
            _STATE_SIGNATURE = None
            return None
        state = _read_state_file(path)
        _STATE = state
        _STATE_SIGNATURE = signature
        return state


def _store_state(state: dict[str, Any]) -> None:
    global _STATE, _STATE_SIGNATURE

    path = _state_path()
    atomic_write_json(
        path,
        state,
        mode=0o600,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    with _STATE_LOCK:
        _STATE = state
        _STATE_SIGNATURE = _state_signature(path)


def _blank_state(base_commit: str, app_version: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "base_commit": base_commit,
        "app_version": app_version,
        "checked_commit": "",
        "files": {},
        "baseline_files": {},
        "unsafe_functions": [],
        "checked_at": 0,
    }


def _state_matches_app(state: Mapping[str, Any]) -> bool:
    return (
        state.get("base_commit") == _release_base()
        and state.get("app_version") == _app_version()
    )


def unsafe_functions() -> frozenset[str]:
    """Return functions that changed since the installed release baseline."""
    if is_dev_mode_enabled():
        return frozenset()
    base = _release_base()
    if not base:
        return frozenset()

    state = _load_state()
    if state is None or not _state_matches_app(state):
        return frozenset()
    return frozenset(state.get("unsafe_functions") or ())


def force_sync_needed() -> bool:
    """Whether an app update changed the baseline and the catalog must resync."""
    if is_dev_mode_enabled():
        return False
    base = _release_base()
    if not base:
        return False

    state = _load_state()
    if state is None:
        # No recorded baseline: a fresh install or an upgrade from a build
        # that predates this cache. Force one sync so the check runs promptly.
        return True
    return not _state_matches_app(state)


def _request_json(url: str) -> Any | None:
    request = urllib.request.Request(url)
    request.add_header("User-Agent", "LinuxToys-APIVersioning/1.0")
    request.add_header("Accept", "application/vnd.github+json")
    try:
        with urllib.request.urlopen(request, timeout=_NETWORK_TIMEOUT) as response:
            if response.status != 200:
                return None
            return json.loads(response.read().decode("utf-8"))
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        OSError,
        ValueError,
        UnicodeError,
    ):
        return None


def _request_text(url: str) -> str | None:
    request = urllib.request.Request(url)
    request.add_header("User-Agent", "LinuxToys-APIVersioning/1.0")
    try:
        with urllib.request.urlopen(request, timeout=_NETWORK_TIMEOUT) as response:
            if response.status != 200:
                return None
            return response.read().decode("utf-8")
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        OSError,
        ValueError,
        UnicodeError,
    ):
        return None


def _fetch_latest_commit() -> str | None:
    """Return the current ``master`` HEAD commit."""
    data = _request_json(f"{_GITHUB_API}/git/ref/heads/master")
    if not isinstance(data, dict):
        return None
    target = data.get("object")
    if not isinstance(target, dict):
        return None
    sha = str(target.get("sha") or "").strip()
    return sha or None


def _fetch_libs_listing(commit: str) -> dict[str, str] | None:
    """Return ``filename -> git blob sha`` for the library directory at *commit*."""
    query = urllib.parse.urlencode({"ref": commit})
    data = _request_json(f"{_GITHUB_API}/contents/{_LIBS_PATH}?{query}")
    if not isinstance(data, list):
        return None

    listing: dict[str, str] = {}
    for entry in data:
        if not isinstance(entry, dict) or entry.get("type") != "file":
            continue
        name = str(entry.get("name") or "")
        sha = str(entry.get("sha") or "")
        if name.endswith(".bash") and sha:
            listing[name] = sha
    return listing or None


def _fetch_library_text(commit: str, filename: str) -> str | None:
    quoted = urllib.parse.quote(filename)
    return _request_text(f"{_RAW_BASE}/{commit}/{_LIBS_PATH}/{quoted}")


def _fetch_scripts_tree_listing(commit: str) -> dict[str, str] | None:
    """Return ``relative p3/scripts path -> git blob sha`` at *commit*.

    One recursive tree request gives the release-baseline hashes for every
    catalog file, letting the gate distinguish scripts/listings that changed
    after the release (and may rely on newer library behaviour) from
    unchanged catalog files that were already working with the shipped
    libraries.
    """
    data = _request_json(f"{_GITHUB_API}/git/trees/{commit}?recursive=1")
    if not isinstance(data, dict) or data.get("truncated"):
        return None
    tree = data.get("tree")
    if not isinstance(tree, list):
        return None
    prefix = "p3/scripts/"
    blobs: dict[str, str] = {}
    for item in tree:
        if not isinstance(item, dict) or item.get("type") != "blob":
            continue
        path = str(item.get("path") or "")
        if not path.startswith(prefix):
            continue
        relative = path[len(prefix):]
        sha = str(item.get("sha") or "")
        if relative and sha:
            blobs[relative] = sha
    return blobs or None


def _remote_snapshots(
    commit: str,
    state: dict[str, Any],
    local_texts: Mapping[str, str],
    local_snapshots: Mapping[str, Mapping[str, str]],
) -> tuple[dict[str, dict[str, str]] | None, dict[str, Any] | None]:
    """Resolve remote function snapshots, fetching only changed library files."""
    cached_files = state.get("files") if isinstance(state.get("files"), dict) else {}
    if commit == state.get("checked_commit") and cached_files:
        snapshots: dict[str, dict[str, str]] = {}
        for filename, entry in cached_files.items():
            if isinstance(entry, dict) and isinstance(entry.get("functions"), dict):
                snapshots[str(filename)] = {
                    str(name): str(value)
                    for name, value in entry["functions"].items()
                }
        if snapshots:
            return snapshots, cached_files

    listing = _fetch_libs_listing(commit)
    if listing is None:
        return None, None

    snapshots = {}
    files: dict[str, Any] = {}
    for filename, blob_sha in listing.items():
        cached = cached_files.get(filename)
        if isinstance(cached, dict) and cached.get("sha") == blob_sha:
            functions = cached.get("functions")
            if isinstance(functions, dict):
                snapshots[filename] = {
                    str(name): str(value) for name, value in functions.items()
                }
                files[filename] = {"sha": blob_sha, "functions": snapshots[filename]}
                continue

        local_text = local_texts.get(filename)
        if local_text is not None and _git_blob_sha(local_text.encode("utf-8")) == blob_sha:
            functions = dict(local_snapshots.get(filename) or {})
        else:
            text = _fetch_library_text(commit, filename)
            if text is None:
                return None, None
            functions = parse_functions(text)

        snapshots[filename] = functions
        files[filename] = {"sha": blob_sha, "functions": functions}

    return snapshots, files


def refresh() -> dict[str, Any]:
    """Compare shipped libraries with master and update the compatibility cache.

    One GitHub API request is made when ``master`` did not move since the
    previous refresh. A changed HEAD requires the library directory listing and
    only the changed files; unchanged blobs are reused from the cache or from
    the shipped libraries.
    """
    result = {
        "success": False,
        "changed": False,
        "unsafe_functions": [],
        "checked_commit": "",
        "reason": "",
    }
    if is_dev_mode_enabled():
        result["reason"] = "developer-mode"
        return result

    base = _release_base()
    if not base:
        result["reason"] = "no-release-baseline"
        return result

    with _REFRESH_LOCK:
        app_version = _app_version()
        state = _load_state()
        reset = (
            state is None
            or not _state_matches_app(state)
            or state.get("base_commit") != base
            or state.get("app_version") != app_version
        )
        if reset:
            state = _blank_state(base, app_version)
            # Wipe the previous release's cache immediately. If the network is
            # unavailable the catalog stays visible (fail open) but must not
            # keep using the old baseline's hidden set.
            try:
                _store_state(state)
            except OSError:
                pass
        previous_unsafe = frozenset(state.get("unsafe_functions") or ())
        baseline_files = state.get("baseline_files")
        if not isinstance(baseline_files, dict):
            baseline_files = {}
        previous_baseline = dict(baseline_files)

        local_texts = _read_library_texts()
        if not local_texts:
            result["reason"] = "no-local-libraries"
            return result
        local_snapshots = _library_snapshots(local_texts)

        commit = _fetch_latest_commit()
        if not commit:
            result["reason"] = "commit-fetch-failed"
            return result

        remote_snapshots, files = _remote_snapshots(
            commit, state, local_texts, local_snapshots
        )
        if remote_snapshots is None or files is None:
            result["reason"] = "library-fetch-failed"
            return result

        unsafe = _compute_unsafe(local_snapshots, remote_snapshots)
        if unsafe and not baseline_files:
            fetched_baseline = _fetch_scripts_tree_listing(base)
            if fetched_baseline is None:
                result["reason"] = "baseline-tree-fetch-failed"
                return result
            baseline_files = fetched_baseline
        new_state = {
            "schema": SCHEMA,
            "base_commit": base,
            "app_version": app_version,
            "checked_commit": commit,
            "files": files,
            "baseline_files": baseline_files,
            "unsafe_functions": sorted(unsafe),
            "checked_at": time.time(),
        }

        try:
            _store_state(new_state)
        except OSError:
            # A read-only cache must not break catalog updates; remember it for
            # this process so the current session still hides incompatible rows.
            global _STATE, _STATE_SIGNATURE
            with _STATE_LOCK:
                _STATE = new_state
                _STATE_SIGNATURE = _state_signature(_state_path())
            result["reason"] = "state-write-failed"
        else:
            result["success"] = True

        if reset or unsafe != previous_unsafe or baseline_files != previous_baseline:
            result["changed"] = True
        result["unsafe_functions"] = sorted(unsafe)
        result["checked_commit"] = commit
        return result


def _scripts_root(value: Any) -> str:
    """Return a usable catalog root even for legacy ``None`` callers."""
    if isinstance(value, (str, os.PathLike)):
        text = os.fspath(value)
        if text:
            return text
    return os.environ.get("CACHE_DIR") or str(
        Path(__file__).resolve().parent.parent / "scripts"
    )


def _entry_source_path(entry: Mapping[str, Any]) -> str:
    source = entry.get("_list_source") or entry.get("_architecture_source")
    return source if isinstance(source, str) else ""


def _read_hook_text(
    value: Any,
    source_path: str,
    scripts_dir: str,
) -> str:
    """Read an inline hook or a hook script resolved below ``scripts/lists``."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""

    script = value.get("script")
    if not isinstance(script, str) or not script.strip() or os.path.isabs(script):
        return ""

    lists_dir = os.path.realpath(os.path.join(scripts_dir, "lists"))
    candidates: list[str] = []
    if source_path:
        candidates.append(os.path.dirname(os.path.realpath(source_path)))
    candidates.append(lists_dir)

    for base in candidates:
        path = os.path.realpath(os.path.join(base, script.strip()))
        try:
            if os.path.commonpath((lists_dir, path)) != lists_dir:
                continue
        except ValueError:
            continue
        if not os.path.isfile(path):
            continue
        try:
            return Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ""
    return ""


def _iter_hook_values(overrides: Any) -> Iterable[Any]:
    if not isinstance(overrides, dict):
        return ()
    return (overrides.get("pre"), overrides.get("post"))


def _requirements_for_install_type(
    install_type: str,
    entry: Mapping[str, Any],
    *,
    appstream_overlay: bool,
) -> set[str]:
    requirements: set[str] = set()

    nix_flake = str(entry.get("nix_flake") or "").strip()
    if nix_flake:
        requirements.add("nix_install_repo_flake")
    else:
        requirements.update(_INSTALL_TYPE_FUNCTIONS.get(install_type, ()))

    dependencies = entry.get("dependencies")
    if not nix_flake and isinstance(dependencies, list):
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                continue
            dependency_type = str(dependency.get("type") or "")
            requirements.update(_DEPENDENCY_FUNCTIONS.get(dependency_type, ()))
            if dependency_type == "flathub" and dependency.get("extension-of"):
                requirements.add("pkg_flat_extension")

    overrides = entry.get("overrides")
    if isinstance(overrides, dict):
        if isinstance(overrides.get("flatpak"), list) and overrides.get("flatpak"):
            requirements.add("flatpak_override")

    services = entry.get("services")
    if services and not nix_flake:
        requirements.update({"askpass", "_append_transmap", "sudo"})

    if not appstream_overlay:
        # compose_install_script() finishes with info "$finishmsg".
        requirements.add("info")
    return requirements


def _text_uses_functions(text: str, functions: frozenset[str]) -> bool:
    if not text or not functions:
        return False
    masked = _mask_bash(text)
    words = set(_WORD_RE.findall(masked))
    return bool(words & functions)


def _baseline_files() -> dict[str, str]:
    """Return the baseline catalog blob hashes for this release, if cached."""
    state = _load_state()
    if state is None or not _state_matches_app(state):
        return {}
    files = state.get("baseline_files")
    return files if isinstance(files, dict) else {}


def _candidate_scripts_roots() -> list[str]:
    roots: list[str] = [str(Path(__file__).resolve().parent.parent / "scripts")]
    try:
        from . import git_scripts_manager

        available = git_scripts_manager.get_available_scripts_dir()
        if available:
            roots.append(available)
        bundled = git_scripts_manager.get_bundled_scripts_dir()
        if bundled:
            roots.append(bundled)
    except Exception:
        pass
    result: list[str] = []
    seen: set[str] = set()
    for root in roots:
        resolved = os.path.realpath(root)
        if resolved and resolved not in seen:
            seen.add(resolved)
            result.append(resolved)
    return result


def _scripts_relative_path(path: str, root: str | None = None) -> str | None:
    try:
        target = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    roots = []
    if root:
        roots.append(root)
    roots.extend(_candidate_scripts_roots())
    for candidate in roots:
        try:
            base = os.path.realpath(candidate)
            relative = os.path.relpath(target, base)
        except (OSError, ValueError):
            continue
        if relative in (".", "..") or os.path.isabs(relative):
            continue
        if relative.startswith(".." + os.sep):
            continue
        return relative.replace(os.sep, "/")
    return None


def _unchanged_since_baseline(
    path: str | None,
    text: str | None = None,
    *,
    root: str | None = None,
) -> bool:
    """True when the catalog file content matches the release baseline blob."""
    if not path:
        return False
    baseline = _baseline_files()
    if not baseline:
        return False
    relative = _scripts_relative_path(path, root)
    if not relative:
        return False
    expected = baseline.get(relative)
    if not expected:
        return False
    if text is None:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False
    return _git_blob_sha(str(text).encode("utf-8")) == expected


def _script_hook_entries(
    script_text: str,
    script_dir: str,
    cache_dir: str | None = None,
) -> list[tuple[str, str]]:
    """Return ``(path, text)`` for list hooks referenced by ``run_list_hook``."""
    if "run_list_hook" not in script_text:
        return []

    try:
        from .architecture import resolve_hook_path
    except Exception:
        return []

    hook_cache_dir = (
        os.environ.get("CACHE_DIR", "") if cache_dir is None else cache_dir
    )
    hooks: list[tuple[str, str]] = []
    for line in script_text.splitlines():
        try:
            words = shlex.split(line, comments=True)
        except ValueError:
            continue
        if len(words) != 2 or words[0] != "run_list_hook":
            continue
        try:
            path = resolve_hook_path(script_dir, words[1], hook_cache_dir)
            hooks.append((str(path), Path(path).read_text(encoding="utf-8")))
        except (OSError, UnicodeError, ValueError):
            continue
    return hooks


def _script_hook_texts(
    script_text: str,
    script_dir: str,
    cache_dir: str | None = None,
) -> list[str]:
    """Return texts of list hooks referenced by ``run_list_hook``."""
    return [text for _path, text in _script_hook_entries(script_text, script_dir, cache_dir)]


def _hook_script_path(
    value: Any,
    source_path: str,
    scripts_dir: str,
) -> str | None:
    """Resolve an external hook declaration to its file path, matching _read_hook_text."""
    if not isinstance(value, dict):
        return None
    script = value.get("script")
    if not isinstance(script, str) or not script.strip() or os.path.isabs(script):
        return None
    lists_dir = os.path.realpath(os.path.join(scripts_dir, "lists"))
    candidates: list[str] = []
    if source_path:
        candidates.append(os.path.dirname(os.path.realpath(source_path)))
    candidates.append(lists_dir)
    for base in candidates:
        path = os.path.realpath(os.path.join(base, script.strip()))
        try:
            if os.path.commonpath((lists_dir, path)) != lists_dir:
                continue
        except ValueError:
            continue
        if os.path.isfile(path):
            return path
    return None


def _entry_unchanged_since_baseline(
    entry: Mapping[str, Any],
    scripts_dir: str,
) -> bool:
    """True when every catalog file backing *entry* matches the baseline."""
    source_path = _entry_source_path(entry)
    if not source_path or not os.path.isfile(source_path):
        return False
    if not _unchanged_since_baseline(source_path, root=scripts_dir):
        return False
    inputs: list[str] = []
    for value in _iter_hook_values(entry.get("overrides")):
        path = _hook_script_path(value, source_path, scripts_dir)
        if path:
            inputs.append(path)
    script = entry.get("script")
    if (
        isinstance(script, str)
        and script.strip()
        and not script.strip().startswith(("http://", "https://"))
    ):
        path = _hook_script_path({"script": script}, source_path, scripts_dir)
        if path:
            inputs.append(path)
    for path in inputs:
        if not _unchanged_since_baseline(path, root=scripts_dir):
            return False
    return True


def _text_requires_library_update(
    text: str,
    path: str | None,
    functions: frozenset[str],
    *,
    root: str | None = None,
) -> bool:
    """True when text references an unsafe helper and changed since baseline."""
    if not _text_uses_functions(text, functions):
        return False
    return not _unchanged_since_baseline(path, text=text, root=root)


def script_is_hidden(script_path: str, script_dir: str | None = None) -> bool:
    """Whether a managed script needs library functions newer than this app."""
    functions = unsafe_functions()
    if not functions:
        return False

    try:
        from .compat import get_script_file_data

        text = str(get_script_file_data(script_path).get("content") or "")
    except Exception:
        try:
            text = Path(script_path).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return False

    root = script_dir or os.environ.get("CACHE_DIR", "") or None
    if _text_requires_library_update(text, script_path, functions, root=root):
        return True

    if not root:
        return False
    return any(
        _text_requires_library_update(hook, hook_path, functions, root=root)
        for hook_path, hook in _script_hook_entries(text, root, cache_dir=root)
    )


def repo_entry_is_hidden(
    entry: Mapping[str, Any], scripts_dir: str | None
) -> bool:
    """Whether a repository listing needs library functions newer than this app."""
    functions = unsafe_functions()
    if not functions:
        return False

    scripts_dir = _scripts_root(scripts_dir)
    if _entry_unchanged_since_baseline(entry, scripts_dir):
        return False
    install_type = str(entry.get("type") or "git")
    requirements = _requirements_for_install_type(
        install_type, entry, appstream_overlay=False
    )
    if requirements & functions:
        return True

    source_path = _entry_source_path(entry)
    overrides = entry.get("overrides")
    for value in _iter_hook_values(overrides):
        hook_text = _read_hook_text(value, source_path, scripts_dir)
        if _text_uses_functions(hook_text, functions):
            return True

    script = entry.get("script")
    if isinstance(script, str) and script.strip() and not script.strip().startswith(("http://", "https://")):
        external_text = _read_hook_text(
            {"script": script}, source_path, scripts_dir
        )
        if _text_uses_functions(external_text, functions):
            return True

    return False


def appstream_overlay_is_hidden(
    entry: Mapping[str, Any], scripts_dir: str | None
) -> bool:
    """Whether an AppStream overlay needs library functions newer than this app."""
    functions = unsafe_functions()
    if not functions:
        return False

    scripts_dir = _scripts_root(scripts_dir)
    if _entry_unchanged_since_baseline(entry, scripts_dir):
        return False
    requirements = _requirements_for_install_type(
        "", entry, appstream_overlay=True
    )
    # Overlay dependencies use the same helpers as repository dependencies.
    dependencies = entry.get("dependencies")
    if isinstance(dependencies, list):
        for dependency in dependencies:
            if isinstance(dependency, dict):
                requirements.update(
                    _DEPENDENCY_FUNCTIONS.get(
                        str(dependency.get("type") or ""), ()
                    )
                )
    if requirements & functions:
        return True

    source_path = _entry_source_path(entry)
    overrides = entry.get("overrides")
    for value in _iter_hook_values(overrides):
        hook_text = _read_hook_text(value, source_path, scripts_dir)
        if _text_uses_functions(hook_text, functions):
            return True
    return False


def require_compatible_script(
    script_text: str,
    script_dir: str,
    *,
    script_path: str | None = None,
) -> None:
    """Raise before execution when a script needs newer library functions."""
    functions = unsafe_functions()
    if not functions:
        return

    incompatible = _text_requires_library_update(
        script_text, script_path, functions
    ) or any(
        _text_requires_library_update(hook, hook_path, functions)
        for hook_path, hook in _script_hook_entries(script_text, script_dir)
    )
    if not incompatible:
        return

    try:
        from .architecture import ArchitectureError

        error_type: type[Exception] = ArchitectureError
    except Exception:
        error_type = ValueError
    raise error_type(
        "This script requires a newer LinuxToys library API; update LinuxToys first."
    )
