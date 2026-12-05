#!/usr/bin/env python3
"""
LinuxToys Manifest Helper Module

This module provides manifest file functionality for LinuxToys, allowing IT staff 
and technicians to automate installations using manifest files.
"""

import os
import sys
import subprocess
import shutil
import asyncio
import argparse
import re
from .parser import get_categories, get_all_scripts_recursive, get_repo_entries, get_appstream_entries
from .atomic_io import atomic_write_text
from . import appstream_cache, appstream_parser
from .compat import get_system_compat_keys, script_is_compatible, is_containerized, script_is_container_compatible
from .reboot_helper import check_ostree_pending_deployments
from .repo_parser import materialize_repo_script
from .library_loader import script_command, script_environment
from . import package_guard
from .updater.update_helper import UpdateHelper, recheck_update_available
from .updater import version_gate
from .registry_utils import parse_registry_file
from . import nix_catalog, nix_registry


PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+_.:@-]*$")
MANIFEST_ITEM_MAX_LENGTH = 256
CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f]")
ALLOWED_LIBRARY_FUNCTIONS = frozenset({'pkg_install', 'pkg_flat', 'pkg_snap'})
FLATPAK_ID_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*){2,}(?:/[A-Za-z0-9_.-]+){0,2}$"
)


def _print_busy_package_manager(timeout=False):
    """Print the translated package-manager wait/timeout message for CLI contexts."""
    if timeout:
        _title, message = package_guard.timeout_texts()
    else:
        _title, message = package_guard.busy_texts()
    print(f"✗ {message}")


def _wait_for_package_manager():
    """Wait (bounded) for a running native package manager to go idle.

    Returns True once idle, False if the wait timed out (the caller should
    report the timeout and abort).
    """
    idle, _name = package_guard.wait_for_idle(
        timeout=package_guard.BUSY_WAIT_TIMEOUT_SECONDS
    )
    return idle


def _validate_script_dir():
    """Validate the SCRIPT_DIR inherited from the LinuxToys entry point."""
    script_dir = os.environ.get("SCRIPT_DIR")
    if not script_dir:
        raise RuntimeError(
            "SCRIPT_DIR is not set. Run the manifest helper through linuxtoys.py."
        )

    lib_path = os.path.join(script_dir, "libs", "linuxtoys.bash")
    if not os.path.isfile(lib_path):
        raise RuntimeError(f"LinuxToys library not found at: {lib_path}")

    return script_dir


def _run_library_function(function_name, arguments):
    """Invoke an approved linuxtoys.lib function without shell-parsing manifest data."""
    if function_name not in ALLOWED_LIBRARY_FUNCTIONS:
        raise ValueError(f"disallowed library function: {function_name}")

    _validate_script_dir()

    # The function name comes only from the internal allowlist. Manifest values
    # are positional parameters and are never inserted into shell code.
    script_content = f'''set -e
set -o pipefail
: "${{SCRIPT_DIR:?SCRIPT_DIR is not set}}"
source "$SCRIPT_DIR/libs/linuxtoys.bash"
{function_name} "$@"
'''
    interactive = os.environ.get("EASY_CLI") == "1"
    return subprocess.run(
        ['bash', '-c', script_content, 'manifest-helper', *arguments],
        stdin=sys.stdin if interactive else None,
        stdout=sys.stdout if interactive else subprocess.PIPE,
        stderr=sys.stderr if interactive else subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )



def valid_manifest_value(value):
    """Reject values that should never be interpreted as manifest identifiers."""
    return (
        bool(value)
        and len(value) <= MANIFEST_ITEM_MAX_LENGTH
        and value == value.strip()
        and not value.startswith('-')
        and not CONTROL_CHARACTER_RE.search(value)
    )


def valid_package_name(package_name):
    """Reject malformed package names before querying a package manager."""
    return valid_manifest_value(package_name) and bool(PACKAGE_NAME_RE.fullmatch(package_name))


def valid_flatpak_id(flatpak_name):
    """Validate a Flatpak application ID, optionally including branch/architecture."""
    return valid_manifest_value(flatpak_name) and bool(FLATPAK_ID_RE.fullmatch(flatpak_name))


