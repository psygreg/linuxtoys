import os
import re

if __package__:
    from .compat import get_linuxtoys_cache_dir
else:
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from compat import get_linuxtoys_cache_dir


_PARSE_CACHE = {"key": None, "data": {}}
_TRANSACTIONS_CACHE = {"key": None, "entries": []}


def registry_file_signature():
    """Return a cheap identity for the registry file's current contents.

    Callers that memoize behavior derived from the registry can compare this
    signature instead of parsing or hashing the whole file.
    """
    registry_file = os.path.join(get_linuxtoys_cache_dir(), "registry")
    try:
        stat = os.stat(registry_file)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def parse_registry_file():
    """Parse the registry file, memoized by (mtime, size).

    The returned dict is shared between callers and must be treated as
    read-only. Any write to the registry file changes its key and invalidates
    the cache automatically.
    """
    global _PARSE_CACHE
    registry_file = os.path.join(get_linuxtoys_cache_dir(), "registry")

    if not os.path.exists(registry_file):
        _PARSE_CACHE = {"key": None, "data": {}}
        return {}

    try:
        stat = os.stat(registry_file)
        cache_key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}

    if _PARSE_CACHE["key"] == cache_key:
        return _PARSE_CACHE["data"]

    try:
        with open(registry_file, "r") as f:
            content = f.read()
    except Exception:
        return {}

    entry_pattern = (
        r'\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*\] '
        r'Script: ([^\n]+)'
    )

    scripts_registry = {}
    matches = list(re.finditer(entry_pattern, content))

    for i, match in enumerate(matches):
        script_name = match.group(1).strip()
        if not script_name:
            continue
        # Keep noise transactions (sysup system-update runs) out of every
        # registry view, consistent with normalize_registry_content().
        if script_name.casefold() in REGISTRY_DROPPED_NAMES:
            continue

        entry_start = match.start()
        entry_end = (
            matches[i + 1].start()
            if i + 1 < len(matches)
            else len(content)
        )
        entry_text = content[entry_start:entry_end]

        timestamp_match = re.search(r'\[([^\]]+)\]', entry_text)
        timestamp = timestamp_match.group(1) if timestamp_match else ""

        operations = []
        in_changes = False

        for line in entry_text.split("\n"):
            line_stripped = line.strip()

            if line_stripped.startswith("Changes:"):
                in_changes = True
                continue

            if in_changes and line_stripped.startswith("- "):
                op_line = line_stripped[2:].strip()

                if op_line and op_line != "(none)":
                    operations.append(op_line)

        scripts_registry.setdefault(script_name, []).append(
            (timestamp, operations)
        )

    _PARSE_CACHE = {"key": cache_key, "data": scripts_registry}
    return scripts_registry

def _is_local_package_operation(operation):
    """Whether one registry operation records an external package-file install."""
    text = str(operation).strip()
    if text.startswith("pkg file "):
        return True
    # "appimage rm" operations record removals, not installs.
    return text.startswith("appimage ") and not text.startswith("appimage rm ")


def get_local_package_entries(registry_data=None):
    """
    Return registry entries that record external package-file installs.

    Packages installed through the package view are registered like any other
    transaction, but no catalog entry backs them. Their transactions carry a
    "pkg file <path>" (deb/rpm/arch/flatpak bundle) or "appimage <name>"
    operation. Catalog scripts can record the same operations, so callers must
    exclude registry names that a catalog script already uses.

    Returns a registry-shaped dict: {script_name: [(timestamp, [operations])]}.
    """
    if registry_data is None:
        registry_data = parse_registry_file()

    local_packages = {}
    for script_name, executions in registry_data.items():
        matched = [
            (timestamp, operations)
            for timestamp, operations in executions
            if any(_is_local_package_operation(operation) for operation in operations)
        ]
        if matched:
            local_packages[script_name] = matched

    return local_packages


# Transactions that are pure maintenance noise and never denote anything the
# user could remove. sysup.sh (system update) now opts out via `# registry: no`;
# entries written before that opt-out existed are dropped by the healing step
# so existing users' registries come clean once they receive the update.
REGISTRY_DROPPED_NAMES = frozenset({"sysup"})

_ENTRY_HEADER_RE = re.compile(
    r'\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*\] Script: '
)


