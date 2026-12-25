"""
Registry-based revert helper for undoing LinuxToys script installations.

Uses the execution registry to track and reverse operations performed during script execution.
Each operation is reversed, with file restorations from .bak files and package removals executed.
"""

import base64
import os
import tempfile
import subprocess
import shlex

from .compat import get_linuxtoys_cache_dir
from .container_guard import filter_removable_packages
from .registry_utils import normalize_registry_content, load_registry_transactions
from .architecture_files import flatpak_bundle_ref


_EXECUTED_NAMES_CACHE = {"key": None, "executed": frozenset()}


def _run_ok(cmd):
    """Execute a command and return True if successful."""
    try:
        return subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode == 0
    except Exception:
        return False


def _detect_package_manager():
    """Detect which package manager is available on the system."""
    if _run_ok(["bash", "-lc", "command -v rpm-ostree >/dev/null 2>&1"]):
        return "rpm-ostree"
    if _run_ok(["bash", "-lc", "command -v apt >/dev/null 2>&1"]):
        return "apt"
    if _run_ok(["bash", "-lc", "command -v dnf >/dev/null 2>&1"]):
        return "dnf"
    if _run_ok(["bash", "-lc", "command -v pacman >/dev/null 2>&1"]):
        return "pacman"
    if _run_ok(["bash", "-lc", "command -v zypper >/dev/null 2>&1"]):
        return "zypper"
    if _run_ok(["bash", "-lc", "command -v eopkg >/dev/null 2>&1"]):
        return "eopkg"
    return None


def _load_from_transmap(transmap_path):
    """
    Load operations from a transmap file created during script execution.

    Returns a list of operation strings in the order they appear in the file.
    Returns empty list if file doesn't exist or cannot be read.
    """
    if not os.path.exists(transmap_path):
        return []

    try:
        with open(transmap_path, "r") as f:
            content = f.read()
    except Exception:
        return []

    operations = []

    # Parse operation lines (format: "operation_type operand1 operand2 ...")
    for line in content.split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):  # Skip empty lines and comments
            operations.append(line)

    return operations


def _load_last_execution(script_name):
    """
    Load the last execution record for a stable registry identity or UI display name.

    Stable IDs are preferred. The display-name fallback keeps older callers (such
    as terminal remove-button availability checks) working without making the
    registry itself language-dependent.
    """
    registry_entries = _load_registry_entries()
    if not registry_entries:
        return []

    parsed_entries = [
        (entry["name"], entry) for entry in reversed(registry_entries)
    ]

    for stored_name, entry in parsed_entries:
        if stored_name == script_name:
            return list(entry["operations"])

    # A caller may still pass the localized pretty name. Resolve stored stable IDs
    # to their current display names only for lookup; never rewrite registry data.
    try:
        from .lang_utils import load_translations
        from .parser import get_display_name

        translations = load_translations()
        target = str(script_name).strip().casefold()
        for stored_name, entry in parsed_entries:
            display_name = get_display_name(stored_name, translations)
            if str(display_name).strip().casefold() == target:
                return list(entry["operations"])
    except Exception:
        pass

    return []


def _load_registry_entries():
    """Load registry transactions in chronological order (mtime-memoized).

    Delegates to the canonical ordered view in ``registry_utils``.
    """
    return load_registry_transactions()


def _find_registry_execution(entries, script_name, before_index=None):
    """
    Find the newest transaction for script_name before before_index.

    This lets a parent resolve the exact child transaction that preceded it,
    instead of blindly selecting the child's latest registry transaction.
    """
    if before_index is None:
        before_index = len(entries)

    for index in range(before_index - 1, -1, -1):
        if entries[index]["name"] == script_name:
            return index, entries[index]

    return None, None

def _get_executed_script_names():
    """
    Return a set of script names that have non-empty execution records.

    This is a faster alternative to calling _load_last_execution for every
    script when only the presence of a record is needed (e.g. caching the
    removable state of many scripts at once).
    """
    global _EXECUTED_NAMES_CACHE
    registry_file = os.path.join(get_linuxtoys_cache_dir(), "registry")
    executed = set()

    if not os.path.exists(registry_file):
        _EXECUTED_NAMES_CACHE = {"key": None, "executed": frozenset()}
        return executed

    try:
        stat = os.stat(registry_file)
        cache_key = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return executed

    if _EXECUTED_NAMES_CACHE["key"] == cache_key:
        return set(_EXECUTED_NAMES_CACHE["executed"])

    try:
        with open(registry_file, "r") as f:
            content = f.read()
    except Exception:
        return executed

    entries = normalize_registry_content(content).split("---\n")

    for entry in entries:
        entry = entry.strip()
        if not entry:
            continue

        lines = entry.split("\n")
        if not lines:
            continue

        first_line = lines[0]
        if "Script: " not in first_line:
            continue

        script_name = first_line.split("Script: ", 1)[1].strip()
        if not script_name:
            continue

        # Only count entries that actually recorded changes. Marker-only
        # transactions ("manifest-export skip") are metadata, not installs: a
        # failed AppImage/local-package job that never ran must not keep the
        # app looking installed with nothing to remove.
        has_operations = False
        for line in lines[1:]:
            line = line.strip()
            if line.startswith("- "):
                op_line = line[2:].strip()
                if op_line and op_line not in ("Changes:", "Changes: (none)") \
                        and op_line.casefold() != "manifest-export skip":
                    has_operations = True
                    break

        if has_operations:
            executed.add(script_name)

    _EXECUTED_NAMES_CACHE = {
        "key": cache_key, "executed": frozenset(executed),
    }
    return set(executed)