def check_package_exists(package_name):
    """Use LinuxToys distro detection to validate repository availability."""
    if "steamos" in get_system_compat_keys():
        return False

    if not valid_package_name(package_name):
        return False

    _validate_script_dir()

    checks = r''': "${SCRIPT_DIR:?SCRIPT_DIR is not set}"
source "$SCRIPT_DIR/libs/linuxtoys.bash"
sysdetect
package="$1"
if is_debian || is_ubuntu; then
    apt-cache show -- "$package" >/dev/null 2>&1
elif is_arch || is_cachy; then
    pacman -Si -- "$package" >/dev/null 2>&1 || { command -v paru >/dev/null && paru -Si -- "$package" >/dev/null 2>&1; }
elif is_ostree || is_fedora || is_rhel; then
    dnf -q repoquery --available --qf '%{name}\n' -- "$package" 2>/dev/null | grep -Fxq -- "$package" || dnf -q list --available "$package" >/dev/null 2>&1
elif is_suse; then
    zypper --non-interactive search --match-exact --type package -- "$package" 2>/dev/null | grep -Eq "^i? \\|[[:space:]]*$package[[:space:]]*\\|"
elif is_solus; then
    eopkg list-available 2>/dev/null | awk '{print $1}' | grep -Fxq -- "$package"
else
    exit 2
fi
'''
    try:
        result = subprocess.run(
            ['bash', '-c', checks, 'manifest-helper', package_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
            env=os.environ.copy(),
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


async def check_flatpak_exists_async(flatpak_name):
    """Check for an exact Flatpak application ID in configured remotes."""
    if not valid_flatpak_id(flatpak_name) or not shutil.which('flatpak'):
        return False

    base_id = flatpak_name.split('/', 1)[0]
    try:
        process = await asyncio.create_subprocess_exec(
            'flatpak', 'remote-info', 'flathub', base_id,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.communicate(), timeout=30)
        if process.returncode == 0:
            return True

        process = await asyncio.create_subprocess_exec(
            'flatpak', 'search', '--columns=application', base_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        return process.returncode == 0 and base_id in stdout.decode().splitlines()
    except (asyncio.TimeoutError, OSError):
        return False


async def check_flatpaks_async(flatpak_names):
    return await asyncio.gather(*(check_flatpak_exists_async(name) for name in flatpak_names))


def install_packages(package_names):
    """Install packages in one pkg_install call through linuxtoys.lib."""
    if "steamos" in get_system_compat_keys():
        return False

    # pkg_install reaches the native manager directly; wait for any running
    # package operation to finish before colliding with it.
    if package_guard.busy_native_manager_process() is not None:
        if not _wait_for_package_manager():
            _print_busy_package_manager(timeout=True)
            return False

    result = _run_library_function('pkg_install', package_names)
    if result.returncode != 0 and result.stderr:
        print(result.stderr.strip())
    return result.returncode == 0


def install_flatpaks(flatpak_names):
    """Install Flatpaks in one pkg_flat call through linuxtoys.lib."""
    result = _run_library_function('pkg_flat', flatpak_names)
    if result.returncode != 0 and result.stderr:
        print(result.stderr.strip())
    return result.returncode == 0



def check_snaps(snap_names):
    """Return installed/not-installed Snap names."""
    found, missing = [], []
    if not shutil.which("snap"):
        return found, list(snap_names)
    for name in snap_names:
        result = subprocess.run(
            ["snap", "list", name], stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=False,
        )
        (found if result.returncode == 0 else missing).append(name)
    return found, missing


def install_snaps(snap_names):
    """Install Snaps in one pkg_snap call through the core library."""
    if not snap_names:
        return True
    return _run_library_function("pkg_snap", list(snap_names)).returncode == 0

def _bootstrap_flatpak_for_manifest():
    """Ensure Flatpak/Flathub exists, then synchronously rebuild AppStream if needed."""
    if shutil.which("flatpak"):
        try:
            remote = subprocess.run(
                ["flatpak", "remote-list", "--columns=name"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=30,
                env=os.environ.copy(),
            )
            if remote.returncode == 0 and "flathub" in {
                line.strip() for line in remote.stdout.splitlines()
            }:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass

    print("Flatpak/Flathub is required by this manifest. Setting it up...")
    result = _run_library_function("pkg_flat", [])
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.strip())
        return False

    # pkg_flat invalidates AppStream state when it bootstraps Flathub. Rebuild
    # synchronously here because this same manifest may need Flathub AppStream
    # entries during its validation pass.
    try:
        appstream_cache.refresh_cache(force=True)
        appstream_parser.clear_runtime_cache()
    except Exception as exc:
        print(f"Error: Could not refresh AppStream after enabling Flathub: {exc}")
        return False

    return True


def _entry_stable_id(entry):
    """Return the stable LinuxToys/AppStream identifier for an entry."""
    explicit_id = str(entry.get("id") or entry.get("script") or "").strip()
    if explicit_id:
        return explicit_id

    path = str(entry.get("virtual_path") or entry.get("path") or "").strip()
    if path.startswith("repo://"):
        return path[len("repo://"):].strip()
    if path:
        return os.path.splitext(os.path.basename(path))[0]
    return ""


def _appstream_entries(translations=None):
    """Return compatibility-filtered AppStream entries using current curated overrides."""
    return get_appstream_entries(translations)




def _entry_identity_names(entry, stable_name):
    """Return every casefolded name a manifest lookup may match an entry by."""
    return frozenset(
        str(candidate or "").strip().casefold()
        for candidate in (
            entry.get("name"),
            entry.get("canonical_name"),
            entry.get("appstream_canonical_name"),
            entry.get("registry_name"),
            stable_name,
        )
    )


def _entry_matches_name(entry, requested_name, stable_id=""):
    """Match a manifest name without tying it to the active UI language."""
    target = str(requested_name or "").strip().casefold()
    if not target:
        return False
    return target in _entry_identity_names(entry, stable_id)


def _registry_name_stream(translations=None):
    """Yield ``(script_info, stable_name)`` pairs in find_script_by_name() order.

    The sequence is: root scripts, then every category's scripts, then
    repository entries, then AppStream entries. Consumers must keep this
    order intact so batched lookups resolve exactly like the single-name
    helper.
    """
    categories = get_categories(translations)
    for category in categories:
        if category.get("is_script"):
            stable_name = os.path.splitext(os.path.basename(category["path"]))[0]
            yield category, stable_name
    for category in categories:
        if not category.get("is_script"):
            for script in get_all_scripts_recursive(category["path"], translations):
                stable_name = os.path.splitext(os.path.basename(script["path"]))[0]
                yield script, stable_name
    for script in get_repo_entries(translations):
        yield script, _entry_stable_id(script)
    for script in _appstream_entries(translations):
        yield script, _entry_stable_id(script)


def _resolve_script_infos(names, translations=None):
    """Resolve several registry identities in a single catalog traversal.

    find_script_by_name() materializes the whole AppStream catalog on
    every call (a quarter of a second or more), so resolving registry
    exports in a loop freezes manifest export for tens of seconds. This
    helper walks _registry_name_stream() exactly once and matches every
    pending name against each entry by set membership. Because the
    stream order is identical to find_script_by_name(), the first
    matching entry per name is also identical.

    Returns a dict keyed by the original name spelling; names that do
    not resolve anywhere map to None.
    """
    targets = {}
    for raw_name in names or ():
        name = str(raw_name or "").strip()
        key = name.casefold()
        if key and key not in targets:
            targets[key] = name

    resolved = {name: None for name in targets.values()}
    pending = set(targets)
    if not pending:
        return resolved
    for entry, stable_name in _registry_name_stream(translations):
        if not pending:
            break
        identities = _entry_identity_names(entry, stable_name)
        for key in pending & identities:
            resolved[targets[key]] = entry
            pending.discard(key)
    return resolved

def find_script_by_name(script_name, translations=None):
    """
    Find a script by its name across all categories and root scripts, including nested subcategories.
    Returns the script info dict if found, None otherwise.
    """
    # Check root scripts (those shown as categories)
    categories = get_categories(translations)
    for category in categories:
        if category.get('is_script'):
            # For root scripts, check both the filename and the parsed name
            filename_without_ext = os.path.splitext(os.path.basename(category['path']))[0]
            if _entry_matches_name(category, script_name, filename_without_ext):
                return category

    # Check scripts within categories (including nested subcategories)
    for category in categories:
        if not category.get('is_script'):
            # Use recursive search to find scripts in all subdirectories
            all_scripts = get_all_scripts_recursive(category['path'], translations)
            for script in all_scripts:
                filename_without_ext = os.path.splitext(os.path.basename(script['path']))[0]
                if _entry_matches_name(script, script_name, filename_without_ext):
                    return script

    # Dynamic repos.json entries behave as scripts too. Keep their repo://
    # path here and materialize only when execution begins.
    for script in get_repo_entries(translations):
        stable_id = _entry_stable_id(script)
        if _entry_matches_name(script, script_name, stable_id):
            return script

    # AppStream entries are repository-style virtual scripts too. Accept both
    # their localized display name and stable component ID.
    for script in _appstream_entries(translations):
        stable_id = _entry_stable_id(script)
        if _entry_matches_name(script, script_name, stable_id):
            return script

    return None


async def find_script_by_name_async(script_name, translations=None):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, find_script_by_name, script_name, translations)


def find_script_by_id(script_id, translations=None):
    """
    Resolve only stable internal LinuxToys identifiers.

    Unlike find_script_by_name(), this deliberately does not accept translated
    or display names, making it suitable for external/browser-facing requests.
    Only entries exposed by the normal compatibility-filtered parser are returned.
    """
    if not isinstance(script_id, str):
        return None

    target = script_id.strip().casefold()
    if not target:
        return None

    categories = get_categories(translations)

    for category in categories:
        if category.get('is_script'):
            filename_without_ext = os.path.splitext(os.path.basename(category['path']))[0]
            if filename_without_ext.casefold() == target:
                return category

    for category in categories:
        if category.get('is_script'):
            continue
        for script in get_all_scripts_recursive(category['path'], translations):
            filename_without_ext = os.path.splitext(os.path.basename(script['path']))[0]
            if filename_without_ext.casefold() == target:
                return script

    for script in get_repo_entries(translations):
        if _entry_stable_id(script).casefold() == target:
            return script

    for script in _appstream_entries(translations):
        if _entry_stable_id(script).casefold() == target:
            return script

    return None



_SYSTEM_UPDATE_NAMES = frozenset({"sysup", "system update", "system updates"})


def _registry_script_ids(script_info):
    """Return the casefolded identity candidates of one resolved script."""
    if not script_info:
        return set()

    candidate_ids = {
        str(script_info.get("id") or "").strip().casefold(),
        str(script_info.get("script") or "").strip().casefold(),
    }
    for path_key in ("virtual_path", "path"):
        path = str(script_info.get(path_key) or "")
        if path and not path.startswith("repo://"):
            candidate_ids.add(os.path.splitext(os.path.basename(path))[0].casefold())
    return candidate_ids


def _is_system_update_registry_entry(script_name, translations=None):
    """Return True when a registry identity resolves to the system updater."""
    if str(script_name or "").strip().casefold() in _SYSTEM_UPDATE_NAMES:
        return True

    script_info = find_script_by_name(str(script_name or ""), translations)
    return "sysup" in _registry_script_ids(script_info)


def _is_removal_registry_entry(script_name, translations=None):
    """Return True for temporary registry-driven removal transactions."""
    name = str(script_name or "").strip()
    if not name:
        return False

    templates = {"Remove {name}", "Remover {name}"}
    if translations:
        template = str(translations.get("remove_action_name", "") or "").strip()
        if template:
            templates.add(template)

    folded_name = name.casefold()
    for template in templates:
        if "{name}" not in template:
            continue
        prefix, suffix = template.split("{name}", 1)
        prefix = prefix.strip().casefold()
        suffix = suffix.strip().casefold()

        if prefix and not folded_name.startswith(prefix):
            continue
        if suffix and not folded_name.endswith(suffix):
            continue

        start = len(prefix)
        end = len(folded_name) - len(suffix) if suffix else len(folded_name)
        if folded_name[start:end].strip():
            return True

    return False


def _registry_entry_install_source(registry_data, registry_name):
    """Infer the application source actually used by a registry transaction."""
    saw_native_package = False
    for _timestamp, operations in (registry_data or {}).get(registry_name, []):
        for operation in operations:
            operation = str(operation or "").strip().casefold()
            if operation.startswith("flatpak ") and not operation.startswith("flatpak rm "):
                return "flatpak"
            if str(registry_name).startswith("homebrew:") and operation.startswith("homebrew "):
                return "homebrew"
            if operation.startswith("snap ") and not operation.startswith("snap rm "):
                return "snap"
            if operation.startswith("pkg ") and not operation.startswith("pkg rm "):
                saw_native_package = True
    return "native" if saw_native_package else ""


def _appstream_source_override(script_info, registry_data, registry_name):
    """Return a non-default AppStream source choice that must be preserved."""
    if not script_info or not script_info.get("is_appstream_entry"):
        return ""

    default_source = str(script_info.get("appstream_source", "") or "").strip().casefold()
    if default_source not in {"native", "flatpak", "snap", "homebrew"}:
        return ""

    available_sources = {
        str(option.get("appstream_source", "") or "").strip().casefold()
        for option in script_info.get("source_options") or ()
        if isinstance(option, dict)
    }
    available_sources.add(default_source)

    actual_source = _registry_entry_install_source(registry_data, registry_name)
    if (
        actual_source in {"native", "flatpak", "snap", "homebrew"}
        and actual_source in available_sources
        and actual_source != default_source
    ):
        return actual_source
    return ""


def _select_manifest_source(script_info, source):
    """Select an explicitly requested AppStream source from a portable entry."""
    source = str(source or "").strip().casefold()
    if source not in {"native", "flatpak", "snap", "homebrew"}:
        return None

    candidates = [script_info]
    candidates.extend(
        option for option in script_info.get("source_options") or ()
        if isinstance(option, dict)
    )
    for candidate in candidates:
        if str(candidate.get("appstream_source", "") or "").strip().casefold() == source:
            return candidate
    return None


def _registry_export_requires_flathub(registry_data, exported_names):
    """Return whether any exported registry transaction actually installed a Flatpak."""
    exported = {str(name).casefold() for name in exported_names}
    for registry_name, executions in (registry_data or {}).items():
        if str(registry_name).casefold() not in exported:
            continue
        for _timestamp, operations in executions:
            for operation in operations:
                operation = str(operation or "").strip().casefold()
                # pkg_flat records successful installs as "flatpak <ref...>".
                # Ignore removal records if they ever appear in an exported history.
                if operation.startswith("flatpak ") and not operation.startswith("flatpak rm "):
                    return True
    return False


def _registry_entry_blocks_manifest_export(executions):
    """Return True when a registry transaction is explicitly non-portable."""
    for _timestamp, operations in executions or ():
        for operation in operations:
            if str(operation or "").strip().casefold() == "manifest-export skip":
                return True
    return False


def registered_nix_state(registry_data=None):
    """Return the applied Nix package state to export alongside a manifest."""
    if registry_data is None:
        registry_data = parse_registry_file()

    home = set()
    system = set()
    names = {}
    try:
        from . import nix_extensions

        extension_names = {
            scope: nix_extensions.installed_hosts(scope)
            for scope in ("home-manager", "system")
        }
    except Exception:
        extension_names = {"home-manager": set(), "system": set()}
    try:
        from . import nix_services

        service_names = {
            scope: nix_services.installed_services(scope)
            for scope in ("home-manager", "system")
        }
    except Exception:
        service_names = {"home-manager": set(), "system": set()}
    try:
        from . import nix_hardware

        hardware_names = {"system": nix_hardware.installed_hardware()}
    except Exception:
        hardware_names = {"system": set()}
    try:
        from . import nix_flakes

        flake_records = {
            scope: nix_flakes.imports(scope)
            for scope in ("home-manager", "system")
        }
    except Exception:
        flake_records = {"home-manager": [], "system": []}

    for item in nix_registry.installed_packages(registry_data):
        attr = str(item.get("nix_name") or "").strip()
        if not attr:
            continue
        scopes = item.get("nix_scopes") or [item.get("nix_scope") or "home-manager"]
        for scope in scopes:
            # Nix services are configuration modules; extension hosts are
            # represented by the generated extension module. Neither is a
            # plain package attribute in the exported package list.
            if attr in service_names.get(scope, set()):
                continue
            if attr in hardware_names.get(scope, set()):
                continue
            if attr in extension_names.get(scope, set()):
                continue
            (system if scope == "system" else home).add(attr)
        names[attr] = str(item.get("name") or attr)

    try:
        modules = nix_catalog.installed_packages()
    except Exception:
        modules = {}
    module_home = set(modules.get("home-manager") or ())
    module_system = set(modules.get("system") or ())
    # The modules are authoritative when they exist: a stale registry entry
    # must not reinstall a package the user removed from their configuration.
    if module_home or module_system:
        home = (
            module_home
            - extension_names.get("home-manager", set())
            - service_names.get("home-manager", set())
        )
        system = (
            module_system
            - extension_names.get("system", set())
            - service_names.get("system", set())
            - hardware_names.get("system", set())
        )

    for attr in sorted(home | system):
        names.setdefault(attr, attr)
    count = len(home | system)
    count += sum(len(items) for items in extension_names.values())
    count += sum(len(items) for items in service_names.values())
    count += sum(len(items) for items in hardware_names.values())
    count += sum(len(items) for items in flake_records.values())
    return {
        "home": sorted(home),
        "system": sorted(system),
        "names": names,
        "required": bool(count),
        "count": count,
        "extension_hosts": {
            scope: sorted(items)
            for scope, items in extension_names.items()
        },
        "services": {
            scope: sorted(items)
            for scope, items in service_names.items()
        },
        "hardware": {
            scope: sorted(items)
            for scope, items in hardware_names.items()
        },
        "flakes": {
            scope: len(items)
            for scope, items in flake_records.items()
        },
    }


def build_registered_manifest_entries(registry_data=None, translations=None, include_requirements=False):
    """Build explicit script entries from the current Action Registry.

    System-update and registry-generated removal records are excluded. Scripts
    that appear as successful ``call_script`` children of another registered script are also excluded,
    because replaying the parent will invoke them again.

    With ``include_requirements=True`` the returned dict additionally
    reports which prerequisites the entries need on the replaying
    system: ``flathub`` for any recorded Flatpak install, and
    ``homebrew`` for every ``homebrew:<formula>`` registry identity, any
    ``script:`` entry pinned to the Homebrew source, and any script
    whose default source is Homebrew.
    """
    if registry_data is None:
        registry_data = parse_registry_file()

    candidates = []
    seen = set()
    has_nix_packages = False
    for raw_name in registry_data.keys():
        name = str(raw_name or "").strip()
        key = name.casefold()
        if not name or key in seen or not valid_manifest_value(name):
            continue
        if nix_registry.is_nix_registry_entry(name, registry_data.get(raw_name, [])):
            has_nix_packages = True
            continue
        if nix_registry.is_flake_registry_entry(name, registry_data.get(raw_name, [])):
            # Imported flakes are configuration modules, not replayable
            # catalog scripts. They still require the Nix bundle export.
            has_nix_packages = True
            continue
        if _is_removal_registry_entry(name, translations):
            continue
        if _registry_entry_blocks_manifest_export(registry_data.get(raw_name, [])):
            continue
        seen.add(key)
        candidates.append(name)

    # One batched catalog traversal replaces the previous per-name
    # find_script_by_name() scans, which materialized the whole AppStream
    # catalog for every recorded transaction (~0.3 s each) and froze the
    # export for tens of seconds on large registries.
    script_infos = _resolve_script_infos(candidates, translations)

    candidates = [
        name for name in candidates
        if str(name).strip().casefold() not in _SYSTEM_UPDATE_NAMES
        and "sysup" not in _registry_script_ids(script_infos[name])
    ]

    candidate_keys = {name.casefold(): name for name in candidates}
    called_children = set()

    # The registry records successful call_script invocations as
    # "called <registry identity>" in the caller transaction. Looking at
    # every retained caller also handles transitive chains (A -> B -> C).
    for caller in candidates:
        for _timestamp, operations in registry_data.get(caller, ()):
            for operation in operations:
                operation = str(operation or "").strip()
                prefix = "called "
                if not operation.casefold().startswith(prefix):
                    continue
                child = operation[len(prefix):].strip()
                child_key = child.casefold()
                if child_key in candidate_keys:
                    called_children.add(child_key)

    exported_names = [
        name for name in sorted(candidates, key=str.casefold)
        if name.casefold() not in called_children
    ]

    entries = []
    requires_homebrew = False
    for name in exported_names:
        formulae = []
        for _timestamp, operations in registry_data.get(name, ()):
            for operation in operations:
                if str(operation).startswith("homebrew "):
                    formulae.extend(str(operation).split()[1:])
        if name.startswith("homebrew:") and formulae:
            requires_homebrew = True
            entries.extend(f"homebrew:{formula}" for formula in dict.fromkeys(formulae))
            continue
        script_info = script_infos[name]
        stable_id = _entry_stable_id(script_info) if script_info else ""
        entry = f"script:{stable_id or name}"

        # Keep ordinary exports policy-following. Only pin the source when the
        # registry proves that the user installed a non-default AppStream source.
        source_override = _appstream_source_override(
            script_info, registry_data, name
        )
        if source_override:
            entry += f"@{source_override}"

        if source_override == "homebrew" or (
            script_info is not None
            and str(script_info.get("appstream_source", "") or "").strip()
            .casefold() == "homebrew"
        ):
            # A Homebrew-sourced entry can only replay when Brew is set up
            # first: Homebrew entries are absent from the AppStream catalog
            # until then.
            requires_homebrew = True

        entries.append(entry)

    if include_requirements:
        nix_state = registered_nix_state(registry_data)
        requirements = {
            "flathub": _registry_export_requires_flathub(registry_data, exported_names),
            "homebrew": requires_homebrew,
            "nix": bool(has_nix_packages or nix_state["required"]),
            "nix_state": nix_state,
        }
        return entries, requirements

    return entries


def export_registered_manifest(output_path=None, registry_data=None, translations=None):
    """Export registered LinuxToys operations to a ready-to-run manifest.

    The default destination is ``~/linuxtoys-manifest.txt``. The write is
    atomic so an interrupted export cannot leave a partially written manifest.
    Returns ``(path, entry_count)``.
    """
    destination = os.path.abspath(os.path.expanduser(
        output_path or "~/linuxtoys-manifest.txt"
    ))
    home = os.path.abspath(os.path.expanduser("~"))

    # The UI/CLI quick exporter is intentionally home-scoped by default. A
    # custom path remains available to callers/tests of this helper.
    os.makedirs(os.path.dirname(destination) or home, exist_ok=True)

    entries, requirements = build_registered_manifest_entries(
        registry_data, translations, include_requirements=True
    )
    requirement_lines = []
    if requirements.get("flathub"):
        requirement_lines.append("require:flathub")
    if requirements.get("homebrew"):
        requirement_lines.append("require:homebrew")
    if requirements.get("nix"):
        requirement_lines.append("require:nix")
        requirement_lines.append("require:nix-subsystem")

    nix_state = requirements.get("nix_state") or {}
    if requirements.get("nix"):
        try:
            bundle = nix_catalog.export_manifest_bundle(
                destination,
                nix_state.get("home") or (),
                nix_state.get("system") or (),
                nix_state.get("names") or {},
            )
        except (OSError, ValueError) as error:
            print(f"Warning: could not export the Nix manifest files: {error}")
        else:
            requirement_lines.append(f"# Nix files: {bundle}")

    lines = [
        "# LinuxToys Manifest File",
        "# Generated from the LinuxToys Action Registry",
        "",
        *requirement_lines,
        *entries,
        "",
    ]

    atomic_write_text(destination, "\n".join(lines), fsync=True)

    nix_count = 0
    if requirements.get("nix"):
        nix_count = int(nix_state.get("count") or 0)
        if not nix_count:
            nix_count = len(
                set(nix_state.get("home") or ())
                | set(nix_state.get("system") or ())
            )
    return destination, len(entries) + nix_count


def ensure_nix_snapshot():
    """Make the nixpkgs snapshot available for native-package conversion."""
    try:
        if nix_catalog.nix_executable() is None:
            return False
        if nix_catalog.cached_path() is not None:
            return True
        return bool(nix_catalog.load_or_refresh())
    except Exception:
        return False


def prepare_nix_manifest_import(manifest_path, native_packages=(), translations=None):
    """Prepare Nix requirements and the bundle import for a manifest.

    The exported Nix files are picked up from the directory next to the
    manifest. On NixOS, native package entries are converted to system-level
    Nix packages when the nixpkgs snapshot knows the same name. Every other
    target gets all exported Nix packages through home-manager.

    Callers must ensure Nix is present (``prepare_nix_installer``) before the
    returned script runs.

    Returns a dict with ``installer`` (reserved; always None now),
    ``import_script`` (one-shot bundle application), ``packages`` (native
    packages left for the distro manager), ``converted`` and user-facing
    ``warnings``/``errors``.
    """
    warnings = []
    errors = []
    if not nix_catalog.linux_arch():
        errors.append(
            "The Nix subsystem is only available on x86_64 and aarch64 hosts."
        )
        bundle = nix_catalog.find_manifest_bundle(manifest_path)
        return {
            "installer": None,
            "import_script": None,
            "packages": list(native_packages or ()),
            "converted": {},
            "warnings": warnings,
            "errors": errors,
            "bundle": os.fspath(bundle) if bundle else None,
            "home": [],
            "system": [],
            "names": {},
        }
    bundle = nix_catalog.find_manifest_bundle(manifest_path)
    state = nix_catalog.read_manifest_bundle(manifest_path) if bundle else None
    nix_ready = nix_catalog.nix_executable() is not None
    target_nixos = nix_catalog.is_nixos()

    home = list(state.get("home") or ()) if state else []
    system = list(state.get("system") or ()) if state else []
    names = dict(state.get("names") or {}) if state else {}
    source_system = str(state.get("source_system") or "") if state else ""
    target_system = nix_catalog.linux_arch()
    if source_system and target_system and source_system != target_system:
        warnings.append(
            f"This Nix bundle was exported for {source_system}; its packages "
            f"will be evaluated for {target_system}."
        )
        if nix_ready and (home or system):
            # A cross-ISA bundle may name attributes the target nixpkgs does
            # not provide. Validate against the target's host-specific
            # snapshot instead of failing the entire rebuild on one entry.
            try:
                if nix_catalog.cached_path() is None:
                    nix_catalog.load_or_refresh()
                available = nix_catalog.cached_path() is not None
            except Exception:
                available = False
            if available:
                kept_home = []
                for attr in home:
                    if nix_catalog.attr_available(attr):
                        kept_home.append(attr)
                    else:
                        warnings.append(
                            f"Nix package '{attr}' is not available for {target_system}; skipped."
                        )
                home = kept_home
                kept_system = []
                for attr in system:
                    if nix_catalog.attr_available(attr):
                        kept_system.append(attr)
                    else:
                        warnings.append(
                            f"Nix package '{attr}' is not available for {target_system}; skipped."
                        )
                system = kept_system
            else:
                warnings.append(
                    "The target nixpkgs package list is unavailable; "
                    "cross-architecture bundle packages were not verified."
                )

    # System-scope packages from a NixOS export have no system backend outside
    # NixOS: install them through home-manager instead.
    if not target_nixos and system:
        home = sorted(set(home) | set(system))
        system = []
        warnings.append(
            "System-level Nix packages will be installed through Home Manager "
            "because this system is not NixOS."
        )
    elif target_nixos and state and not state.get("source_nixos") and system:
        # Non-NixOS exports should never carry system-scope packages, but if a
        # hand-edited bundle does, keep them in Home Manager on NixOS too.
        home = sorted(set(home) | set(system))
        system = []

    converted = {}
    remaining_packages = list(dict.fromkeys(
        str(name).strip() for name in native_packages if str(name).strip()
    ))
    if target_nixos and remaining_packages:
        # The nixpkgs snapshot is the only reliable source for attribute
        # existence. Fetch it once when this host has Nix but no snapshot yet.
        try:
            if nix_ready and nix_catalog.cached_path() is None:
                nix_catalog.load_or_refresh()
        except Exception as error:
            warnings.append(f"Could not refresh the nixpkgs package list: {error}")

        kept = []
        for package in remaining_packages:
            attr = nix_catalog.package_attr(package)
            if attr:
                if attr not in home and attr not in system:
                    system.append(attr)
                converted[package] = attr
            else:
                kept.append(package)
        remaining_packages = kept
        if converted:
            warnings.append(
                "Native package(s) switched to system-level Nix packages: "
                + ", ".join(
                    f"{package} → {attr}"
                    for package, attr in sorted(converted.items())
                )
            )
        if kept and nix_ready:
            warnings.append(
                "No nixpkgs attribute was found for: " + ", ".join(kept)
            )

    installer = None
    import_script = None
    if state is None:
        warnings.append(
            "No exported Nix files were found next to this manifest; "
            "only the Nix subsystem requirements will be prepared."
        )
    try:
        import_script = nix_catalog.materialize_import(
            manifest_path,
            home,
            system,
            bundle=bundle,
        )
    except (OSError, ValueError) as error:
        errors.append(f"Could not prepare the Nix import: {error}")

    return {
        "installer": installer,
        "import_script": import_script,
        "packages": remaining_packages,
        "converted": converted,
        "warnings": warnings,
        "errors": errors,
        "bundle": os.fspath(bundle) if bundle else None,
        "home": sorted(set(home)),
        "system": sorted(set(system)),
        "names": names,
        "source_system": source_system,
        "target_system": target_system,
    }


def prepare_nix_installer(translations=None):
    """Return ``(needed, installer_script, error)`` for manifest imports."""
    if not nix_catalog.linux_arch():
        return True, None, (
            "The Nix subsystem is only available on x86_64 and aarch64 hosts."
        )
    if nix_catalog.nix_executable() is not None:
        return False, None, ""
    try:
        installer = find_script_by_id("nix", translations)
    except Exception:
        installer = None
    if installer is None:
        return True, None, (
            "This manifest requires the Nix subsystem, but Nix is not "
            "installed and the Nix installer entry is unavailable."
        )
    if installer.get("is_repo_entry"):
        try:
            installer = materialize_repo_script(installer)
        except (ValueError, NotImplementedError, OSError) as error:
            return True, None, f"Could not prepare the Nix installer: {error}"
    return True, installer, ""

def load_manifest(manifest_path='manifest.txt'):
    """
    Load script names from a manifest file.
    Validates that the first line is '# LinuxToys Manifest File' to confirm it's a valid manifest.
    Returns a list of script names, one per line.
    """
    if not os.path.exists(manifest_path):
        print(f"Error: Manifest file '{manifest_path}' not found.")
        return []

    script_names = []
    try:
        with open(manifest_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
            
            # Validate manifest format by checking first line
            if not lines:
                print(f"Error: Manifest file '{manifest_path}' is empty.")
                return []
                
            first_line = lines[0].strip()
            if first_line != '# LinuxToys Manifest File':
                print(f"Error: '{manifest_path}' is not a valid LinuxToys manifest file.")
                print(f"Expected first line: '# LinuxToys Manifest File'")
                print(f"Found: '{first_line}'")
                return []
            
            # Process the rest of the lines
            for line_num, line in enumerate(lines[1:], 2):  # Start from line 2
                line = line.strip()
                # Skip empty lines and comments
                if line and not line.startswith('#'):
                    if not valid_manifest_value(line):
                        print(f"Error: unsafe or malformed manifest entry on line {line_num}: {line!r}")
                        return []
                    script_names.append(line)
                    
    except Exception as e:
        print(f"Error reading manifest file '{manifest_path}': {e}")
        return []

    return script_names


def _publish_appstream_context():
    """Force a synchronous AppStream runtime rebuild for the current system.

    Mirrors the post-bootstrap refresh used by the TUI: after a source
    gains entries, resolution must not depend on a stale persisted
    AppStream generation. Best effort: warnings are printed, never raised.
    """
    try:
        from . import parser
        appstream_parser._runtime_catalog(
            parser.SCRIPTS_DIR,
            curated_entries=parser._get_appstream_curated_entries(),
            category_paths=parser._indexed_category_paths(),
        )
        appstream_parser.prepare_runtime_cache()
    except Exception as exc:
        print(f"Warning: Could not rebuild the AppStream runtime cache: {exc}")


def _bootstrap_homebrew_for_manifest(translations=None):
    """Ensure Homebrew is installed, then make its AppStream entries resolvable.

    Runs the same 'brew' setup script that Homebrew manifest entries use,
    then merges the formula snapshot into the on-disk AppStream catalog so
    Homebrew-sourced ``script:<id>`` entries can be resolved by this same
    run. Best effort on the AppStream part: only the Brew install result
    decides the return value.
    """
    from . import homebrew_catalog
    if homebrew_catalog.enabled():
        return True

    brew_script = find_script_by_id("brew", translations)
    if brew_script is None:
        return False
    code = run_script(brew_script)
    homebrew_catalog.invalidate_executable_cache()
    if code != 0 or not homebrew_catalog.enabled():
        return False

    try:
        appstream_cache.refresh_homebrew_cache()
    except Exception as exc:
        print(f"Warning: Could not refresh the Homebrew AppStream source: {exc}")
    _publish_appstream_context()
    return True


def _prepare_homebrew_manifest_entries(formulae, translations=None):
    """Validate exact formula IDs before setup; replay without a catalog lookup."""
    formulae = list(dict.fromkeys(formulae))
    for formula in formulae:
        if not valid_manifest_value(formula) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+_.@-]*", formula):
            raise ValueError(f"Invalid Homebrew formula name: {formula!r}")
    if not formulae:
        return []
    from . import homebrew_catalog
    if not homebrew_catalog.enabled() and not _bootstrap_homebrew_for_manifest(translations):
        raise ValueError("Could not prepare Homebrew required by this manifest.")
    return [{
        "name": formula, "registry_name": "homebrew:" + formula,
        "homebrew_name": formula, "package-name": formula,
        "appstream_source": "homebrew", "is_appstream_entry": True,
        "path": "appstream://homebrew/homebrew:" + formula,
    } for formula in formulae]


def _shell_exit_status(returncode):
    """Return the script's own exit code; a child killed by signal N becomes 128+N."""
    return returncode if returncode >= 0 else 128 - returncode


def run_script(script_info):
    if script_info.get("appstream_source") == "homebrew":
        from . import homebrew_catalog
        script_info = homebrew_catalog.materialize_install(script_info)
        script_info["cleanup_path"] = script_info["path"]
    try:
        return _run_script_impl(script_info)
    finally:
        cleanup_path = script_info.get("cleanup_path")
        if cleanup_path:
            try:
                os.unlink(cleanup_path)
            except OSError:
                pass


def _run_script_impl(script_info):
    """
    Execute a single script and return its exit code.
    In developer mode, performs dry-run validation instead of execution.
    """
    # Check if we should dry-run instead of execute

    try:
        from .dev_mode import should_dry_run_scripts, dry_run_script
        if should_dry_run_scripts():
            print(f"🧪 DRY-RUN MODE: Validating script instead of executing")
            dry_run_result = dry_run_script(script_info['path'])
            # Return 0 if validation passed, 1 if failed
            return 0 if dry_run_result['syntax_valid'] and dry_run_result['dependencies_valid'] else 1
    except ImportError:
        pass  # dev_mode not available, continue with normal execution
    
    print(f"Running script: {script_info['name']} ({script_info['path']})")
    print("-" * 50)
    
    try:
        child_env = script_environment(script_info, os.environ.copy())
        script_dir = _validate_script_dir()
        command = script_command(script_info['path'], script_dir)

        # Same preflight as the GUI runners: refuse runs that would enter a
        # native package transaction while another package-manager process is
        # already running (EASY_CLI and manifest mode are CLI contexts, so
        # the refusal is reported in text rather than with a dialog).
        if package_guard.native_transaction_conflict(script_info['path'], script_dir):
            if not _wait_for_package_manager():
                _print_busy_package_manager(timeout=True)
                return 1

        if os.environ.get("EASY_CLI") == "1":
            result = subprocess.run(command,
                                    stdin=sys.stdin,
                                    stdout=sys.stdout,
                                    stderr=sys.stderr,
                                    env=child_env)

        else:
            # Execute through the same library-aware preamble used by the GUI.
            result = subprocess.run(command,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                universal_newlines=True,
                                env=child_env)
        
        # Print the output
        if result.stdout:
            print(result.stdout)
        
        exit_status = _shell_exit_status(result.returncode)
        print(f"\n--- Script finished with exit code: {exit_status} ---")
        return exit_status
        
    except Exception as e:
        print(f"Error executing script '{script_info['name']}': {e}")
        return 1


def run_update_check_cli(translations=None):
    """
    CLI function to check for updates.

    Returns:
        bool: True when an update is available, False otherwise.
    """
    print("LinuxToys Update Checker\n")
    
    # Run update check with verbose output and no dialog
    _check = UpdateHelper()
    update_available = _check._update_available()
    if update_available:
        print(f"⚡️ A new version {_check._latest_ver.get('tag_name', '')} of LinuxToys is available.\n")
        print(_check._latest_ver.get('body', 'No changelog available.'), '\n')
        
        # In headless mode (UPD_SERVICE=1), automatically accept the update
        if os.environ.get('UPD_SERVICE') == '1':
            print("Running in headless updater service mode. Automatically applying update...")
            resp = 'y'
        else:
            # In interactive mode, prompt the user
            try:
                resp = input(">>> Do you want to update to the latest version? [y/N]: ").strip().lower()
            except EOFError:
                # If input fails (no terminal), default to 'n' to avoid errors
                print("No terminal available. Update declined.")
                resp = 'n'
        
        if resp == 'y':
            # The prompt (or the headless service's start) may outlast the
            # release check: another update path could have installed the
            # release in the meantime. Re-verify before touching packages.
            proceed, _latest = recheck_update_available()
            if not proceed:
                print("✓ It's already on the latest available version.")
                return False
            try:
                # The headless service has no controlling terminal: reuse the
                # GUI's background updater, which pre-authenticates through the
                # shared library and sources the installer in the same shell
                # instead of losing sudo's authorization through a pipe.
                if os.environ.get('UPD_SERVICE') == '1':
                    from .updater.update_helper import run_background_update
                    success, error = run_background_update()
                    if success:
                        print("✓ LinuxToys updated.")
                    else:
                        print(f"✗ An error occurred during the update process.\n{error}")
                else:
                    subprocess.run(['sh', '-c', 'curl -fsSL https://linux.toys/install.sh | bash'], check=True)
            except Exception as e:
                print(f"✗ An error occurred during the update process.\n{str(e)}")
    else:
        print("✓ It's already on the latest available version.")
    return update_available


def check_ostree_deployment_cli(translations=None):
    """
    CLI function to check for pending ostree deployments and handle reboot requirement.
    
    Returns:
        bool: True if user chose to continue despite pending deployments, 
              False if user chose to exit/reboot
    """
    print("Checking for pending system updates...")
    
    if not check_ostree_pending_deployments():
        return True  # No pending deployments, continue normally
    
    # Use translations if available, fallback to English
    title = translations.get('ostree_deployment_title', 'Pending System Updates') if translations else 'Pending System Updates'
    message = translations.get('ostree_deployment_message', 
        'Your system has pending updates that require a reboot to complete. You must reboot your computer to apply these changes before installing additional features.'
    ) if translations else 'Your system has pending updates that require a reboot to complete. You must reboot your computer to apply these changes before installing additional features.'
    
    reboot_now_text = translations.get('reboot_now_btn', 'Reboot Now') if translations else 'Reboot Now'
    reboot_later_text = translations.get('reboot_later_btn', 'Reboot Later') if translations else 'Reboot Later'
    
    print("\n" + "=" * 60)
    print(f"WARNING: {title.upper()}")
    print("=" * 60)
    print(message)
    print()
    print("Options:")
    print(f"  1. {reboot_now_text} (recommended)")
    print(f"  2. Exit LinuxToys and {reboot_later_text.lower()}")
    print("  3. Continue anyway (not recommended)")
    print()
    
    while True:
        try:
            choice = input("Please choose an option [1/2/3]: ").strip()
            
            if choice == '1':
                # Attempt to reboot the system
                print("Initiating system reboot...")
                try:
                    subprocess.run(['systemctl', 'reboot'], check=True)
                    return False  # This line shouldn't be reached if reboot succeeds
                except subprocess.CalledProcessError as e:
                    print(f"Error: Failed to initiate reboot: {e}")
                    print("Please reboot manually using your system's power menu.")
                    return False
                except Exception as e:
                    print(f"Error: An error occurred while trying to reboot: {e}")
                    print("Please reboot manually using your system's power menu.")
                    return False
                    
            elif choice == '2':
                # Exit the application
                print(f"Exiting LinuxToys. Please reboot your system and try again.")
                return False
                
            elif choice == '3':
                # Continue despite warning
                print("Warning: Continuing without rebooting may cause issues.")
                print("Some scripts may not work correctly until you reboot.")
                return True
                
            else:
                print("Invalid choice. Please enter 1, 2, or 3.")
                
        except KeyboardInterrupt:
            print("\n\nOperation cancelled. Exiting LinuxToys.")
            return False
        except EOFError:
            print("\n\nInput ended. Exiting LinuxToys.")
            return False



def parse_manifest_arguments(argv=None):
    """Parse manifest-mode CLI arguments."""
    parser = argparse.ArgumentParser(add_help=False, prog='linuxtoys')
    parser.add_argument('manifest_path', nargs='?', default='manifest.txt')
    parser.add_argument('--check-updates', action='store_true')
    parser.add_argument('--yes', '-y', action='store_true')
    parser.add_argument('--help', '-h', action='store_true')
    args, unknown = parser.parse_known_args(argv)
    if args.manifest_path in {'check-updates', 'update-check'}:
        args.check_updates = True
        args.manifest_path = 'manifest.txt'
    if unknown:
        raise ValueError(f"unrecognized argument(s): {' '.join(unknown)}")
    return args


def print_cli_usage():
    """
    Print usage information for CLI mode.
    """
    print("LinuxToys CLI Usage:")
    print("=" * 40)
    print("LT_MANIFEST=1 python3 linuxtoys.py [options]")
    print()
    print("Options:")
    print("  <no arguments>           - Use default 'manifest.txt' in current directory")
    print("  <manifest_path>          - Use specified manifest file")
    print("  check-updates            - Check for LinuxToys updates")
    print("  update-check             - Check for LinuxToys updates")
    print("  --check-updates          - Check for LinuxToys updates")
    print("  --yes, -y                - Skip confirmation")
    print("  --help, -h               - Show this help message")
    print()
    print("Manifest File Format:")
    print("  - First line must be: # LinuxToys Manifest File")
    print("  - List items one per line (scripts, packages, or flatpaks)")
    print("  - script:<id> uses LinuxToys' portable internal ID (recommended)")
    print("  - script:<id>@native/@flatpak preserves an explicit non-default source choice")
    print("  - require:flathub ensures Flatpak/Flathub is available before resolution")
    print("  - require:homebrew ensures Homebrew is available before resolution")
    print("  - require:nix installs Nix when it is missing")
    print("  - require:nix-subsystem prepares Home Manager and applies the exported Nix files")
    print("  - registry exports with Nix packages write a <manifest>-nix/ flake/module bundle")
    print("  - package:<name>, flatpak:<id>, and homebrew:<formula> request exact source identifiers")
    print("  - Lines starting with # are comments")
    print("  - Empty lines are ignored")
    print()
    print("Examples:")
    print("  LT_MANIFEST=1 python3 linuxtoys.py")
    print("  LT_MANIFEST=1 python3 linuxtoys.py /path/to/my-manifest.txt")
    print("  LT_MANIFEST=1 python3 linuxtoys.py check-updates")


def run_manifest_mode(translations=None):
    """
    Main function for CLI manifest mode.
    Loads the manifest, finds scripts, checks compatibility, and runs them sequentially.
    
    Command-line usage:
    - No arguments: uses default 'manifest.txt' in current directory
    - check-updates/update-check/--check-updates: runs update check
    - --help/-h: shows usage information
    - <manifest_path>: uses specified manifest file path
    """
    try:
        args = parse_manifest_arguments(sys.argv[1:])
    except ValueError as exc:
        print(f"Error: {exc}")
        print_cli_usage()
        return 2

    if args.help:
        print_cli_usage()
        return 0
    if args.check_updates:
        return 1 if run_update_check_cli(translations) else 0

    # Outdated-version gate: CLI manifests mix scripts with package
    # transactions; when scripts are blocked, the whole batch stays off so
    # the run does not start half-updated. `linuxtoys update` above stays
    # available in every case — it is the way out.
    gate = version_gate.check()
    message = version_gate.refusal_message(gate)
    if message:
        print(f"✗ {message}")
        return 1

    manifest_path = args.manifest_path

    print("LinuxToys CLI Manifest Mode")
    print("=" * 40)
    
    # Display which manifest file is being used
    if manifest_path != 'manifest.txt':
        print(f"Using manifest file: {manifest_path}")
        print()
    
    # Check for pending ostree deployments on compatible systems
    system_compat_keys = get_system_compat_keys()
    if {'ostree', 'ublue'} & system_compat_keys and not check_ostree_deployment_cli(translations):
        # User chose to exit or reboot
        return 0
    
    # Load script names from manifest
    script_names = load_manifest(manifest_path)
    if not script_names:
        print("No scripts found in manifest or manifest file is empty.")
        return 1

    print(f"Found {len(script_names)} item(s) in manifest:")
    for name in script_names:
        print(f"  - {name}")
    print()

    # Get system compatibility keys for filtering
    compat_keys = get_system_compat_keys()
    print(f"System compatibility keys: {', '.join(compat_keys) if compat_keys else 'None'}")
    print()

    # Find and validate all scripts first, also check for packages/flatpaks
    scripts_to_run = []
    packages_to_install = []
    flatpaks_to_install = []
    snaps_to_install = []
    invalid_items = []
    
    # Explicit prefixes avoid ambiguity; unprefixed entries retain auto-detection.
    potential_flatpaks = []
    explicit_packages = []
    explicit_snaps = []
    explicit_homebrew = []
    explicit_scripts = []
    manifest_requirements = set()
    other_items = []
    for raw_name in script_names:
        prefix, separator, value = raw_name.partition(':')
        if separator and prefix.lower() in {'script', 'package', 'pkg', 'flatpak', 'snap', 'homebrew', 'require'}:
            name = value.strip()
            if not name:
                print(f"Error: empty manifest entry '{raw_name}'.")
                invalid_items.append(raw_name)
            elif prefix.lower() == 'script':
                script_id = name
                source_override = ""
                if "@" in name:
                    candidate_id, candidate_source = name.rsplit("@", 1)
                    if candidate_source.casefold() in {"native", "flatpak", "snap", "homebrew"}:
                        script_id = candidate_id
                        source_override = candidate_source.casefold()
                explicit_scripts.append((script_id, source_override))
            elif prefix.lower() in {'package', 'pkg'}:
                explicit_packages.append(name)
            elif prefix.lower() == 'homebrew':
                explicit_homebrew.append(name)
            elif prefix.lower() == 'snap':
                explicit_snaps.append(name)
            elif prefix.lower() == 'require':
                requirement = name.casefold()
                if requirement in {"flathub", "homebrew", "nix", "nix-subsystem"}:
                    manifest_requirements.add(requirement)
                else:
                    print(f"Error: unknown manifest requirement '{name}'.")
                    invalid_items.append(raw_name)
            else:
                potential_flatpaks.append(name)
        else:
            # Unprefixed entries are resolved as LinuxToys/AppStream first.
            # Only unresolved dotted IDs fall through to Flatpak auto-detection.
            other_items.append(raw_name)

    # A manifest can be restored on a fresh system that has no Flatpak yet.
    # Bootstrap Flatpak/Flathub before validation so explicit Flatpak IDs can be
    # checked and the newly available Flathub AppStream catalog can participate
    # in script/AppStream resolution during this same run.
    pinned_flatpak = any(
        source_override == "flatpak"
        for _script_id, source_override in explicit_scripts
    )
    if (
        "flathub" in manifest_requirements
        or potential_flatpaks
        or pinned_flatpak
    ) and not _bootstrap_flatpak_for_manifest():
        print("Error: Could not prepare Flatpak/Flathub required by this manifest.")
        return 2

    # Homebrew-sourced entries only exist in the AppStream catalog once Brew
    # is enabled, so the prerequisite must be satisfied before any script
    # resolution happens. Explicit homebrew:<formula> entries already
    # bootstrap Brew through _prepare_homebrew_manifest_entries below.
    if not explicit_homebrew:
        needs_homebrew = (
            "homebrew" in manifest_requirements
            or any(
                source_override == "homebrew"
                for _script_id, source_override in explicit_scripts
            )
        )
        if needs_homebrew and not _bootstrap_homebrew_for_manifest(translations):
            print("Error: Could not prepare Homebrew required by this manifest.")
            return 2

    if explicit_homebrew:
        try:
            scripts_to_run.extend(_prepare_homebrew_manifest_entries(explicit_homebrew, translations))
        except ValueError as exc:
            print(f"Error: {exc}")
            return 2

    # Nix is a hard prerequisite: install it before resolving/converting any
    # package entry so the nixpkgs snapshot and Home Manager are available.
    needs_nix = bool({"nix", "nix-subsystem"} & manifest_requirements)
    if needs_nix:
        needed, installer, error = prepare_nix_installer(translations)
        if error:
            print(f"Error: {error}")
            return 2
        if needed and installer is not None:
            print("Nix is required by this manifest; installing it...")
            print("=" * 60)
            if run_script(installer) != 0:
                print("Error: Could not install Nix required by this manifest.")
                return 2
            nix_catalog.invalidate_executable_cache()
            print("Nix installed.")
            print()
    nix_target = needs_nix and nix_catalog.is_nixos()
    if nix_target:
        ensure_nix_snapshot()

    for package_name in explicit_packages:
        if not valid_package_name(package_name):
            print(f"Error: invalid package name '{package_name}'.")
            invalid_items.append(package_name)
        elif nix_target and nix_catalog.package_attr(package_name):
            print(f"✓ Found Nix package: {package_name}")
            packages_to_install.append(package_name)
        elif check_package_exists(package_name):
            print(f"✓ Found package: {package_name}")
            packages_to_install.append(package_name)
        else:
            print(f"Error: package '{package_name}' was not found in available repositories.")
            invalid_items.append(package_name)

    # Explicit script: entries are stable LinuxToys IDs. Resolve them strictly
    # through the internal ID namespace so manifests remain independent of the
    # display name, active language, distro package name, or chosen install source.
    #
    # A portable ID may refer to a Flathub-only AppStream application that is not
    # visible yet on a fresh system. Resolve once against the current catalog; if
    # anything remains unknown and Flatpak/Flathub is absent, bootstrap it, rebuild
    # AppStream synchronously, then retry only those unresolved IDs.
    resolved_explicit_scripts = []
    unresolved_explicit_scripts = []

    for script_id, source_override in explicit_scripts:
        script_info = find_script_by_id(script_id, translations)
        if script_info is None:
            unresolved_explicit_scripts.append((script_id, source_override))
        else:
            resolved_explicit_scripts.append((script_id, source_override, script_info))

    if unresolved_explicit_scripts:
        flatpak_ready = shutil.which("flatpak") is not None
        if flatpak_ready:
            try:
                remote = subprocess.run(
                    ["flatpak", "remote-list", "--columns=name"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=30,
                    env=os.environ.copy(),
                )
                flatpak_ready = (
                    remote.returncode == 0
                    and "flathub" in {line.strip() for line in remote.stdout.splitlines()}
                )
            except (subprocess.TimeoutExpired, OSError):
                flatpak_ready = False

        if not flatpak_ready:
            if _bootstrap_flatpak_for_manifest():
                still_unresolved = []
                for script_id, source_override in unresolved_explicit_scripts:
                    script_info = find_script_by_id(script_id, translations)
                    if script_info is None:
                        still_unresolved.append((script_id, source_override))
                    else:
                        resolved_explicit_scripts.append(
                            (script_id, source_override, script_info)
                        )
                unresolved_explicit_scripts = still_unresolved
            else:
                print("Error: Could not prepare Flatpak/Flathub while resolving portable manifest IDs.")

    for script_id, source_override in unresolved_explicit_scripts:
        print(f"Error: LinuxToys ID '{script_id}' was not found on this system.")
        invalid_items.append(f"script:{script_id}")

    for script_id, source_override, script_info in resolved_explicit_scripts:
        if source_override:
            selected_source = _select_manifest_source(script_info, source_override)
            if selected_source is None:
                print(
                    f"Error: LinuxToys ID '{script_id}' does not provide the "
                    f"requested '{source_override}' source on this system."
                )
                invalid_items.append(f"script:{script_id}@{source_override}")
                continue
            script_info = selected_source
        if script_info.get("appstream_source") == "homebrew":
            from . import homebrew_catalog
            if not homebrew_catalog.enabled():
                invalid_items.append(script_info.get("name", "Homebrew"))
                continue
        elif script_info.get("is_repo_entry"):
            try:
                script_info = materialize_repo_script(script_info)
            except (ValueError, NotImplementedError, OSError) as exc:
                print(f"Error: Could not prepare LinuxToys entry '{script_id}': {exc}")
                invalid_items.append(f"script:{script_id}")
                continue
        else:
            if not script_is_compatible(script_info['path'], compat_keys):
                print(f"Warning: LinuxToys entry '{script_id}' is not compatible with this system. Skipping.")
                continue
            if is_containerized() and not script_is_container_compatible(script_info['path']):
                print(f"Warning: LinuxToys entry '{script_id}' is not compatible with containerized systems. Skipping.")
                continue

        scripts_to_run.append(script_info)

    # Check flatpaks asynchronously
    if potential_flatpaks:
        print(f"Checking {len(potential_flatpaks)} potential flatpak(s) asynchronously...")
        flatpak_exists_results = asyncio.run(check_flatpaks_async(potential_flatpaks))
        for name, exists in zip(potential_flatpaks, flatpak_exists_results):
            if not valid_flatpak_id(name):
                print(f"Error: invalid Flatpak ID '{name}'.")
                invalid_items.append(name)
            elif exists:
                print(f"✓ Found flatpak: {name}")
                flatpaks_to_install.append(name)
            else:
                print(f"Error: Flatpak '{name}' was not found in configured remotes.")
                invalid_items.append(name)

    # Check other items (scripts and packages)
    for script_name in other_items:
        # Check if it's a script
        script_info = find_script_by_name(script_name, translations)
        
        if script_info is None:
            # Not a LinuxToys/AppStream entry. Preserve smart Flatpak detection,
            # but only after stable AppStream IDs had a chance to resolve.
            if valid_flatpak_id(script_name):
                potential_flatpaks.append(script_name)
                continue

            # On NixOS, a manifest-exported native package can be fulfilled by
            # its nixpkgs attribute. Validate it here so the later Nix import
            # conversion is not rejected by the distro package manager.
            if nix_target and nix_catalog.package_attr(script_name):
                print(f"✓ Found Nix package: {script_name}")
                packages_to_install.append(script_name)
                continue

            # Otherwise validate and check it as a system package.
            if not valid_package_name(script_name):
                print(f"Error: unsafe or malformed manifest item '{script_name}'.")
                invalid_items.append(script_name)
                continue
            if check_package_exists(script_name):
                print(f"✓ Found package: {script_name}")
                packages_to_install.append(script_name)
                continue
            
            # Neither script nor package found
            print(f"Error: '{script_name}' is not a LinuxToys script or an available package.")
            invalid_items.append(script_name)
            continue
            
        if script_info.get("appstream_source") == "homebrew":
            from . import homebrew_catalog
            if not homebrew_catalog.enabled():
                invalid_items.append(script_info.get("name", "Homebrew"))
                continue
        elif script_info.get("is_repo_entry"):
            # repo_parser already applied the entry's os/hardware compatibility.
            # Its repo:// path must become a real file before execution.
            try:
                script_info = materialize_repo_script(script_info)
            except (ValueError, NotImplementedError, OSError) as exc:
                print(f"Error: Could not prepare repository entry '{script_name}': {exc}")
                invalid_items.append(script_name)
                continue
        else:
            # Physical scripts retain their normal metadata compatibility checks.
            if not script_is_compatible(script_info['path'], compat_keys):
                print(f"Warning: Script '{script_name}' is not compatible with this system. Skipping.")
                continue

            # Check container compatibility
            if is_containerized() and not script_is_container_compatible(script_info['path']):
                print(f"Warning: Script '{script_name}' is not compatible with containerized systems. Skipping.")
                continue

        scripts_to_run.append(script_info)

    # Unprefixed dotted IDs that did not resolve to AppStream are Flatpak
    # candidates. Validate those now; explicit flatpak: entries were handled
    # by the earlier batch.
    unresolved_flatpaks = [
        name for name in potential_flatpaks
        if name not in flatpaks_to_install and name not in invalid_items
    ]
    if unresolved_flatpaks:
        print(f"Checking {len(unresolved_flatpaks)} potential flatpak(s) asynchronously...")
        flatpak_exists_results = asyncio.run(check_flatpaks_async(unresolved_flatpaks))
        for name, exists in zip(unresolved_flatpaks, flatpak_exists_results):
            if exists:
                print(f"✓ Found flatpak: {name}")
                flatpaks_to_install.append(name)
            else:
                print(f"Error: Flatpak '{name}' was not found in configured remotes.")
                invalid_items.append(name)

    if invalid_items:
        print("\nManifest validation failed. Nothing will be executed or installed.")
        print("Rejected item(s):")
        for item in invalid_items:
            print(f"  - {item}")
        return 2

    if needs_nix:
        prepared = prepare_nix_manifest_import(
            manifest_path,
            packages_to_install,
            translations,
        )
        if prepared["errors"]:
            for error in prepared["errors"]:
                print(f"Error: {error}")
            return 2
        packages_to_install = prepared["packages"]
        for warning in prepared["warnings"]:
            print(f"Warning: {warning}")
        if prepared["import_script"] is not None:
            scripts_to_run.insert(0, prepared["import_script"])
        if prepared["bundle"]:
            print(f"Nix manifest files: {prepared['bundle']}")

    total_items = len(scripts_to_run) + len(packages_to_install) + len(flatpaks_to_install) + len(snaps_to_install)
    
    if total_items == 0:
        print("No compatible scripts, packages, or flatpaks found to run/install.")
        return 1

    print(f"Will execute/install {total_items} item(s):")
    for script in scripts_to_run:
        print(f"  - [SCRIPT] {script['name']}")
    for package in packages_to_install:
        print(f"  - [PACKAGE] {package}")
    for flatpak in flatpaks_to_install:
        print(f"  - [FLATPAK] {flatpak}")
    print()

    # Ask for confirmation unless --yes was supplied.
    if not args.yes:
        try:
            response = input("Continue? [y/N]: ").strip().lower()
            if response not in ['y', 'yes']:
                print("Operation cancelled.")
                return 0
        except (KeyboardInterrupt, EOFError):
            print("\nOperation cancelled.")
            return 0

    # Execute scripts and install packages/flatpaks sequentially
    failed_items = []
    current_item = 0
    
    # Install packages first in one library call.
    if packages_to_install:
        current_item += len(packages_to_install)
        print(f"\nInstalling {len(packages_to_install)} package(s)...")
        print("=" * 60)
        if install_packages(packages_to_install):
            for package in packages_to_install:
                print(f"✓ Successfully installed package: {package}")
        else:
            for package in packages_to_install:
                failed_items.append(('PACKAGE', package, 1))
            print("✗ Package installation failed")

    # Avoid concurrent Flatpak/sudo operations by using one pkg_flat call.
    if snaps_to_install:
        current_item += len(snaps_to_install)
        print(f"\nInstalling {len(snaps_to_install)} Snap(s)...")
        if install_snaps(snaps_to_install):
            for snap_name in snaps_to_install:
                print(f"✓ Successfully installed snap: {snap_name}")
        else:
            for snap_name in snaps_to_install:
                print(f"✗ Failed to install snap: {snap_name}")

    if flatpaks_to_install:
        current_item += len(flatpaks_to_install)
        print(f"\nInstalling {len(flatpaks_to_install)} Flatpak(s)...")
        print("=" * 60)
        if install_flatpaks(flatpaks_to_install):
            for flatpak in flatpaks_to_install:
                print(f"✓ Successfully installed flatpak: {flatpak}")
        else:
            for flatpak in flatpaks_to_install:
                failed_items.append(('FLATPAK', flatpak, 1))
            print("✗ Flatpak installation failed")

    # Execute scripts last
    for script_info in scripts_to_run:
        current_item += 1
        print(f"\n[{current_item}/{total_items}] Executing script: {script_info['name']}")
        print("=" * 60)
        
        exit_code = run_script(script_info)
        
        if exit_code != 0:
            failed_items.append(('SCRIPT', script_info['name'], exit_code))
            print(f"Script '{script_info['name']}' failed with exit code {exit_code}")
            
            # Ask if user wants to continue on failure
            try:
                response = input("Continue with remaining items? [y/N]: ").strip().lower()
                if response not in ['y', 'yes']:
                    print("Execution stopped.")
                    break
            except KeyboardInterrupt:
                print("\nExecution stopped.")
                break

    # Summary
    print("\n" + "=" * 60)
    print("EXECUTION SUMMARY")
    print("=" * 60)
    successful_count = total_items - len(failed_items)
    print(f"Successfully executed/installed: {successful_count}/{total_items} items")
    
    if failed_items:
        print("Failed items:")
        for item_type, item_name, exit_code in failed_items:
            print(f"  - [{item_type}] {item_name} (exit code: {exit_code})")
        return 1
    else:
        print("All scripts executed and packages/flatpaks installed successfully!")
        return 0