def normalize_registry_content(content):
    """
    Rebuild raw registry text into the canonical entry layout.

    Legacy writers appended entries without a trailing newline (or joined
    stripped entries with "---"), gluing entry headers and separators onto the
    previous entry's last operation line. Regex-based consumers still found
    those headers, but line-based consumers (revert, removability) require
    every header to start its own line. This rebuilds one entry per header
    match, drops any non-entry prefix bytes, repairs separator glue, and drops
    REGISTRY_DROPPED_NAMES transactions (sysup system-update noise written
    before the `# registry: no` opt-out existed), so it is safe to apply to
    already-canonical content as well (idempotent).

    Consumers that derive entry INDICES must skip the exact same names — the
    generated revert/cleanup blocks in revert_helper embed this rule.
    """
    matches = list(_ENTRY_HEADER_RE.finditer(content))
    if not matches:
        return content

    entries = []
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        entry_text = content[start:end].strip()
        # Repair the separator glued to the entry's last operation line.
        if entry_text.endswith("---"):
            entry_text = entry_text[:-3].rstrip()
        if not entry_text:
            continue
        # Drop noise transactions (kept in sync with the generated cleanup
        # blocks so entry indices stay aligned everywhere).
        entry_name = entry_text[len(match.group(0)):].split("\n", 1)[0].strip()
        if entry_name.casefold() in REGISTRY_DROPPED_NAMES:
            continue
        entries.append(entry_text)

    if not entries:
        return content

    return "\n---\n\n".join(entries) + "\n---\n\n"


def load_registry_transactions():
    """Load registry transactions in chronological order (mtime-memoized).

    Returns entries as ``[{"name": <script>, "operations": [op, ...]}, ...]``
    in stored order — callers that derive entry INDICES depend on this view,
    unlike the grouped dict from :func:`parse_registry_file`. Noise
    transactions (sysup) are excluded via ``normalize_registry_content``.
    """
    global _TRANSACTIONS_CACHE
    registry_file = os.path.join(get_linuxtoys_cache_dir(), "registry")

    if not os.path.exists(registry_file):
        _TRANSACTIONS_CACHE = {"key": None, "entries": []}
        return []

    try:
        stat = os.stat(registry_file)
        cache_key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []

    if _TRANSACTIONS_CACHE["key"] == cache_key:
        return _TRANSACTIONS_CACHE["entries"]

    try:
        with open(registry_file, "r") as f:
            content = f.read()
    except Exception:
        return []

    entries = []

    for raw_entry in normalize_registry_content(content).split("---\n"):
        raw_entry = raw_entry.strip()
        if not raw_entry:
            continue

        lines = raw_entry.splitlines()
        if not lines or "Script: " not in lines[0]:
            continue

        script_name = lines[0].split("Script: ", 1)[1].strip()
        operations = []

        for line in lines[1:]:
            line = line.strip()
            if line.startswith("- "):
                op_line = line[2:].strip()
                if op_line and op_line not in (
                    "Changes:",
                    "Changes: (none)",
                ):
                    operations.append(op_line)

        entries.append({
            "name": script_name,
            "operations": operations,
        })

    _TRANSACTIONS_CACHE = {"key": cache_key, "entries": entries}
    return entries


def remove_script_entries(script_name):
    """Remove every registry entry stored under *script_name* (exact match).

    Returns ``(removed, ok)``: ``removed`` is True when at least one entry
    was deleted from the registry file; ``ok`` is False only on read/write
    errors — a missing registry file or a script without entries simply
    leaves the file untouched and reports ``removed=False, ok=True``.
    """
    registry_file = os.path.join(get_linuxtoys_cache_dir(), "registry")

    if not os.path.exists(registry_file):
        return False, True

    try:
        with open(registry_file, "r") as f:
            content = f.read()
    except Exception:
        return False, False

    # Use regex to find all entries and filter by script name
    entry_pattern = r'\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\]]*\] Script: ([^\n]+)'
    matches = list(re.finditer(entry_pattern, content))

    if not matches:
        return False, True  # No entries found, nothing to filter

    # Build list of ranges to keep (entries NOT matching this script)
    ranges_to_keep = []
    removed_any = False
    for i, match in enumerate(matches):
        script_name_in_entry = match.group(1).strip()
        if script_name_in_entry == script_name:
            # Skip this entry
            removed_any = True
            continue

        entry_start = match.start()
        entry_end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        ranges_to_keep.append((entry_start, entry_end))

    # Reconstruct file from kept ranges
    try:
        if not ranges_to_keep:
            # All entries were for this script, clear the file
            new_content = ""
        else:
            # Normalizing here also heals legacy glued (missing-newline)
            # entries on the next registry write.
            new_content = normalize_registry_content(
                "".join(content[start:end] for start, end in ranges_to_keep)
            )

        with open(registry_file, "w") as f:
            f.write(new_content)
        return removed_any, True
    except Exception:
        return False, False