def _parse_operation(op_line):
    """
    Parse an operation line from the transmap.

    Returns a tuple of (operation_type, operands_list)
    E.g., "pkg curl git vim" -> ("pkg install", ["curl", "git", "vim"])
          "pkg rm curl" -> ("pkg rm", ["curl"])
          "pkg file /path/to/pkg.deb" -> ("pkg file", ["/path/to/pkg.deb"])
          "edited /etc/config" -> ("edited", ["/etc/config"])
          "sysd enabled ssh" -> ("sysd", ["enabled", "ssh"])
          "flatpak app1 app2" -> ("flatpak", ["app1", "app2"])
          "chsh /bin/zsh" -> ("chsh", ["/bin/zsh"])
          "exec amdgpu-install" -> ("exec", ["amdgpu-install"])
          "WARN: message text" -> ("warn", ["message", "text", ...])
    """
    parts = op_line.split()
    if not parts:
        return None, []

    op_type = parts[0]

    # Strip trailing colon from operation type if present (e.g., "WARN:" -> "warn")
    if op_type.endswith(':'):
        op_type = op_type[:-1].lower()
    else:
        op_type = op_type.lower() if op_type.lower() in ("warn",) else op_type

    if len(parts) > 1:
        # For operations with multiple parts (e.g., "sysd enabled service")
        if op_type == "sysd":
            # User mode
            if len(parts) >= 4 and parts[1] == "usermode":
                return op_type, [parts[1], parts[2], parts[3]]
            # System mode
            if len(parts) >= 3:
                return op_type, [parts[1], parts[2]]
            return op_type, parts[1:]
        elif op_type == "pkg":
            # pkg operations have different formats:
            # "pkg rm package" -> distinguish removal
            # "pkg file /path" -> distinguish from file
            # "pkg package1 package2" -> regular installation
            if len(parts) >= 2 and parts[1] == "rm":
                # Removal: "pkg rm curl" or "pkg rm curl git"
                return "pkg rm", parts[2:]
            elif len(parts) >= 2 and parts[1] == "make":
                # Makefile install: "pkg make SOURCE_URL"
                return "pkg make", parts[2:]
            elif len(parts) >= 2 and parts[1] == "file":
                # From file: "pkg file /path/to/file"
                return "pkg file", parts[2:]
            else:
                # Installation: "pkg curl git vim"
                return "pkg install", parts[1:]
        elif op_type == "nix":
            # Nix package transaction: "nix install <attr> <scope>".
            # Imported flake transaction:
            # "nix flake install <scope> <encoded-state-id>".
            if len(parts) >= 5 and parts[1] == "flake" and parts[2] == "install":
                return "nix flake install", parts[3:5]
            if len(parts) >= 4 and parts[1] == "install":
                return "nix install", parts[2:4]
            return op_type, parts[1:]
        elif op_type == "flatpak":
            # flatpak can have multiple operands (e.g., "flatpak app1 app2")
            return op_type, parts[1:]
        elif op_type in ("homebrew", "homebrew-manager"):
            return op_type, parts[1:]
        elif op_type == "snap":
            # snap can have multiple operands (e.g., "snap app1 app2")
            return op_type, parts[1:]
        elif op_type == "override":
            # override scope type setting target
            return op_type, parts[1:]
        elif op_type == "appimage":
            # appimage can have multiple operands (e.g., "appimage file1.appimage file2.appimage")
            return op_type, parts[1:]
        elif op_type == "tarball":
            # tarball operations record installed application directory names.
            return op_type, parts[1:]
        elif op_type == "npm":
            # npm operations have format: "npm package" or "npm pkg1 pkg2" (multiple packages)
            return op_type, parts[1:]
        elif op_type == "bun":
            # bun operations have format: "bun package" or "bun pkg1 pkg2" (multiple packages)
            return op_type, parts[1:]
        elif op_type == "distrobox":
            # distrobox operations have format: "distrobox container_name"
            return op_type, parts[1:]
        elif op_type == "distrobox-fs":
            # Encoded format: "distrobox-fs action container64 path64".
            # Base64 keeps arbitrary container names and paths safe in the
            # whitespace-delimited transaction map.
            return op_type, parts[1:]
        elif op_type == "rclone":
            # rclone operations have format: "rclone mounted /source /destination"
            if len(parts) >= 2 and parts[1] == "mounted":
                return "rclone mounted", parts[2:]
            return op_type, parts[1:]
        elif op_type == "chsh":
            # Shell change: "chsh /bin/zsh"
            return op_type, parts[1:]
        elif op_type == "swapfile":
            # Swapfile operations: "swapfile btrfs /path/to/swapfile" or "swapfile regular /path/to/swapfile"
            return op_type, parts[1:]
        elif op_type == "exec":
            # Executed installer operations: "exec command [args ...]"
            return op_type, parts[1:]
        elif op_type == "warn":
            # Warning: "WARN: message text" -> keep all parts as operands
            return op_type, parts[1:]
        elif op_type in {"created", "edited", "removed", "tmpdir_noram"}:
            # Filesystem records contain one complete path, including spaces.
            return op_type, [op_line.split(None, 1)[1]]
        elif op_type == "called":
            # Script display names may contain spaces.
            return op_type, [" ".join(parts[1:])]
        elif op_type == "git-release":
            # Informational release metadata: app_id, version, repository URL.
            return op_type, parts[1:]
        else:
            # Most operations: "type operand" (e.g., "edited /etc/config")
            return op_type, [parts[1]]

    return op_type, []


def _reverse_package_install(packages, package_manager, excluded_containers=()):
    """Reverse a package installation by removing it(s).

    Args:
        packages: list of package names or single package name string
        package_manager: detected package manager
        excluded_containers: containers the same reversal will remove

    Returns:
        list of shell commands to reverse the package installation
    """
    if not package_manager:
        return []

    # Normalize to list
    if isinstance(packages, str):
        packages = [packages]

    if not packages:
        return []

    # Keep container runtimes that other containers still rely on.
    packages = filter_removable_packages(packages, excluded_containers)
    if not packages:
        return []

    # Use pkg_remove library function to handle distro-specific removal
    pkg_args = " ".join(packages)
    return [f"pkg_remove {pkg_args}"]


def _reverse_package_removal(packages, package_manager):
    """Reverse a package removal by reinstalling it(s).

    Args:
        packages: list of package names or single package name string
        package_manager: detected package manager

    Returns:
        list of shell commands to reverse the package removal
    """
    if not package_manager:
        return []

    # Normalize to list
    if isinstance(packages, str):
        packages = [packages]

    if not packages:
        return []

    # Use pkg_install library function to handle distro-specific reinstallation
    pkg_args = " ".join(packages)
    return [f"pkg_install {pkg_args}"]


def _flatpak_remove_command(app_id):
    """Compose the scoped flatpak-uninstall command shared by the reversers."""
    app_id = shlex.quote(app_id)
    return (
        f"if flatpak info --user {app_id} >/dev/null 2>&1; then "
        f"flatpak uninstall --user --noninteractive {app_id}; "
        f"elif flatpak info --system {app_id} >/dev/null 2>&1; then "
        f"sudo_rq && sudo_ flatpak uninstall --system --noninteractive {app_id}; "
        f"fi"
    )


def _reverse_package_fromfile(file_paths, excluded_containers=()):
    """Reverse a package-from-file installation by removing it(s).

    Attempts to extract package name from file path and remove it.
    For .deb files, extracts name before first underscore.
    For .pkg.tar.zst files, similar approach.
    For .flatpak bundles, extracts the app ID from the bundle's own ref
    metadata (architecture_files.flatpak_bundle_ref).

    Args:
        file_paths: list of file paths or single file path string

    Returns:
        list of shell commands to reverse the package installation
    """
    # Normalize to list
    if isinstance(file_paths, str):
        file_paths = [file_paths]

    if not file_paths:
        return []

    packages_to_remove = []
    flatpak_app_ids = []

    for file_path in file_paths:
        basename = os.path.basename(file_path)

        # Handle flatpak bundles specially
        if basename.endswith('.flatpak'):
            # The bundle's own ref metadata names the app ID
            # ("app/<id>/<arch>/<branch>"); flatpak's CLI cannot report it
            # for a bundle file, so parse the file directly. A missing or
            # unreadable file (e.g. a cleaned tmpdir) keeps the silent skip
            # the old flatpak-info path had.
            try:
                flatpak_app_ids.append(flatpak_bundle_ref(file_path).split("/")[1])
            except Exception:
                pass
            continue

        # Extract package name from filename for other package types
        if basename.endswith('.deb'):
            # For deb files: package_1.0-1_amd64.deb -> package
            pkg_name = basename.split('_')[0]
            packages_to_remove.append(pkg_name)
        elif basename.endswith('.pkg.tar.zst') or basename.endswith('.pkg.tar.xz'):
            # For arch packages: package-1.0-1-x86_64.pkg.tar.zst -> package
            pkg_name = basename.split('-')[0]
            packages_to_remove.append(pkg_name)
        elif basename.endswith('.rpm'):
            # For rpm files: package-1.0-1.fc35.x86_64.rpm -> package
            pkg_name = basename.replace('.rpm', '').rsplit('-', 2)[0]
            packages_to_remove.append(pkg_name)

    # Build reversal commands
    reversal_commands = []

    if packages_to_remove:
        packages_to_remove = filter_removable_packages(
            packages_to_remove, excluded_containers
        )
    if packages_to_remove:
        # Use pkg_remove library function to safely remove the packages
        pkg_args = " ".join(packages_to_remove)
        reversal_commands.append(f"pkg_remove {pkg_args}")

    if flatpak_app_ids:
        for app_id in flatpak_app_ids:
            reversal_commands.append(_flatpak_remove_command(app_id))

    return reversal_commands