def search_registry_entries(registry_data, query):
    """
    Search registry entries by script name, timestamp, or operation text.

    Args:
        registry_data:
            Dict in the form:
            {
                script_name: [
                    (timestamp, [operations]),
                    ...
                ]
            }

        query:
            Search string.

    Returns:
        A filtered registry dict using the same structure as registry_data.

        If the script name matches, all executions for that script are
        returned. Otherwise, only executions containing a matching timestamp
        or operation are returned.
    """
    query = query.strip().casefold()

    if not query:
        return dict(registry_data)

    results = {}

    for script_name, executions in registry_data.items():
        # A script-name match includes all executions.
        if query in script_name.casefold():
            results[script_name] = executions
            continue

        matching_executions = []

        for timestamp, operations in executions:
            timestamp_text = str(timestamp or "")

            timestamp_matches = query in timestamp_text.casefold()
            operation_matches = any(
                query in str(operation).casefold()
                for operation in operations
            )

            if timestamp_matches or operation_matches:
                matching_executions.append((timestamp, operations))

        if matching_executions:
            results[script_name] = matching_executions

    return results


_GIT_RELEASE_APP_ID_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_GIT_RELEASE_REPO_RE = re.compile(r"^https://(?:github\.com|codeberg\.org)/[^/]+/[^/]+/?$")


def _parse_git_release_operation(operation):
    """Return (app_id, version, repo) for a well-formed git-release operation, else None."""
    if not operation.startswith("git-release "):
        return None
    parts = operation.split(None, 3)
    if len(parts) != 4:
        return None
    _kind, app_id, version, repo = parts
    if not _GIT_RELEASE_APP_ID_RE.fullmatch(app_id) or not version or not _GIT_RELEASE_REPO_RE.fullmatch(repo):
        return None
    return app_id, version, repo


def get_repo_release_transactions(registry_data=None):
    """Return {script_name: repo_app_id} for transactions that installed a repository release.

    A name recording more than one repository app is ambiguous and is left out.
    """
    if registry_data is None:
        registry_data = parse_registry_file()

    transactions = {}
    for script_name, executions in registry_data.items():
        app_ids = set()
        for _timestamp, operations in executions:
            for operation in operations:
                parsed = _parse_git_release_operation(operation)
                if parsed is not None:
                    app_ids.add(parsed[0])
        if len(app_ids) == 1:
            transactions[script_name] = app_ids.pop()
    return transactions


def get_git_release_apps(registry_data=None):
    """Return latest registered pkg_fromrelease metadata keyed by repo_app_id."""
    if registry_data is None:
        registry_data = parse_registry_file()

    apps = {}

    for _script_name, executions in registry_data.items():
        for timestamp, operations in executions:
            for operation in operations:
                parsed = _parse_git_release_operation(operation)
                if parsed is None:
                    continue
                app_id, version, repo = parsed
                previous = apps.get(app_id)
                if previous is None or str(timestamp or "") >= previous["timestamp"]:
                    apps[app_id] = {
                        "version": version,
                        "repo": repo,
                        "timestamp": str(timestamp or ""),
                    }

    return apps


def shell_git_release_exports(registry_data=None):
    """Render safe Bash assignments for registered release applications."""
    import shlex

    apps = get_git_release_apps(registry_data)
    app_ids = sorted(apps)
    lines = ["GIT_APPS=(" + " ".join(shlex.quote(app_id) for app_id in app_ids) + ")"]
    for app_id in app_ids:
        data = apps[app_id]
        lines.append(f"export GIT_{app_id}_VERSION={shlex.quote(data['version'])}")
        lines.append(f"export GIT_{app_id}_REPO={shlex.quote(data['repo'])}")
    return "\n".join(lines)


def get_appimage_release_apps(registry_data=None):
    """Return latest registered AppImage release metadata keyed by tracked app id.

    Mirrors get_git_release_apps so the system updater can track AppImage
    versions the same way it tracks git-release apps. Operations are written by
    pkg_appimage as ``appimage-release <APP_ID> <VERSION> <REPO>``.
    """
    if registry_data is None:
        registry_data = parse_registry_file()

    apps = {}
    # Tracked app ids are catalog ids ('appimage.community.*') or a slug of the
    # display name; both are safe path-ish tokens without whitespace.
    app_id_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    repo_re = re.compile(r"^https://(?:github\.com|codeberg\.org|gitlab\.com)/[^/]+/[^/]+/?$")

    for _script_name, executions in registry_data.items():
        for timestamp, operations in executions:
            for operation in operations:
                if not operation.startswith("appimage-release "):
                    continue
                parts = operation.split(None, 3)
                if len(parts) != 4:
                    continue
                _kind, app_id, version, repo = parts
                if not app_id_re.fullmatch(app_id) or not version or not repo_re.fullmatch(repo):
                    continue
                previous = apps.get(app_id)
                if previous is None or str(timestamp or "") >= previous["timestamp"]:
                    apps[app_id] = {
                        "version": version,
                        "repo": repo,
                        "timestamp": str(timestamp or ""),
                    }

    return apps


def get_appimage_install_record(app_id, registry_data=None):
    """Return the owning script and installed filename for an AppImage app id.

    AppImage updates run from ``sysup`` (which opts out of the Action Registry),
    so the updater needs to recover the original script entry to replace its
    AppImage and keep the registry transaction under the app's own identity.
    """
    if registry_data is None:
        registry_data = parse_registry_file()
    app_id = str(app_id or "").strip()
    if not app_id:
        return {}
    best = None
    for script_name, executions in registry_data.items():
        for timestamp, operations in executions:
            has_release = any(
                operation.startswith("appimage-release ")
                and operation.split(None, 3)[1:2] == [app_id]
                for operation in operations
            )
            if not has_release:
                continue
            filename = ""
            for operation in reversed(operations):
                if operation.startswith("appimage ") and not operation.startswith("appimage rm "):
                    parts = operation.split()
                    if len(parts) >= 2:
                        filename = parts[1]
                        break
            candidate = {
                "script": script_name,
                "filename": filename,
                "timestamp": str(timestamp or ""),
            }
            if best is None or candidate["timestamp"] >= best["timestamp"]:
                best = candidate
    return best or {}


def shell_appimage_install_exports(app_id, registry_data=None):
    """Render safe Bash assignments for one installed AppImage app record."""
    import shlex

    record = get_appimage_install_record(app_id, registry_data)
    if not record:
        return ""
    lines = []
    if record.get("script"):
        lines.append(f"export LINUXTOYS_APPIMAGE_SCRIPT={shlex.quote(record['script'])}")
    if record.get("filename"):
        lines.append(f"export LINUXTOYS_APPIMAGE_INSTALLED={shlex.quote(record['filename'])}")
    return "\n".join(lines)


def shell_appimage_release_exports(registry_data=None):
    """Render safe Bash assignments for registered AppImage release apps."""
    import shlex

    apps = get_appimage_release_apps(registry_data)
    app_ids = sorted(apps)
    lines = ["APPIMAGE_APPS=(" + " ".join(shlex.quote(app_id) for app_id in app_ids) + ")"]
    for app_id in app_ids:
        data = apps[app_id]
        # Bash variable-safe form of the app id (dots/dashes are not valid in
        # identifiers), so the caller can read APPIMAGE_<SAFE>_VERSION.
        safe = re.sub(r"[^A-Za-z0-9_]", "_", app_id)
        lines.append(f"export APPIMAGE_{safe}_VERSION={shlex.quote(data['version'])}")
        lines.append(f"export APPIMAGE_{safe}_REPO={shlex.quote(data['repo'])}")
    return "\n".join(lines)


# The Debian-stable FUSE 2 package-file install is tracked the same way:
# _pkg_debian_stable_fuse2 writes ``fuse2-deb <VERSION> <ARCH>`` after a
# successful install, so the system updater can recognize and refresh it on
# hosts whose own repositories no longer publish FUSE 2. At most one record
# exists per host; the record is a provenance marker — the update decision
# reads the installed version from dpkg, so a stale record is harmless.
_FUSE2_DEB_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+~:-]*$")
_FUSE2_DEB_ARCH_RE = re.compile(r"^[a-z][a-z0-9]*$")


def get_fuse2_deb_record(registry_data=None):
    """Return the latest registered Debian-stable FUSE 2 record, or None."""
    if registry_data is None:
        registry_data = parse_registry_file()

    record = None
    for _script_name, executions in registry_data.items():
        for timestamp, operations in executions:
            for operation in operations:
                if not operation.startswith("fuse2-deb "):
                    continue
                parts = operation.split(None, 2)
                if len(parts) != 3:
                    continue
                _kind, version, arch = parts
                if not _FUSE2_DEB_VERSION_RE.fullmatch(version) or not _FUSE2_DEB_ARCH_RE.fullmatch(arch):
                    continue
                if record is None or str(timestamp or "") >= record["timestamp"]:
                    record = {
                        "version": version,
                        "arch": arch,
                        "timestamp": str(timestamp or ""),
                    }

    return record


def shell_fuse2_deb_exports(registry_data=None):
    """Render the safe Bash assignment for the registered FUSE 2 record."""
    import shlex

    record = get_fuse2_deb_record(registry_data)
    if record is None:
        return ""
    return f"export FUSE2_DEB_VERSION={shlex.quote(record['version'])}"


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 2 and sys.argv[1] == "--export-git-releases":
        print(shell_git_release_exports())
        sys.exit(0)
    if len(sys.argv) == 2 and sys.argv[1] == "--export-appimage-releases":
        print(shell_appimage_release_exports())
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == "--appimage-install":
        exports = shell_appimage_install_exports(sys.argv[2])
        if not exports:
            sys.exit(1)
        print(exports)
        sys.exit(0)
    if len(sys.argv) == 2 and sys.argv[1] == "--export-fuse2-deb":
        print(shell_fuse2_deb_exports())
        sys.exit(0)
    sys.exit(2)