def _reverse_make_installation(operands):
    """Reacquire a make source and run the matching uninstall flow."""
    if isinstance(operands, str):
        operands = [operands]
    if not operands:
        return []

    source = operands[0]
    if not source:
        return []

    command = None
    if len(operands) >= 2 and operands[1].startswith("cmd64:"):
        try:
            command = base64.b64decode(operands[1][6:], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return []

    result = "pkg_make"
    if command is not None:
        result += f" --command {shlex.quote(command)}"
    result += f" --uninstall {shlex.quote(source)}"
    return [result]


def _reverse_file_deletion(file_path):
    """Reverse file deletion by removing the created file.

    Attempts removal without sudo first. If permission is denied,
    calls sudo_rq and retries with root access.
    """
    target = shlex.quote(file_path)
    return (
        f"rm -rf -- {target} 2>/dev/null || "
        f"{{ sudo_rq && sudo_ rm -rf -- {target} 2>/dev/null; }} || true"
    )


def _reverse_file_restoration(file_path):
    """Restore the complete recorded path without shell interpretation."""
    backup_path = f"{file_path}.bak"
    if not os.path.exists(backup_path):
        return None
    target, backup = shlex.quote(file_path), shlex.quote(backup_path)
    return (
        f"{{ rm -rf -- {target} && mv -- {backup} {target}; }} 2>/dev/null || "
        f"{{ sudo_rq && sudo_ rm -rf -- {target} && sudo_ mv -- {backup} {target}; }} || true"
    )

def _reverse_flatpak_removal(app_ids):
    """Reverse Flatpak installation(s) by removing them from their installed scope.

    Scoped records (``flatpak --user <ids>`` / ``flatpak --system <ids>``,
    written by the shared package library) reverse inside their recorded scope;
    unscoped records keep the historical user-then-system probe. Malformed
    operands refuse instead of guessing.
    """
    if isinstance(app_ids, str):
        app_ids = [app_ids]

    if not app_ids:
        return []

    scope = None
    if app_ids[0] in ("--user", "--system"):
        scope, app_ids = app_ids[0], app_ids[1:]
    if any(app_id.startswith("-") for app_id in app_ids):
        return ["false # Invalid Flatpak rollback operand"]

    commands = []

    for app_id in app_ids:
        if scope is not None:
            quoted = shlex.quote(app_id)
            prefix = "sudo_rq && sudo_ " if scope == "--system" else ""
            commands.append(
                f"if flatpak info {scope} {quoted} >/dev/null 2>&1; then "
                f"{prefix}flatpak uninstall {scope} --noninteractive {quoted}; fi"
            )
            continue
        commands.append(_flatpak_remove_command(app_id))

    return commands


def _reverse_snap_removal(packages):
    """Reverse Snap installation(s) by removing packages that are still installed."""
    if isinstance(packages, str):
        packages = [packages]

    if not packages:
        return []

    commands = []
    for package in packages:
        package = shlex.quote(package)
        commands.append(
            f"if command -v snap >/dev/null 2>&1 && "
            f"snap list {package} >/dev/null 2>&1; then "
            f"sudo_rq && sudo snap remove {package}; "
            f"fi"
        )

    return commands

def _reverse_appimage_removal(appimage_files):
    """Reverse appimage installation(s) by removing it/them.

    Args:
        appimage_files: list of appimage filenames or single filename string

    Returns:
        list of shell commands to reverse the appimage installation
    """
    # Normalize to list
    if isinstance(appimage_files, str):
        appimage_files = [appimage_files]

    if not appimage_files:
        return []

    # A recorded "appimage rm <name>" is itself a removal, not an install, so it
    # has nothing to reverse (reinstalling would need the original download).
    # _parse_operation yields ["rm", <name>] for such records.
    if appimage_files and appimage_files[0] == "rm":
        return []

    # Only bare filenames are safe to hand to pkg_appimage_rm; drop operands
    # that are option-like or path-like rather than emitting a broken command.
    names = []
    for name in appimage_files:
        name = str(name).strip()
        if not name or name.startswith("-") or "/" in name:
            continue
        names.append(name)

    if not names:
        return ["false # No valid AppImage filename to remove"]

    # Use pkg_appimage_rm library function to handle appimage removal.
    # Quote each operand so unusual-but-legal filenames cannot break the script.
    appimage_args = " ".join(shlex.quote(name) for name in names)
    return [f"pkg_appimage_rm {appimage_args}"]


def _reverse_tarball_installation(app_names):
    """Reverse tarball installation(s) by removing their application directories."""
    if isinstance(app_names, str):
        app_names = [app_names]

    if not app_names:
        return []

    apps_dir = os.path.expanduser("~/.local/linuxtoys/apps")
    commands = []

    for app_name in app_names:
        # Transactions produced by pkg_tarball contain a directory basename, not a path.
        # Refuse anything that could escape the dedicated applications directory.
        if (
            not app_name
            or app_name in (".", "..")
            or os.path.basename(app_name) != app_name
            or "/" in app_name
            or "\\" in app_name
        ):
            continue

        target = os.path.join(apps_dir, app_name)
        commands.append(f"rm -rf -- {shlex.quote(target)}")

    return commands


def _reverse_npm_installation(packages):
    """Reverse npm package installation(s) by removing them globally.

    Args:
        packages: list of package names or single package name string

    Returns:
        list of shell commands to reverse the npm package installation
    """
    # Normalize to list
    if isinstance(packages, str):
        packages = [packages]

    if not packages:
        return []

    commands = []
    for package in packages:
        # Uninstall globally using npm uninstall -g
        cmd = f"npm uninstall -g {package} 2>/dev/null || true"
        commands.append(cmd)

    return commands


def _reverse_bun_installation(packages):
    """Reverse bun package installation(s) by removing them globally.

    Args:
        packages: list of package names or single package name string

    Returns:
        list of shell commands to reverse the bun package installation
    """
    # Normalize to list
    if isinstance(packages, str):
        packages = [packages]

    if not packages:
        return []

    commands = []
    for package in packages:
        # Uninstall globally using bun remove -g
        cmd = f"bun remove -g {package} 2>/dev/null || true"
        commands.append(cmd)

    return commands


def _reverse_distrobox_fs(operands):
    """Reverse a filesystem operation performed inside a Distrobox container."""
    if len(operands) < 3:
        return []

    action, container64, path64 = operands[:3]

    try:
        container = base64.b64decode(container64, validate=True).decode("utf-8")
        path = base64.b64decode(path64, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return []

    if not container or not path:
        return []

    container_q = shlex.quote(container)
    path_q = shlex.quote(path)
    backup_q = shlex.quote(path + ".bak")

    if action == "created":
        return [
            f"distrobox enter {container_q} -- rm -rf -- {path_q} 2>/dev/null || "
            f"distrobox enter {container_q} -- sudo rm -rf -- {path_q}"
        ]

    if action in ("edited", "removed"):
        return [
            f"{{ distrobox enter {container_q} -- rm -rf -- {path_q} 2>/dev/null && "
            f"distrobox enter {container_q} -- mv -- {backup_q} {path_q} 2>/dev/null; }} || "
            f"{{ distrobox enter {container_q} -- sudo rm -rf -- {path_q} && "
            f"distrobox enter {container_q} -- sudo mv -- {backup_q} {path_q}; }}"
        ]

    return []


def _reverse_distrobox_creation(container_names):
    """Reverse distrobox container creation(s) by removing it/them.

    Args:
        container_names: list of container names or single container name string

    Returns:
        list of shell commands to reverse the distrobox creation
    """
    # Normalize to list
    if isinstance(container_names, str):
        container_names = [container_names]

    if not container_names:
        return []

    commands = []
    for container_name in container_names:
        # Remove the distrobox container
        cmd = f"distrobox rm --force {container_name} 2>/dev/null || true"
        commands.append(cmd)

    return commands


def _reverse_rclone_mount(mount_paths):
    """Reverse rclone mountpoint creation(s) by unmounting it/them.

    Args:
        mount_paths: list of mount destination paths or single path string

    Returns:
        list of shell commands to reverse the rclone mounting
    """
    # For rclone mounted operations, the operands are [source, destination]
    # We only need to unmount the destination
    # Normalize to list (could be single path or paired source/dest)
    if isinstance(mount_paths, str):
        mount_paths = [mount_paths]

    if not mount_paths:
        return []

    commands = []
    # If we have an even number of paths, they're pairs (source, dest)
    # If odd, assume the last one is the destination
    if len(mount_paths) % 2 == 0:
        # Even: process pairs, unmount every second element (destination)
        for i in range(1, len(mount_paths), 2):
            destination = mount_paths[i]
            # Try fusermount first (modern FUSE), then umount fallback
            cmd = f"fusermount -u {destination} 2>/dev/null || sudo umount {destination} 2>/dev/null || true"
            commands.append(cmd)
    else:
        # Odd: assume single destination or unpaired paths
        for path in mount_paths:
            cmd = f"fusermount -u {path} 2>/dev/null || sudo umount {path} 2>/dev/null || true"
            commands.append(cmd)

    return commands


def _reverse_systemd_operation(service, action):
    """Reverse system services, tolerating units already removed by package cleanup."""
    reversals = {
        "enabled": "disable", "disabled": "enable",
        "started": "stop", "stopped": "start",
    }
    if action not in reversals:
        return None
    unit = shlex.quote(service)
    return (
        f"if systemctl cat {unit} >/dev/null 2>&1; then "
        f"sudo systemctl {reversals[action]} {unit}; "
        "fi"
    )


def _reverse_systemd_usermode_operation(service, action):
    """Reverse user services, tolerating units already removed."""
    reversals = {
        "enabled": "disable", "disabled": "enable",
        "started": "stop", "stopped": "start",
    }
    if action not in reversals:
        return None
    unit = shlex.quote(service)
    return (
        f"if systemctl --user cat {unit} >/dev/null 2>&1; then "
        f"systemctl --user {reversals[action]} {unit}; "
        "fi"
    )


def _reverse_bootloader_update():
    """
    Reverse a bootloader update by triggering another bootloader update.

    Bootloader updates are idempotent, so re-running the update ensures
    consistency and reverses any partial or corrupted state.
    Uses the bootloader_upd function from linuxtoys.lib for proper distro handling.
    """
    return "bootloader_upd"


def _reverse_initramfs_update():
    """
    Reverse an initramfs update by triggering another initramfs update.

    Initramfs updates are idempotent, so re-running the update ensures
    consistency and reverses any partial or corrupted state.
    Uses the initramfs_upd function from linuxtoys.lib for proper distro handling.
    """
    return "initramfs_upd"


def _reverse_shell_change(shell_path):
    """Reverse a shell change by reverting to bash.

    Args:
        shell_path: the shell that was changed to (ignored, always revert to bash)

    Returns:
        list containing a single shell_change command to revert to bash
    """
    # Always revert to /bin/bash, the standard default shell
    return ["shell_change /bin/bash"]


def _reverse_kargs_update(karg):
    """
    Reverse a kernel argument update by deleting the appended karg.

    Uses rpm-ostree kargs --delete to remove the previously appended kernel argument.
    """
    if not karg:
        return None

    return f"sudo rpm-ostree kargs --delete=\"{karg}\" || true"


def _reverse_grubbyargs_update(karg):
    """
    Reverse a grubby kernel argument update by removing the appended karg.

    Uses grubby --remove-args to remove the previously appended kernel argument.
    """
    if not karg:
        return None

    return f"sudo grubby --remove-args=\"{karg}\" --update-kernel ALL || true"


def _reverse_kernelstubargs_update(karg):
    """
    Reverse a kernelstub kernel argument update by removing it.

    Uses kernelstub --delete-options to remove the previously added argument;
    the regeneration of the boot entries from its configuration happens in the
    same run.
    """
    if not karg:
        return None

    return f"sudo kernelstub --delete-options \"{karg}\" || true"


def _reverse_swapfile_creation(swapfile_type, swapfile_path):
    """
    Reverse swapfile creation by disabling and removing the swapfile.

    Handles both btrfs and regular swapfile types by:
    1. Disabling the swapfile with swapoff
    2. Removing the swapfile entry from /etc/fstab
    3. Deleting the swapfile
    4. For btrfs swapfiles, updating initramfs to ensure proper kernel configuration

    Args:
        swapfile_type: "btrfs" or "regular" indicating the swapfile type
        swapfile_path: path to the swapfile to remove

    Returns:
        list of shell commands to reverse the swapfile creation
    """
    if not swapfile_path:
        return []

    commands = []

    # Disable the swapfile
    commands.append(f"sudo swapoff {swapfile_path} 2>/dev/null || true")

    # Remove the swapfile entry from fstab (escape special characters in path)
    escaped_path = swapfile_path.replace("/", "\\/")
    commands.append(f'sudo sed -i "\\|{escaped_path}|d" /etc/fstab || true')

    # Remove the swapfile itself
    commands.append(f"sudo rm -f {swapfile_path} || true")

    # For btrfs swapfiles, update initramfs since kernel parameters may have been set
    if swapfile_type and swapfile_type.lower() == "btrfs":
        commands.append("initramfs_upd")

    return commands


def _reverse_exec_operation(command_parts):
    """Reverse supported installer commands recorded as ``exec ...`` operations."""
    if not command_parts:
        return []

    # AMD's packaged installer provides its own complete uninstall operation.
    if command_parts[0] == "amdgpu-install":
        return ["sudo amdgpu-install --uninstall"]

    return []


def _reverse_operation(op_line, package_manager, excluded_containers=()):
    """
    Generate shell command(s) to reverse a single operation.

    Returns a list of command strings or empty list if unable to reverse.
    """
    op_type, operands = _parse_operation(op_line)

    # WARN entries are informational only - no reversal action needed
    if op_type in ("warn", "git-release", "manifest-export"):
        # Informational registry entries are deliberately non-reversible.
        return []

    elif op_type == "pkg install" and operands:
        # Reverse package installation by removing
        return _reverse_package_install(
            operands, package_manager, excluded_containers
        )

    elif op_type == "nix install" and operands:
        # Nix packages are declarative: remove the attribute from every
        # LinuxToys-managed module and rebuild the affected profile.
        return [
            'source "$SCRIPT_DIR/libs/nixsys.bash"',
            "nix_remove_packages "
            + " ".join(shlex.quote(operand) for operand in operands[:1]),
        ]

    elif op_type == "nix flake install" and operands:
        # Imported flakes are declarative too. The encoded state id names
        # exactly one import, so only that flake's generated module code is
        # removed while other imports stay applied.
        return [
            'source "$SCRIPT_DIR/libs/nixsys.bash"',
            "nix_remove_flakes " + shlex.quote(operands[-1]),
        ]

    elif op_type == "pkg rm" and operands:
        # Reverse package removal by reinstalling
        return _reverse_package_removal(operands, package_manager)

    elif op_type == "pkg file" and operands:
        # Reverse package-from-file installation by removing
        return _reverse_package_fromfile(operands, excluded_containers)

    elif op_type == "pkg make" and operands:
        return _reverse_make_installation(operands)

    elif op_type == "flatpak" and operands:
        return _reverse_flatpak_removal(operands)

    elif op_type == "homebrew" and operands:
        return ['source "$SCRIPT_DIR/libs/packages.bash"',
                "pkg_brew_remove " + " ".join(shlex.quote(name) for name in operands)]

    elif op_type == "homebrew-manager" and operands:
        try:
            prefix = base64.b64decode(operands[0], validate=True).decode("utf-8")
        except (ValueError, UnicodeError):
            return ["false # Invalid Homebrew installation prefix"]
        return ['source "$SCRIPT_DIR/libs/packages.bash"',
                "_brew_uninstall_manager " + shlex.quote(prefix)]

    elif op_type == "snap" and operands:
        return _reverse_snap_removal(operands)

    elif op_type == "override" and operands:
        return _reverse_flatpak_override(operands)

    elif op_type == "appimage" and operands:
        return _reverse_appimage_removal(operands)

    elif op_type == "tarball" and operands:
        return _reverse_tarball_installation(operands)

    elif op_type == "npm" and operands:
        return _reverse_npm_installation(operands)

    elif op_type == "bun" and operands:
        return _reverse_bun_installation(operands)

    elif op_type == "distrobox" and operands:
        # Reverse distrobox container creation by removing
        return _reverse_distrobox_creation(operands)

    elif op_type == "distrobox-fs" and operands:
        # Reverse filesystem changes made inside an existing Distrobox container.
        return _reverse_distrobox_fs(operands)

    elif op_type == "rclone mounted" and operands:
        # Reverse rclone mountpoint creation by unmounting
        return _reverse_rclone_mount(operands)

    elif op_type == "chsh" and operands:
        # Reverse shell change by reverting to bash
        return _reverse_shell_change(operands[0])

    elif op_type == "exec" and operands:
        # Reverse specially supported external installer operations.
        return _reverse_exec_operation(operands)

    elif op_type == "swapfile" and len(operands) >= 2:
        # Reverse swapfile creation: format is "swapfile type path"
        # operands[0] = type ("btrfs" or "regular")
        # operands[1] = path to the swapfile
        return _reverse_swapfile_creation(operands[0], operands[1])

    elif op_type == "created" and operands:
        # Reverse created files by deleting them
        return [_reverse_file_deletion(operands[0])]

    elif op_type in ("edited", "removed") and operands:
        # Reverse edited/removed files by restoring from .bak backup
        # File operations typically have one file per operation
        cmd = _reverse_file_restoration(operands[0])
        return [cmd] if cmd else []

    elif op_type == "sysd" and len(operands) >= 2:
        # Check if this is a usermode operation
        if operands[0] == "usermode" and len(operands) >= 3:
            # Format: "sysd usermode action service"
            action, service = operands[1], operands[2]
            cmd = _reverse_systemd_usermode_operation(service, action)
            return [cmd] if cmd else []
        else:
            # Format: "sysd action service" (system-level)
            action, service = operands[0], operands[1]
            cmd = _reverse_systemd_operation(service, action)
            return [cmd] if cmd else []

    elif op_type == "updated" and "bootloader" in op_line:
        # Bootloader updates need to be re-run to ensure consistency
        cmd = _reverse_bootloader_update()
        return [cmd] if cmd else []

    elif op_type == "updated" and "initramfs" in op_line:
        # Initramfs updates need to be re-run to ensure consistency
        cmd = _reverse_initramfs_update()
        return [cmd] if cmd else []

    elif op_type == "updated" and "kernelstub" in op_line:
        # kernelstub kargs format: "updated kernelstub kargs kernel-argument"
        # Check before the generic kargs branch: the line also contains "kargs".
        parts = op_line.split(None, 3)  # ["updated", "kernelstub", "kargs", "kernel-argument"]
        if len(parts) >= 4:
            cmd = _reverse_kernelstubargs_update(parts[3])
            return [cmd] if cmd else []
        return []

    elif op_type == "updated" and "kargs" in op_line:
        # Check if this is grubby kargs or rpm-ostree kargs
        # grubby kargs format: "updated grubby kargs kernel-argument"
        # rpm-ostree kargs format: "updated kargs kernel-argument"

        if "grubby" in op_line:
            # Extract the kargs value from "updated grubby kargs kernel-argument"
            parts = op_line.split(None, 3)  # ["updated", "grubby", "kargs", "kernel-argument"]
            if len(parts) >= 4:
                karg = parts[3]
                cmd = _reverse_grubbyargs_update(karg)
                return [cmd] if cmd else []
        else:
            # Extract the kargs value from "updated kargs kernel-argument"
            parts = op_line.split(None, 2)  # ["updated", "kargs", "kernel-argument"]
            if len(parts) >= 3:
                karg = parts[2]
                cmd = _reverse_kargs_update(karg)
                return [cmd] if cmd else []
        return []

    return []


def _revert_script_preamble(reverse_commands):
    """Shared shell preamble for revert scripts.

    Environment, library sourcing and the sudo pre-authorization that keeps
    privileged package operations from racing the terminal lock.
    """
    script_dir = os.environ.get('SCRIPT_DIR', os.path.dirname(os.path.dirname(__file__)))

    lines = [
        "#!/usr/bin/env bash",
        "# architectures: x86_64, aarch64",
        "set -eo pipefail",
        f'SCRIPT_DIR="{script_dir}"',
        'source "$SCRIPT_DIR/libs/linuxtoys.bash"',
        'source "$SCRIPT_DIR/libs/helpers.bash"',
    ]

    # Pre-authorize privileged package operations before the terminal can be locked.
    # Keep the existing direct-sudo detection for other unconditional reversals.
    # Nix reversals are deliberately not pre-authorized: nix_remove_packages
    # writes the user module and rebuilds it as the user, and escalates only
    # when the affected scope really needs root (system module/rebuild). Asking
    # for root up front made every Home Manager removal depend on the
    # privilege prompt, which the hidden AppStream PTY cannot service on some
    # hosts even though nothing privileged was going to run.
    needs_sudo = any(
        cmd.strip().startswith(("sudo ", "pkg_remove ", "pkg_install "))
        for cmd in reverse_commands
    )

    if needs_sudo:
        lines.append("")
        lines.append("# Request sudo authorization")
        lines.append("sudo_rq")

    return lines


def _registry_cleanup_heredoc(remove_names):
    """Lines of the embedded python that drops reverted registry entries.

    Rebuilt entries are matched by exact stored transaction name so legacy
    glued writes (missing trailing newlines) cannot shift the entry bounds,
    and removals stay stable under concurrent registry writes.
    """
    lines = [
        "",
        "# Remove reverted transactions from action registry",
        "python3 - <<'PY'",
        "import os",
        "import re",
        f"reg = {os.path.join(get_linuxtoys_cache_dir(), 'registry')!r}",
        f"remove_names = {repr(tuple(sorted(remove_names)))}",
        "",
        "if remove_names and os.path.exists(reg):",
        "    with open(reg, 'r') as f:",
        "        content = f.read()",
        "",
        "    # Rebuild entries from header matches so legacy glued writes",
        "    # (missing trailing newlines) cannot shift the entry bounds.",
        "    pattern = re.compile(r'\\[\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}[^\\]]*\\] Script: ')",
        "    matches = list(pattern.finditer(content))",
        "    kept_entries = []",
        "    for index, match in enumerate(matches):",
        "        start = match.start()",
        "        end = matches[index + 1].start() if index + 1 < len(matches) else len(content)",
        "        text = content[start:end].strip()",
        "        if text.endswith('---'):",
        "            text = text[:-3].rstrip()",
        "        if not text:",
        "            continue",
        "        # Drop by exact transaction name: every execution per name is the",
        "        # one context (removals and reinstalls replace each other), and",
        "        # names are stable under concurrent index shifts.",
        "        name = text[len(match.group(0)):].split('\\n', 1)[0].strip()",
        "        if name in remove_names:",
        "            continue",
        "        kept_entries.append(text)",
        "",
        "    if kept_entries:",
        "        cleaned_content = '\\n---\\n\\n'.join(kept_entries) + '\\n---\\n\\n'",
        "        with open(reg, 'w') as f:",
        "            f.write(cleaned_content)",
        "    else:",
        "        os.remove(reg)",
        "PY",
    ]
    return lines


def _write_revert_script(lines, prefix):
    """Write a temporary revert script (mode 0700); returns its path or None."""
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", prefix=prefix, suffix=".sh", delete=False
        ) as temp_script:
            temp_script.write("\n".join(lines) + "\n")
            temp_path = temp_script.name
    except Exception:
        return None

    os.chmod(temp_path, 0o700)
    return temp_path


_NIX_REVERSE_PREFIXES = ("nix_remove_packages ", "nix_remove_flakes ")


def _nix_git_home_for(reverse_commands):
    """Return the Nix history root when a reversal writes Nix modules.

    The generated apply scripts already pin LINUXTOYS_NIX_GIT_HOME so a
    sanitized terminal environment cannot split the history. Reversals that
    call ``nix_remove_packages``/``nix_remove_flakes`` write the same managed
    files and must use the same history root.
    """
    if not any(
        command.strip().startswith(_NIX_REVERSE_PREFIXES)
        for command in reverse_commands
    ):
        return ""
    try:
        from . import nix_git

        return os.fspath(nix_git.STATE_ROOT)
    except Exception:
        return ""


def _revert_entry(script_info, translations, *, action_key, action_default,
                  desc_key, desc_default, registry_prefix, temp_path,
                  nix_git_home=""):
    """Assemble the shared script_info-like return shape for revert entries."""
    script_name_display = script_info.get("name", "Script")
    name = (
        translations.get(action_key, action_default)
        if translations
        else action_default
    ).format(name=script_name_display)

    # Stable, untranslated registry identity so revert entries stay
    # pattern-matchable (expiry pruning) in every language; the localized
    # action name is presentation-only (see get_display_name).
    registry_identity = str(
        script_info.get("registry_name") or script_name_display
    ).strip()

    entry = {
        "icon": script_info.get("icon", "application-x-executable"),
        "name": name,
        "registry_name": f"{registry_prefix}: {registry_identity}",
        "description": (
            translations.get(desc_key, desc_default)
            if translations
            else desc_default
        ),
        "repo": script_info.get("repo", ""),
        "path": temp_path,
        "is_script": True,
        "cleanup_path": temp_path,
    }
    if nix_git_home:
        entry["nix_git_home"] = nix_git_home
    return entry


def build_uninstall_script_entry(script_info, translations=None):
    """
    Build a temporary uninstall script for a given LinuxToys script.

    Reads the last execution record from the registry and generates
    reverse operations to undo the changes.

    Returns a script_info-like dict or None when no removable components were found.
    """
    script_name = script_info.get("name")
    if not script_name:
        return None

    # Localized feature names are presentation-only. Their parser metadata carries
    # a stable registry_name (the internal script ID), while ordinary applications
    # continue using their pretty name as the registry identity.
    registry_name = script_info.get("registry_name", script_name)

    registry_entries = _load_registry_entries()

    parent_index, parent_entry = _find_registry_execution(
        registry_entries,
        registry_name,
    )

    # Backward compatibility for transactions written before stable localized IDs
    # were introduced. This keeps same-language existing entries removable.
    if parent_entry is None and registry_name != script_name:
        parent_index, parent_entry = _find_registry_execution(
            registry_entries,
            script_name,
        )

    if parent_entry is None or not parent_entry["operations"]:
        return None

    package_manager = _detect_package_manager()

    excluded_containers = _collect_planned_container_removals(
        parent_entry["operations"], registry_entries, parent_index
    )
    reverse_commands, child_indices = _build_reverse_commands(
        parent_entry["operations"],
        package_manager,
        registry_entries,
        parent_index,
        excluded_containers,
    )
    if not reverse_commands:
        return None

    # Match reverted transactions by their exact stored name. Registry entries
    # keep only the newest execution per name, so name equality identifies the
    # same transactions the old index arithmetic selected while staying immune
    # to registry writes (other runs, prunes) that shift entry indices between
    # script generation and execution.
    reverted_registry_names = {str(parent_entry["name"]).strip()}
    for child_index in child_indices:
        if 0 <= child_index < len(registry_entries):
            reverted_registry_names.add(
                str(registry_entries[child_index]["name"]).strip()
            )
    reverted_names_repr = repr(tuple(sorted(reverted_registry_names)))

    lines = _revert_script_preamble(reverse_commands)
    lines.append("")
    lines.append("# Reverse operations (in reverse order, most recent first)")
    lines.extend(reverse_commands)
    lines.append("")
    lines.extend(_registry_cleanup_heredoc(reverted_registry_names))
    lines.append("")
    lines.append('echo "Removal completed."')

    temp_path = _write_revert_script(lines, "linuxtoys-uninstall-")
    if temp_path is None:
        return None

    # Prepare return entry
    return _revert_entry(
        script_info,
        translations,
        action_key="remove_action_name",
        action_default="Remove {name}",
        desc_key="remove_action_desc",
        desc_default=(
            "Automatically removes components installed by this script using "
            "the registry."
        ),
        registry_prefix="Remove",
        temp_path=temp_path,
        nix_git_home=_nix_git_home_for(reverse_commands),
    )


def build_auto_revert_script_entry(script_info, transmap_path, translations=None):
    """
    Build a temporary auto-revert script for a script that exited with an error.

    Reads the transmap file created during script execution and generates
    reverse operations to undo the changes made before the error occurred.

    Returns a script_info-like dict or None when no reversible operations were found.
    """
    if not os.path.exists(transmap_path):
        return None

    # Load operations from the transmap file
    operations = _load_from_transmap(transmap_path)

    if not operations:
        # No operations found in transmap
        return None

    package_manager = _detect_package_manager()
    registry_entries = _load_registry_entries()

    excluded_containers = _collect_planned_container_removals(
        operations, registry_entries, len(registry_entries)
    )
    reverse_commands, child_indices = _build_reverse_commands(
        operations,
        package_manager,
        registry_entries,
        len(registry_entries),
        excluded_containers,
    )

    if not reverse_commands:
        return None

    # Match reverted child transactions by their exact stored name —
    # same rationale as build_uninstall_script_entry: names are stable
    # where index arithmetic is not, and each name keeps only its newest
    # execution in the registry.
    reverted_registry_names = set()
    for child_index in child_indices:
        if 0 <= child_index < len(registry_entries):
            reverted_registry_names.add(str(registry_entries[child_index]["name"]).strip())

    lines = _revert_script_preamble(reverse_commands)
    lines.append("")
    lines.append("# Reverse operations from failed script execution (in reverse order)")
    lines.extend(reverse_commands)
    lines.extend(_registry_cleanup_heredoc(reverted_registry_names))
    lines.append("")
    lines.append('echo "Automatic reversion completed."')

    temp_path = _write_revert_script(lines, "linuxtoys-auto-revert-")
    if temp_path is None:
        return None

    # Prepare return entry
    return _revert_entry(
        script_info,
        translations,
        action_key="auto_revert_action_name",
        action_default="Auto-revert {name}",
        desc_key="auto_revert_action_desc",
        desc_default=(
            "Automatically reverts components installed by this script "
            "before it failed."
        ),
        registry_prefix="Auto-revert",
        temp_path=temp_path,
        nix_git_home=_nix_git_home_for(reverse_commands),
    )

def _build_reverse_commands(
    operations,
    package_manager,
    registry_entries,
    before_index,
    excluded_containers=frozenset(),
):
    """
    Generate reversal commands, recursively expanding called-script
    transactions.

    Returns:
        (commands, consumed_registry_indices)
    """
    reverse_commands = []
    consumed = set()

    # Child transactions always precede their parent in the registry.
    cursor = before_index

    for op_line in reversed(operations):
        op_type, operands = _parse_operation(op_line)

        if op_type == "called" and operands:
            child_name = operands[0]

            child_index, child_entry = _find_registry_execution(
                registry_entries,
                child_name,
                cursor,
            )

            if child_entry is None:
                # The child may already have been reverted independently.
                continue

            child_commands, child_consumed = _build_reverse_commands(
                child_entry["operations"],
                package_manager,
                registry_entries,
                child_index,
                excluded_containers,
            )

            reverse_commands.extend(child_commands)
            consumed.add(child_index)
            consumed.update(child_consumed)

            # Anything processed next happened before this child call.
            cursor = child_index
            continue

        cmds = _reverse_operation(
            op_line, package_manager, excluded_containers
        )
        if cmds:
            reverse_commands.extend(cmds)

    return reverse_commands, consumed


def _collect_planned_container_removals(operations, registry_entries, before_index):
    """Names of Distrobox containers that the same reversal will delete."""
    names = set()
    cursor = before_index
    for op_line in reversed(operations):
        op_type, operands = _parse_operation(op_line)
        if op_type == "distrobox" and operands:
            names.add(operands[0])
            continue
        if op_type != "called" or not operands:
            continue
        child_index, child_entry = _find_registry_execution(
            registry_entries, operands[0], cursor
        )
        if child_entry is None:
            continue
        names.update(
            _collect_planned_container_removals(
                child_entry["operations"], registry_entries, child_index
            )
        )
        cursor = child_index
    return names


def _reverse_flatpak_override(operands):
    """Reset Flatpak overrides previously applied by LinuxToys."""

    if len(operands) < 4:
        return []

    scope = operands[0]
    target = operands[3]

    if scope == "user":
        return [
            f"flatpak override --user --reset {shlex.quote(target)}"
        ]

    if scope == "system":
        return [
            f"sudo_rq && sudo_ flatpak override --system --reset {shlex.quote(target)}"
        ]

    return []
