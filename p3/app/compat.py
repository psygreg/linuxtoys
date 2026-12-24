import grp
import os
import pwd
import shutil
import threading


_SCRIPT_FILE_CACHE_LOCK = threading.RLock()
_SCRIPT_FILE_CACHE = {}
_SCRIPT_FILE_PATH_LOCKS = {}
_HOST_COMPAT_CACHE_LOCK = threading.RLock()
_HOST_COMPAT_CACHE = {}

# Transaction map written by the bash core libraries during script runs
# (same literal in p3/libs/linuxtoys.bash). Consumed by registry saving,
# auto-revert and bug reports.
TRANSMAP_PATH = "/tmp/linuxtoys/transmap"


def native_package_family() -> str:
    """Return this host's native package-manager family ("" = unknown).

    One compat-key mapping shared by the installed-state tracker
    (``installed_packages``) and the AUR gate (``aur_cache``). The busy-manager
    preflight (``package_guard``) deliberately mirrors the os-release
    predicates of ``libs/sysinfo.bash`` instead, because it must inspect
    exactly the managers the distribution execution path drives.

    Families: "ostree" (rpm-ostree/ublue immutable), "arch" (pacman, incl.
    CachyOS/Manjaro), "debian" (apt: Debian/Ubuntu/Deepin/Zorin/Pika/TUXEDO),
    "fedora" (dnf), "suse" (zypper).
    """
    keys = set(get_system_compat_keys())
    if keys.intersection({"steamos", "dakota", "gnomeos", "kde-linux"}):
        return ""
    if "ostree" in keys or "ublue" in keys:
        return "ostree"
    if "cachy" in keys or "arch" in keys or "manjaro" in keys:
        return "arch"
    if keys.intersection({"ubuntu", "debian", "pika", "deepin", "zorin", "tuxedo"}):
        return "debian"
    if "fedora" in keys or "rhel" in keys:
        return "fedora"
    if "suse" in keys:
        return "suse"
    return ""


def _script_file_signature(path):
    """Return a cheap signature suitable for invalidating cached script data."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def seed_script_file_cache(records):
    """Seed parsed script data produced by the Rust structural-index pass.

    Compatibility policy stays in Python; this only prevents those checks from
    reopening files whose content and headers Rust has already parsed.
    """
    prepared = []
    for record in records or ():
        if not isinstance(record, dict):
            continue
        path = os.path.realpath(str(record.get("path") or ""))
        signature = record.get("signature")
        if not path or not isinstance(signature, (tuple, list)) or len(signature) != 2:
            continue
        try:
            normalized_signature = (int(signature[0]), int(signature[1]))
        except (TypeError, ValueError):
            continue
        headers = record.get("headers")
        header_lines = record.get("header_lines")
        content = record.get("content")
        if not isinstance(headers, dict) or not isinstance(content, str):
            continue
        prepared.append((
            path,
            normalized_signature,
            {
                "content": content,
                "header_lines": tuple(header_lines or ()),
                "headers": dict(headers),
            },
        ))

    if not prepared:
        return

    with _SCRIPT_FILE_CACHE_LOCK:
        for path, signature, data in prepared:
            _SCRIPT_FILE_CACHE[path] = (signature, data)


def clear_script_file_cache():
    """Discard cached script headers/content and per-path synchronization state."""
    with _SCRIPT_FILE_CACHE_LOCK:
        _SCRIPT_FILE_CACHE.clear()
        _SCRIPT_FILE_PATH_LOCKS.clear()
    with _DEPENDENCY_COMPAT_LOCK:
        _DEPENDENCY_COMPAT_CACHE.clear()


def clear_host_compat_cache():
    """Discard cached host probes used to build compatibility context."""
    with _HOST_COMPAT_CACHE_LOCK:
        _HOST_COMPAT_CACHE.clear()


def _cached_host_value(key, builder):
    """Compute a host property once per process and reuse it safely."""
    with _HOST_COMPAT_CACHE_LOCK:
        if key not in _HOST_COMPAT_CACHE:
            _HOST_COMPAT_CACHE[key] = builder()
        return _HOST_COMPAT_CACHE[key]


def get_script_file_data(script_path):
    """Read and parse a shell script once, allowing unrelated files in parallel.

    A short global lock protects cache/lock dictionaries only. Each physical script
    gets its own lock so concurrent category workers can read different files at the
    same time while callers racing on the same file still coalesce to one read.
    """
    path = os.path.realpath(script_path)
    signature = _script_file_signature(path)
    if signature is None:
        return {"content": "", "header_lines": (), "headers": {}}

    with _SCRIPT_FILE_CACHE_LOCK:
        cached = _SCRIPT_FILE_CACHE.get(path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        path_lock = _SCRIPT_FILE_PATH_LOCKS.setdefault(path, threading.RLock())

    # Serialize only callers targeting this same file. Other script paths can perform
    # their disk reads and header parsing concurrently.
    with path_lock:
        # Another worker may have populated the entry while this caller waited.
        with _SCRIPT_FILE_CACHE_LOCK:
            cached = _SCRIPT_FILE_CACHE.get(path)
            if cached is not None and cached[0] == signature:
                return cached[1]

        try:
            with open(path, "r", encoding="utf-8") as script_file:
                content = script_file.read()
        except (OSError, UnicodeError):
            content = ""

        header_lines = []
        headers = {}
        for line in content.splitlines():
            if not line.startswith("#"):
                break
            header_lines.append(line)
            if line.startswith("# "):
                line_content = line[2:].strip()
                key, separator, value = line_content.partition(":")
                if separator:
                    headers[key.strip().lower()] = value.strip()

        data = {
            "content": content,
            "header_lines": tuple(header_lines),
            "headers": headers,
        }

        with _SCRIPT_FILE_CACHE_LOCK:
            _SCRIPT_FILE_CACHE[path] = (signature, data)
        return data


def _detect_containerized():
    """Perform the actual host container probe without developer overrides."""
    container_env_vars = [
        "container",
        "CONTAINER_ID",
        "DOCKER_CONTAINER",
        "PODMAN_CONTAINER",
    ]

    for var in container_env_vars:
        if os.environ.get(var):
            return True

    for file_path in ("/.dockerenv", "/run/.containerenv"):
        if os.path.exists(file_path):
            return True

    try:
        with open("/proc/1/cgroup", "r") as f:
            cgroup_content = f.read()
        if any(indicator in cgroup_content for indicator in ("docker", "lxc", "containerd", "podman")):
            return True
    except Exception:
        pass

    try:
        if os.system("command -v systemd-detect-virt >/dev/null 2>&1") == 0:
            return os.system("systemd-detect-virt --container >/dev/null 2>&1") == 0
    except Exception:
        pass

    return False


def is_containerized():
    """Return container state, honoring developer simulation and caching host detection."""
    try:
        from .dev_mode import should_simulate_container

        if should_simulate_container():
            return True
    except ImportError:
        pass

    return bool(_cached_host_value("containerized", _detect_containerized))


def get_linuxtoys_cache_dir():
    """Return LinuxToys' cache root, isolated by distro ID inside containers.

    Host executions retain the historical ~/.cache/linuxtoys path. Containerized
    executions use ~/.cache/linuxtoys/<ID>, where ID comes from /etc/os-release.
    """
    base_dir = os.path.expanduser("~/.cache/linuxtoys")
    if not is_containerized():
        return base_dir

    os_id = "container"
    try:
        with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                key, separator, value = raw_line.rstrip().partition("=")
                if separator and key == "ID":
                    candidate = value.strip().strip('"').strip("'").casefold()
                    # Keep the directory a single safe path component.
                    candidate = "".join(
                        char for char in candidate
                        if char.isalnum() or char in ("-", "_", ".")
                    ).strip(".")
                    if candidate:
                        os_id = candidate
                    break
    except OSError:
        pass

    return os.path.join(base_dir, os_id)

def _detect_wsl():
    try:
        with open("/proc/sys/kernel/osrelease", "r", encoding="utf-8") as f:
            if "microsoft" in f.read().lower():
                return True
    except OSError:
        pass

    try:
        with open("/proc/version", "r", encoding="utf-8") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


def is_wsl():
    """Return True when Linux is running under WSL, probing the host once."""
    return bool(_cached_host_value("wsl", _detect_wsl))


def detect_nixos(
    os_release_path: str = "/etc/os-release",
    marker_path: str = "/etc/NIXOS",
    current_system_path: str = "/run/current-system",
) -> bool:
    """Return True when the host is NixOS or a NixOS derivative.

    A booted NixOS system has the activation marker ``/etc/NIXOS`` *and* the
    ``/run/current-system`` profile link. Derivatives that change their
    os-release identity are still caught by that pair; a stray marker on
    another distribution is not enough. The os-release identity then identifies
    a NixOS system even when its runtime tree is not mounted (for example a
    chroot), and ``/etc/nixos/configuration.nix`` is deliberately *not* a host
    marker at all: a plain Nix install elsewhere can carry that file for a
    cross-install or a staged NixOS configuration.
    """
    if os.path.exists(marker_path) and os.path.islink(current_system_path):
        return True

    os_release = {}
    try:
        with open(os_release_path, "r", encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                key, separator, value = raw_line.rstrip().partition("=")
                if separator:
                    os_release[key] = value.strip().strip('"').strip("'").lower()
    except OSError:
        return False

    id_val = os_release.get("ID", "")
    id_like = os_release.get("ID_LIKE", "").split()
    return (
        id_val == "nixos"
        or id_val.startswith("nixos-")
        or "nixos" in id_like
    )


def _detect_nixos():
    return detect_nixos()


def is_nixos():
    """Return True when the host is NixOS or a NixOS derivative."""
    return bool(_cached_host_value("nixos", _detect_nixos))


# OCI image references for GregOS: the base image (`gregos`) and its three
# variants (`gregos-nvidia`, `gregos-nvidia-open`, `gregos-nova`) match by
# exact normalized image name.
GREGOS_IMAGE_REF = "ghcr.io/psygreg/gregos"
GREGOS_IMAGE_REFS = frozenset((
    GREGOS_IMAGE_REF,
    f"{GREGOS_IMAGE_REF}-nvidia",
    f"{GREGOS_IMAGE_REF}-nvidia-open",
    f"{GREGOS_IMAGE_REF}-nova",
))


def _normalize_image_name(image_ref):
    """Reduce an OCI/ostree image reference to its bare ``host/path`` name.

    Strips transport prefixes (``ostree-unverified-registry:``, ``docker://``,
    ...), any ``:tag`` on the final path component, and any ``@sha256:...``
    digest, so ``ghcr.io/psygreg/gregos:latest`` and
    ``ostree-unverified-registry:ghcr.io/psygreg/gregos`` both normalize to
    ``ghcr.io/psygreg/gregos``. Lookalikes such as ``ghcr.io/psygreg/gregos-tweaks``
    or ``ghcr.io/other/gregos`` are preserved and do not match.
    """
    if not image_ref:
        return ""
    core = image_ref.split("://", 1)[-1]
    head, separator, _ = core.partition("/")
    if separator and ":" in head:
        # Drop an opaque transport scheme ahead of the registry host.
        core = core.split(":", 1)[1]
    core = core.split("@", 1)[0]
    # A tag may only appear on the final path component and never contains '/'.
    if ":" in core.rsplit("/", 1)[-1]:
        core = core.rsplit(":", 1)[0]
    return core.strip()


def _detect_booted_image_ref():
    """Return the currently booted rpm-ostree container image reference."""
    import json
    import subprocess

    try:
        result = subprocess.run(
            ["rpm-ostree", "status", "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        data = json.loads(result.stdout)
    except Exception:
        return ""

    for deployment in data.get("deployments", ()) or ():
        if deployment.get("booted"):
            return str(deployment.get("container-image-reference") or "")
    return ""


def get_booted_image_ref():
    """Return the booted container image reference, probed once per process."""
    return str(_cached_host_value("booted_image_ref", _detect_booted_image_ref) or "")


def is_gregos_image(image_ref=None):
    """Return True when an image reference resolves to the GregOS image."""
    if image_ref is None:
        image_ref = get_booted_image_ref()
    return _normalize_image_name(image_ref) in GREGOS_IMAGE_REFS


def is_gregos():
    """Return True when the currently booted image is GregOS or one of its variants."""
    return bool(_cached_host_value("gregos", is_gregos_image))


def self_updates_disabled():
    """Return True when LinuxToys must not self-update on this host.

    GregOS ships LinuxToys inside its own image, so LinuxToys is only meant to
    change when the system image itself is updated. Every other system,
    including other ublue/ostree images, keeps the normal self-update behaviour.
    """
    return bool(_cached_host_value("gregos", is_gregos_image))


def _is_supported_debian_release():
    """
    Check if the host runs a supported Debian release (trixie or newer).

    /etc/debian_version is the source of truth because Debian derivatives
    (Kali, Deepin, etc.) expose their own ID/VERSION_CODENAME instead of
    Debian's. Stable reports a numeric version ('13.7' for trixie), while
    testing/unstable report '<codename>/sid' ('forky/sid') or 'sid'.

    Returns:
        bool: True if the Debian base is trixie or newer, False otherwise
    """
    try:
        with open("/etc/debian_version", "r") as f:
            debian_version = f.read().strip().lower()
    except Exception:
        return False

    # Testing/unstable-style values: 'forky/sid', 'trixie/sid' or 'sid'.
    if debian_version == "sid" or "trixie" in debian_version or "forky" in debian_version:
        return True

    # Stable-style values: numeric '<major>.<minor>' (13.x is trixie).
    major = debian_version.split(".", 1)[0]
    if major.isdigit():
        return int(major) >= 13

    return False


def _is_debian_family(id_val, id_like):
    """Check if the host belongs to the Debian family (excluding Ubuntu-like)."""
    return (
        (id_val in ["debian", "deepin"] or "debian" in id_like)
        and id_val not in ["ubuntu"] and "ubuntu" not in id_like
    )


def is_supported_system():
    """
    Check if the current system is supported by LinuxToys.

    A system is considered supported if it matches at least one of the
    supported OS compatibility keys (debian, ubuntu, cachy, arch, fedora, rhel, suse, ostree, ublue, gregos, nixos).

    In developer mode:
    - If COMPAT is set to simulate a specific system, that system's compatibility is checked
    - If COMPAT is not set (show all scripts), returns True (skip the check)

    Returns:
        bool: True if the system is supported, False otherwise
    """
    # Check if developer mode override is active
    try:
        from .dev_mode import get_dev_compat_override, is_dev_mode_enabled

        if is_dev_mode_enabled() and not get_dev_compat_override():
            # Developer mode without specific system simulation - skip check
            return True
    except ImportError:
        # dev_mode not available, continue with normal behavior
        pass

    # Explicitly block unsupported distributions
    os_release = {}
    try:
        with open("/etc/os-release", "r") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    os_release[k] = v.strip('"')
    except Exception:
        pass

    id_val = os_release.get("ID", "").lower()
    id_like = os_release.get("ID_LIKE", "").lower()

    # Block vanilla OS
    if id_val == "vanilla":
        return False

    # Block unsupported Ubuntu versions (only noble and resolute are supported)
    if id_val == "ubuntu":
        version_codename = os_release.get("VERSION_CODENAME", "").lower()
        if version_codename not in ["noble", "resolute", "stonking", "tenacious"]:
            return False
    elif "ubuntu" in id_like:
        # For Ubuntu-based distros, check UBUNTU_CODENAME for supported versions
        ubuntu_codename = os_release.get("UBUNTU_CODENAME", "").lower()
        if ubuntu_codename not in ["noble", "resolute", "stonking", "tenacious"]:
            return False

    # Block Debian releases older than trixie (bookworm and older), including
    # derivatives that ship an outdated Debian base.
    if _is_debian_family(id_val, id_like) and not _is_supported_debian_release():
        return False

    # Get system compatibility keys
    compat_keys = get_system_compat_keys()

    # Define the set of supported OS compatibility keys
    supported_os_keys = {
        "debian",
        "ubuntu",
        "cachy",
        "arch",
        "steamos",
        "dakota",
        "gnomeos",
        "kde-linux",
        "fedora",
        "rhel",
        "suse",
        "ostree",
        "ublue",
        "gregos",
        "zorin",
        "solus",
        "pika",
        "deepin",
        "manjaro",
        "tuxedo",
        "nixos"
    }

    # Check if any OS compatibility key matches
    return bool(compat_keys & supported_os_keys)


_ESCALATION_GROUPS = ("sudo", "wheel", "admin")
_ESCALATION_COMMANDS = ("sudo", "sudo-rs", "run0-sudo", "pkexec")
_POLKIT_COMMAND_PATHS = ("/usr/bin/pkexec", "/run/wrappers/bin/pkexec")

def _has_escalation_command() -> bool:
    """Return whether a supported privilege backend is installed.

    Polkit hosts commonly keep pkexec outside the process PATH (NixOS uses
    /run/wrappers/bin), so probe the standard locations as well.
    """
    if any(shutil.which(command) for command in _ESCALATION_COMMANDS):
        return True
    return any(
        os.path.isfile(path) and os.access(path, os.X_OK)
        for path in _POLKIT_COMMAND_PATHS
    )


def _account_group_ids(username: str, primary_gid: int) -> set[int]:
    """Group IDs from the account database, which is what sudo matches against."""
    try:
        return set(os.getgrouplist(username, primary_gid))
    except OSError:
        return set(os.getgroups()) | {primary_gid}


def can_escalate_privileges() -> bool:
    """Return True when the current user can use sudo/polkit, or is root.

    sudo asks for a password before it decides whether a user has any rights,
    so `sudo -n` cannot tell an unauthorized user from one who needs a password.
    The check therefore looks at membership in the groups that the default
    sudoers/polkit policies grant (sudo, wheel, admin), without prompting for
    anything.
    """
    if os.geteuid() == 0:
        return True
    if not _has_escalation_command():
        return False
    try:
        account = pwd.getpwuid(os.getuid())
    except KeyError:
        return False
    group_ids = _account_group_ids(account.pw_name, account.pw_gid)
    for group_name in _ESCALATION_GROUPS:
        try:
            if grp.getgrnam(group_name).gr_gid in group_ids:
                return True
        except KeyError:
            continue
    return False


def get_system_compat_keys():
    """
    Get the system compatibility keys.

    In developer mode, this can be overridden to simulate different systems
    or show all scripts regardless of compatibility.

    Returns:
        set: Set of compatibility keys for the current system
               (OS keys: debian, ubuntu, cachy, arch, fedora, rhel, suse, ostree, ublue, gregos, tuxedo, nixos;
              GPU keys: gpu, gpu-amd, gpu-intel, gpu-nvidia;
              Desktop keys: desktop, desktop-gnome, desktop-plasma, desktop-hyprland, desktop-sway, desktop-other;
              Init keys: systemd;
              Session keys: x11, wayland)
    """
    # Check if developer mode override is active
    try:
        from .dev_mode import get_effective_compat_keys, is_dev_mode_enabled

        if is_dev_mode_enabled():
            keys = set(get_effective_compat_keys())
            if keys.intersection({"dakota", "gnomeos", "kde-linux"}):
                keys.difference_update({"arch", "cachy", "manjaro", "debian", "ubuntu",
                                        "fedora", "rhel", "suse", "solus", "ostree", "ublue", "gregos"})
                keys.add("steamos")
            return keys
    except ImportError:
        # dev_mode not available, continue with normal behavior
        pass

    with _HOST_COMPAT_CACHE_LOCK:
        cached_keys = _HOST_COMPAT_CACHE.get("system_compat_keys")
        if cached_keys is not None:
            return set(cached_keys)

    keys = set()
    os_release = {}
    try:
        with open("/etc/os-release", "r") as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    os_release[k] = v.strip('"')
    except Exception:
        pass

    id_val = os_release.get("ID", "").lower()
    id_like = os_release.get("ID_LIKE", "").lower()
    is_rhel_family = (
        id_val in ["rhel", "centos", "almalinux"] or "rhel" in id_like
    )

    if _is_debian_family(id_val, id_like) and _is_supported_debian_release():
        keys.add("debian")
    if id_val in ["ubuntu"]:
        # Only add ubuntu compat key for supported versions (noble, resolute)
        version_codename = os_release.get("VERSION_CODENAME", "").lower()
        if version_codename in ["noble", "resolute", "stonking", "tenacious"]:
            keys.add("ubuntu")
    elif "ubuntu" in id_like:
        # For Ubuntu-based distros, check UBUNTU_CODENAME for supported versions
        ubuntu_codename = os_release.get("UBUNTU_CODENAME", "").lower()
        if ubuntu_codename in ["noble", "resolute", "stonking", "tenacious"]:
            keys.add("ubuntu")
    if id_val in ["zorin"] or "zorin" in id_like:
        keys.add("zorin")
    if id_val in ["pika"]:
        keys.add("pika")
    if id_val in ["deepin"]:
        keys.add("deepin")
    # TUXEDO OS: ID stays 'tuxedo' on both the Ubuntu-based and Debian-based
    # releases; ID_LIKE still supplies ubuntu/debian for base-family checks.
    if id_val in ["tuxedo"]:
        keys.add("tuxedo")
    if id_val in ["biglinux", "bigcommunity", "manjaro"] or "manjaro" in id_like:
        keys.add("manjaro")
    if id_val in ["cachyos"]:
        keys.add("cachy")
    if id_val == "steamos":
        keys.add("steamos")
    if (
        id_val in ["arch", "archlinux", "artix"]
        or "arch" in id_like
        or "archlinux" in id_like
    ) and id_val not in {"cachyos", "steamos"}:
        keys.add("arch")
    if is_rhel_family:
        keys.add("rhel")
    if id_val in ["fedora"] or ("fedora" in id_like and not is_rhel_family):
        keys.add("fedora")
    if id_val in ["suse", "opensuse"] or "suse" in id_like or "opensuse" in id_like:
        keys.add("suse")
    if id_val in ["solus"]:
        keys.add("solus")

    # Check for rpm-ostree immutable distros
    import os

    if os.path.exists("/run/ostree-booted") and os.system("command -v rpm-ostree >/dev/null 2>&1") == 0:
        if id_val in {"bazzite", "bluefin", "aurora"}:
            keys = {"ublue", "ostree"}
        else:
            keys = {"ostree"}

    # GregOS is a custom Bazzite-based image. It keeps its ublue/ostree identity
    # and additionally reports the 'gregos' key so image-specific scripts can
    # target it. The booted container image, not /etc/os-release, is the source
    # of truth: 'gregos' is only added when the booted image is the GregOS image.
    if is_gregos():
        keys.add("gregos")

    # These hosts share SteamOS's installation policy, but have no supported
    # make-build container workaround. Keep their identity as an extra key so
    # repository policy can reject make even when it permits it on SteamOS.
    variant = " ".join(os_release.get(field, "").lower() for field in
                       ("VARIANT_ID", "VARIANT", "NAME", "PRETTY_NAME"))
    restricted_host = None
    if id_val in {"dakota", "bluefin-dakota"} or (
        id_val == "bluefin" and ("dakota" in variant or "gnomeos" in id_like.split())
    ):
        restricted_host = "dakota"
    elif id_val == "gnomeos" or "gnomeos" in id_like.split():
        restricted_host = "gnomeos"
    elif id_val == "kde-linux":
        restricted_host = "kde-linux"
    if restricted_host:
        # Do not inherit Arch/Fedora/etc. install privileges via ID_LIKE or
        # accidentally classify bootc hosts as rpm-ostree package-layering hosts.
        keys = {"steamos", restricted_host}

    if is_nixos():
        keys.add("nixos")

    # Add GPU compatibility keys
    gpu_keys = get_gpu_compat_keys()
    keys.update(gpu_keys)

    # Add CPU compat keys
    cpu_keys = get_cpu_compat_keys()
    keys.update(cpu_keys)

    # Add desktop compatibility keys
    desktop_keys = get_desktop_compat_keys()
    keys.update(desktop_keys)

    # Add init system compatibility keys
    init_keys = get_init_compat_keys()
    keys.update(init_keys)

    # Add session type compatibility keys
    session_keys = get_current_session_type()
    keys.update(session_keys)

    with _HOST_COMPAT_CACHE_LOCK:
        _HOST_COMPAT_CACHE["system_compat_keys"] = frozenset(keys)
    return set(keys)


def _sysfs_gpu_vendor_ids():
    """
    Vendors of PCI display controllers, read straight from sysfs.

    lspci is a userspace binary whose pciutils/hwdata packages can disappear
    with other software (reverts can trigger the package manager's dependency
    cleanup). sysfs is always present and keeps GPU detection alive on such
    hosts.
    """
    import glob

    vendors = set()
    for device in glob.glob("/sys/bus/pci/devices/*"):
        try:
            with open(f"{device}/vendor", encoding="utf-8") as f:
                vendor = f.read().strip().lower()
            with open(f"{device}/class", encoding="utf-8") as f:
                if not f.read().strip().startswith("0x03"):
                    continue
        except OSError:
            continue
        if vendor:
            vendors.add(vendor)
    return vendors


def get_gpu_compat_keys():
    """
    Get the GPU compatibility keys based on detected GPUs.

    Returns:
           set: Set of GPU compatibility keys ('gpu', 'gpu-amd', 'gpu-intel',
               'gpu-nvidia', 'gpu-rocm', 'gpu-rusticl', 'gpu-xe', 'hybridgpu')
    """
    keys = set()

    # Read PCI vendor IDs from sysfs first: it is always present and avoids a
    # lspci process spawn on the startup path. Fall back to lspci only when
    # sysfs reports no known display vendor, because lspci's friendly names
    # can still identify GPUs whose vendor file is unavailable or unexpected.
    vendors = set()
    try:
        vendors = _sysfs_gpu_vendor_ids()
    except Exception:
        pass
    has_nvidia = "0x10de" in vendors
    has_amd = "0x1002" in vendors
    has_intel = "0x8086" in vendors

    if not (has_amd or has_intel or has_nvidia):
        import subprocess

        lspci_output = ""
        try:
            result = subprocess.run(["lspci"], capture_output=True, text=True, timeout=10)
            lspci_output = result.stdout.lower()
        except Exception:
            pass

        has_amd = "radeon" in lspci_output or "rx" in lspci_output
        has_intel = False
        has_nvidia = "nvidia" in lspci_output

        # Check Intel GPU by ensuring 'intel' and ('vga' or '3d') are in the same line
        for line in lspci_output.split("\n"):
            if "intel" in line and ("vga" in line or "3d" in line):
                has_intel = True
                break

    if has_amd or has_intel or has_nvidia:
        keys.add("gpu")
    if has_amd:
        keys.add("gpu-amd")
    if has_intel:
        keys.add("gpu-intel")
    if has_nvidia:
        keys.add("gpu-nvidia")
    # Capability probes are independent of lspci; keep each one isolated so a
    # failure in one can never take the remaining GPU keys down with it.
    for probe, probe_key in (
        (_is_rocm_capable, "gpu-rocm"),
        (_is_rusticl_capable, "gpu-rusticl"),
        (_is_icr_capable, "gpu-xe"),
    ):
        try:
            if probe():
                keys.add(probe_key)
        except Exception:
            pass
    if has_nvidia and (has_amd or has_intel):
        keys.add("hybridgpu")
    return keys


# GCN/Polaris/Vega PCI IDs from Linux amdgpu_drv.c (2026-10-09).
# https://github.com/torvalds/linux/blob/master/drivers/gpu/drm/amd/amdgpu/amdgpu_drv.c
# LinuxToys policy, not an official ROCm support matrix. Keep both lists in sync.
LEGACY_AMD_GPU_IDS = {
    # TAHITI
    0x6780, 0x6784, 0x6788, 0x678a, 0x6790, 0x6791, 0x6792, 0x6798,
    0x6799, 0x679a, 0x679b, 0x679e, 0x679f,
    # PITCAIRN
    0x6800, 0x6801, 0x6802, 0x6806, 0x6808, 0x6809, 0x6810, 0x6811,
    0x6816, 0x6817, 0x6818, 0x6819,
    # OLAND
    0x6600, 0x6601, 0x6602, 0x6603, 0x6604, 0x6605, 0x6606, 0x6607,
    0x6608, 0x6610, 0x6611, 0x6613, 0x6617, 0x6620, 0x6621, 0x6623,
    0x6631,
    # VERDE
    0x6820, 0x6821, 0x6822, 0x6823, 0x6824, 0x6825, 0x6826, 0x6827,
    0x6828, 0x6829, 0x682a, 0x682b, 0x682c, 0x682d, 0x682f, 0x6830,
    0x6831, 0x6835, 0x6837, 0x6838, 0x6839, 0x683b, 0x683d, 0x683f,
    # HAINAN
    0x6660, 0x6663, 0x6664, 0x6665, 0x6667, 0x666f,
    # KAVERI
    0x1304, 0x1305, 0x1306, 0x1307, 0x1309, 0x130a, 0x130b, 0x130c,
    0x130d, 0x130e, 0x130f, 0x1310, 0x1311, 0x1312, 0x1313, 0x1315,
    0x1316, 0x1317, 0x1318, 0x131b, 0x131c, 0x131d,
    # BONAIRE
    0x6640, 0x6641, 0x6646, 0x6647, 0x6649, 0x664d, 0x6650, 0x6651,
    0x6658, 0x665c, 0x665d, 0x665f,
    # HAWAII
    0x67a0, 0x67a1, 0x67a2, 0x67a8, 0x67a9, 0x67aa, 0x67b0, 0x67b1,
    0x67b8, 0x67b9, 0x67ba, 0x67be,
    # KABINI
    0x9830, 0x9831, 0x9832, 0x9833, 0x9834, 0x9835, 0x9836, 0x9837,
    0x9838, 0x9839, 0x983a, 0x983b, 0x983c, 0x983d, 0x983e, 0x983f,
    # MULLINS
    0x9850, 0x9851, 0x9852, 0x9853, 0x9854, 0x9855, 0x9856, 0x9857,
    0x9858, 0x9859, 0x985a, 0x985b, 0x985c, 0x985d, 0x985e, 0x985f,
    # TOPAZ
    0x6900, 0x6901, 0x6902, 0x6903, 0x6907,
    # TONGA
    0x6920, 0x6921, 0x6928, 0x6929, 0x692b, 0x692f, 0x6930, 0x6938,
    0x6939, 0x693b,
    # FIJI
    0x7300, 0x730f,
    # CARRIZO
    0x9870, 0x9874, 0x9875, 0x9876, 0x9877,
    # STONEY
    0x98e4,
    # POLARIS11
    0x67e0, 0x67e3, 0x67e8, 0x67eb, 0x67ef, 0x67ff, 0x67e1, 0x67e7,
    0x67e9,
    # POLARIS10
    0x67c0, 0x67c1, 0x67c2, 0x67c4, 0x67c7, 0x67d0, 0x67d4, 0x67df,
    0x67c8, 0x67c9, 0x67ca, 0x67cc, 0x67cf, 0x6fdf,
    # POLARIS12
    0x6980, 0x6981, 0x6985, 0x6986, 0x6987, 0x698f, 0x6995, 0x6997,
    0x699f,
    # VEGAM
    0x694c, 0x694e, 0x694f,
    # VEGA10
    0x6860, 0x6861, 0x6862, 0x6863, 0x6864, 0x6867, 0x6868, 0x6869,
    0x686a, 0x686b, 0x686c, 0x686d, 0x686e, 0x686f, 0x687f,
    # VEGA12
    0x69a0, 0x69a1, 0x69a2, 0x69a3, 0x69af,
    # VEGA20
    0x66a0, 0x66a1, 0x66a2, 0x66a3, 0x66a4, 0x66a7, 0x66af,
    # RAVEN
    0x15dd, 0x15d8,
    # RENOIR
    0x15e7, 0x1636, 0x1638, 0x164c,
}


def _is_rocm_capable():
    """Mirror is_rocm_capable from the shell library."""
    import glob
    import re

    eligible_amd_gpu = False
    for device in glob.glob("/sys/bus/pci/devices/*"):
        try:
            with open(f"{device}/vendor", encoding="utf-8") as f:
                vendor = f.read().strip()
            with open(f"{device}/class", encoding="utf-8") as f:
                device_class = f.read().strip()
            if vendor != "0x1002" or not device_class.startswith("0x03"):
                continue
            with open(f"{device}/device", encoding="utf-8") as f:
                device_id = int(f.read().strip(), 16)
            if device_id in LEGACY_AMD_GPU_IDS:
                continue
            eligible_amd_gpu = True
            for vram_file in glob.glob(f"{device}/drm/card*/device/mem_info_vram_total"):
                with open(vram_file, encoding="utf-8") as f:
                    if int(f.read().strip()) >= 2073741824:
                        return True
        except (OSError, ValueError):
            continue

    if not eligible_amd_gpu:
        return False

    try:
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            cpu_model = next(
                (line.split(":", 1)[1].strip() for line in f if line.startswith("model name")),
                "",
            )
        if "AMD Ryzen" not in cpu_model:
            return False
        if "Ryzen AI " in cpu_model:
            return True
        match = re.search(r"Ryzen\s+.*(\d{4})", cpu_model)
        return bool(match and int(match.group(1)) >= 8000 and ("U" in cpu_model or "H" in cpu_model))
    except OSError:
        return False


# Polaris 10/11/12/22, Vega 10 (56/64), Vega 20 (Radeon VII); mirror sysinfo.bash.
RUSTICL_AMD_GPU_IDS = {
    0x67e0, 0x67e3, 0x67e8, 0x67eb, 0x67ef, 0x67ff, 0x67e1, 0x67e7,
    0x67e9, 0x67c0, 0x67c1, 0x67c2, 0x67c4, 0x67c7, 0x67d0, 0x67d4,
    0x67df, 0x67c8, 0x67c9, 0x67ca, 0x67cc, 0x67cf, 0x6fdf, 0x6980,
    0x6981, 0x6985, 0x6986, 0x6987, 0x698f, 0x6995, 0x6997, 0x699f,
    0x694c, 0x694e, 0x694f, 0x6860, 0x6861, 0x6862, 0x6863, 0x6864,
    0x6867, 0x6868, 0x6869, 0x686a, 0x686b, 0x686c, 0x686d, 0x686e,
    0x686f, 0x687f, 0x66a0, 0x66a1, 0x66a2, 0x66a3, 0x66a4, 0x66a7,
    0x66af,
}


def _is_rusticl_capable():
    """LinuxToys legacy Radeon exception; runtime availability is checked by the installer."""
    import glob

    for device in glob.glob("/sys/bus/pci/devices/*"):
        try:
            with open(f"{device}/vendor", encoding="utf-8") as f:
                vendor = f.read().strip()
            with open(f"{device}/class", encoding="utf-8") as f:
                device_class = f.read().strip()
            if vendor != "0x1002" or not device_class.startswith("0x03"):
                continue
            with open(f"{device}/device", encoding="utf-8") as f:
                if int(f.read().strip(), 16) in RUSTICL_AMD_GPU_IDS:
                    return True
        except (OSError, ValueError):
            continue
    return False


def _is_icr_capable():
    """Mirror is_icr_capable from the shell library."""
    import glob
    import subprocess

    for device in glob.glob("/sys/bus/pci/devices/*"):
        try:
            with open(f"{device}/vendor", encoding="utf-8") as f:
                vendor = f.read().strip()
            with open(f"{device}/class", encoding="utf-8") as f:
                device_class = f.read().strip()
            if vendor != "0x8086" or not device_class.startswith("0x03"):
                continue
            with open(f"{device}/modalias", encoding="utf-8") as f:
                modalias = f.read().strip()
            result = subprocess.run(
                ["modprobe", "-R", modalias],
                capture_output=True,
                check=False,
                text=True,
                timeout=5,
            )
            if "xe" in result.stdout.splitlines():
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False

def get_cpu_compat_keys():
    """
    Get the CPU compatibility keys based on detected CPU vendor.

    Returns:
        Single compatibility key 'intel' or 'amd', generic 'cpu' placeholder for default (no header, compatible with any CPU) scripts
    """
    keys = {"cpu"}
    try:
        vendor_id = None
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("vendor_id"):
                    vendor_id = line.split(":", 1)[1].strip()
                    if "GenuineIntel" in vendor_id:
                        keys.add("cpu-intel")
                    if "AuthenticAMD" in vendor_id:
                        keys.add("cpu-amd")
                    break

    except Exception:
        pass
    return keys

def get_desktop_compat_keys():
    """
    Get the desktop environment compatibility keys based on detected DE.

    Returns:
        set: Set of desktop compatibility keys ('desktop', 'desktop-gnome', 'desktop-plasma', 'desktop-hyprland', 'desktop-sway', 'desktop-other')
    """
    keys = set()
    import os

    desktop_parts = os.environ.get("XDG_CURRENT_DESKTOP", "").upper().split(":")
    if "GNOME" in desktop_parts:
        keys.add("desktop-gnome")
    elif "KDE" in desktop_parts:
        keys.add("desktop-plasma")
    elif "HYPRLAND" in desktop_parts:
        keys.add("desktop-hyprland")
    elif "SWAY" in desktop_parts:
        keys.add("desktop-sway")
    else:
        keys.add("desktop-other")

    if keys:
        keys.add("desktop")

    return keys


def is_systemd():
    """
    Detect if the system is running systemd as the init system.

    Detection method:
    1. Use 'ps 1' to get the init process name
    2. If it contains 'systemd', system is using systemd
    3. If it returns '/sbin/init', check if it's a symlink to systemd

    Returns:
        bool: True if systemd is the init system, False otherwise
    """
    import subprocess

    try:
        # Use ps -p 1 to get the init process
        result = subprocess.run(
            ["ps", "-p", "1", "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=5
        )
        init_process = result.stdout.strip()

        # Check if process is systemd
        if "systemd" in init_process:
            return True

        # If it's /sbin/init, check if it's a symlink to systemd
        if init_process in ["/sbin/init", "init"]:
            try:
                # Check if /sbin/init is a symlink to systemd
                readlink_result = subprocess.run(
                    ["readlink", "/sbin/init"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                symlink_target = readlink_result.stdout.strip()
                if "systemd" in symlink_target:
                    return True
            except Exception:
                pass

    except Exception:
        pass

    return False


def get_init_compat_keys():
    """
    Get the init system compatibility keys based on detected init system.

    Returns:
        set: Set of init system compatibility keys ('systemd' if systemd is running, empty set otherwise)
    """
    keys = set()
    if is_systemd():
        keys.add("systemd")
    return keys

def get_current_session_type():
    """
    Get the current session type (X11 or Wayland).

    Returns:
        set: Set of session type keys ('wayland' if running in a Wayland session, 'x11' if running in an X11/Xlibre session)
    """
    import os
    keys = set()

    # Check for Wayland session
    wayland_display = os.environ.get("WAYLAND_DISPLAY")
    if wayland_display:
        keys.add("wayland")
    else:
        keys.add("x11")
    return keys

def script_uses_flatpak_in_lib(script_path):
    """Check if a script uses the flatpak_in_lib function."""
    return "flatpak_in_lib" in get_script_file_data(script_path)["content"]

def _script_installs_container_incompatible_package(content):
    """Detect Flatpak/AppImage installation helpers in a script."""
    import re

    # These package types are sandboxed/desktop-oriented and must not be
    # installed from inside a container. Keep this automatic restriction
    # separate from the optional # nocontainer metadata so it acts as a
    # hard guardrail.
    if re.search(r"\b(?:flatpak_in_lib|pkg_flat|pkg_appimage)\b", content):
        return True

    # pkg_fromurl can also be used for portable packages. Catch the cases
    # that are statically identifiable from the command/URL itself.
    for line in content.splitlines():
        if not re.search(r"\bpkg_fromurl\b", line):
            continue
        lowered = line.lower()
        if any(marker in lowered for marker in (".appimage", ".flatpak", ".flatpakref")):
            return True

    return False



def script_is_container_compatible(script_path):
    """
    Check if a script should be shown in containerized environments.

    Scripts are incompatible when they install sandboxed packages in a
    container, or when their nocontainer metadata excludes the current host.
    """
    try:
        from .dev_mode import should_override_container_checks

        if should_override_container_checks():
            return True
    except ImportError:
        pass

    data = get_script_file_data(script_path)
    content = data["content"]

    try:
        installs_sandboxed_package = _script_installs_container_incompatible_package(content)
        nocontainer_keys = None
        has_invert = False

        for line in data["header_lines"]:
            if line.startswith("# nocontainer"):
                if ":" in line:
                    nocontainer_line = line[line.index(":") + 1 :].strip()
                    if nocontainer_line:
                        keys = [k.strip() for k in nocontainer_line.split(",")]
                        has_invert = "invert" in keys
                        nocontainer_keys = {k for k in keys if k != "invert"}
                    else:
                        nocontainer_keys = set()
                else:
                    nocontainer_keys = set()
                break

        is_in_container = is_containerized()

        if installs_sandboxed_package and is_in_container:
            return False

        if nocontainer_keys is not None:
            if has_invert:
                if not is_in_container:
                    return False
                if nocontainer_keys:
                    return bool(get_system_compat_keys() & nocontainer_keys)
                return True

            if not is_in_container:
                return True
            if not nocontainer_keys:
                return False
            return not bool(get_system_compat_keys() & nocontainer_keys)
    except Exception:
        pass

    return True


def _script_requires_systemd_functions(script_path):
    """Check cached script content for implicit systemd-only helper usage."""
    content = get_script_file_data(script_path)["content"]
    if "pkg_flat" in content:
        return True

    import re
    return bool(re.search(r"\bsysd_\w+", content))

def _detect_host_device_ids():
    """Scan PCI/USB IDs once for device-specific compatibility headers."""
    import glob

    device_ids = set()
    device_buses = (
        ("/sys/bus/pci/devices/*", "vendor", "device"),
        ("/sys/bus/usb/devices/*", "idVendor", "idProduct"),
    )

    for device_glob, vendor_file, product_file in device_buses:
        for device_path in glob.glob(device_glob):
            try:
                with open(f"{device_path}/{vendor_file}", encoding="utf-8") as f:
                    vendor_id = f.read().strip().lower().removeprefix("0x")
                with open(f"{device_path}/{product_file}", encoding="utf-8") as f:
                    product_id = f.read().strip().lower().removeprefix("0x")
                device_ids.update({vendor_id, product_id, f"{vendor_id}:{product_id}"})
            except OSError:
                continue

    return frozenset(device_ids)


def get_host_device_ids():
    """Return cached normalized PCI/USB IDs as a fresh set for callers."""
    return set(_cached_host_value("host_device_ids", _detect_host_device_ids))


# Static dependency visibility: a script is only offerable when everything it
# declares or invokes as a prerequisite is offerable too.
_DEPENDENCY_COMPAT_LOCK = threading.RLock()
_DEPENDENCY_COMPAT_CACHE = {}
_DEPENDENCY_COMPAT_ACTIVE = threading.local()


def _sys_path_for_cli():
    """Make the ``app`` package importable when compat.py runs as a CLI script."""
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)


def _scripts_tree_root():
    """Return the active catalog scripts tree root, or None when unknown.

    Mirrors the bash ``call_script`` search root (``$CACHE_DIR``): the
    launchers point it at the tree currently being served, so resolution
    follows the same tree the user browses. Without a populated environment
    the parser's scripts directory is used.
    """
    cache_dir = os.environ.get("CACHE_DIR")
    if cache_dir and os.path.isdir(cache_dir):
        return cache_dir
    script_dir = os.environ.get("SCRIPT_DIR")
    if script_dir:
        candidate = os.path.join(script_dir, "scripts")
        if os.path.isdir(candidate):
            return candidate
    try:
        if __package__:
            from .parser import SCRIPTS_DIR
        else:
            _sys_path_for_cli()
            from app.parser import SCRIPTS_DIR
    except Exception:  # noqa: BLE001
        return None
    return SCRIPTS_DIR if SCRIPTS_DIR and os.path.isdir(SCRIPTS_DIR) else None


def _static_dependency_names(script_path):
    """Names of the scripts this script statically depends on.

    ``# needed:`` headers are unconditional prerequisites. ``call_script``
    targets are collected from non-comment lines only, and arguments that
    are quoted or variable cannot be resolved statically and are ignored
    (their runtime resolution applies its own host gates).
    """
    data = get_script_file_data(script_path)
    needed = set()
    declared = data["headers"].get("needed")
    if declared:
        needed.update(
            token.strip() for token in str(declared).split() if token.strip()
        )

    called = set()
    import re

    for line in data["content"].splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        for match in re.finditer(r"(?<![\w.-])call_script\s+([^\s;&|<>\"']+)", line):
            token = match.group(1).strip("\"'`").strip()
            if token and "$" not in token:
                called.add(token)

    return needed, called - needed


def _find_called_script(name, scripts_root):
    """Locate ``<name>.sh`` in the scripts tree the way bash call_script does.

    The runtime search is ``find "$CACHE_DIR" -maxdepth 3 -type f -name
    "<name>.sh" | head -n1``: only files up to three levels below the tree
    root resolve, first match wins.
    """
    clean = str(name).strip().strip("\"'")
    if not clean or "$" in clean or "/" in clean:
        return None
    target = clean if clean.endswith(".sh") else f"{clean}.sh"
    root = os.path.abspath(scripts_root)
    for dirpath, dirs, files in os.walk(root):
        if dirpath == root:
            depth = 0
        else:
            depth = dirpath[len(root) :].count(os.sep) + 1
        if depth >= 3:
            dirs[:] = []
            continue
        dirs.sort()
        if target in files:
            return os.path.join(dirpath, target)
    return None


def _dependencies_compatible(script_path, compat_keys, scripts_root=None):
    """Propagate catalog visibility through statically declared dependencies.

    - ``# needed:`` targets must be fully compatible: they are unconditional
      prerequisites, so a target the host cannot run breaks the dependent.
    - ``call_script`` targets must at least be architecture-eligible. Those
      calls are frequently branch-local (an ostree-only branch of a
      multi-distro script), so an OS-level mismatch is not structural — the
      runtime ``call_script`` skips those gracefully. An ISA mismatch is
      structural: content that can never run on this host regardless of
      which branch the script takes.

    Unknown targets change nothing (the runtime resolves them with its own
    gates), cycles never hide anything, and any failure opens the gate:
    the execution-time ISA checks remain authoritative.
    """
    path = os.path.realpath(script_path)
    signature = _script_file_signature(path)
    if signature is None:
        return True
    if __package__:
        from .architecture import host as _arch_host
    else:
        _sys_path_for_cli()
        from app.architecture import host as _arch_host
    try:
        if __package__:
            from . import api_compat
        else:
            _sys_path_for_cli()
            from app import api_compat
        api_hidden = api_compat.unsafe_functions()
    except Exception:  # noqa: BLE001
        api_compat = None
        api_hidden = frozenset()
    # The result depends on the file content, the host ISA, the compat keys
    # and the release-baseline library gate; all belong in the cache key.
    key = (
        path,
        signature,
        _arch_host().value,
        frozenset(compat_keys),
        api_hidden,
    )

    with _DEPENDENCY_COMPAT_LOCK:
        cached = _DEPENDENCY_COMPAT_CACHE.get(key)
    if cached is not None:
        return cached

    active = getattr(_DEPENDENCY_COMPAT_ACTIVE, "keys", None)
    if active is None:
        active = set()
        _DEPENDENCY_COMPAT_ACTIVE.keys = active
    if key in active:
        # Declaration cycle: never hide anything through it.
        return True

    needed, called = _static_dependency_names(script_path)
    result = True
    if needed or called:
        try:
            root = scripts_root or _scripts_tree_root()
        except Exception:  # noqa: BLE001
            root = None
        if root is not None:
            if __package__:
                from .architecture import require_script_path
            else:
                _sys_path_for_cli()
                from app.architecture import require_script_path

            try:
                active.add(key)
                for name in sorted(needed):
                    target = _find_called_script(name, root)
                    if target is None:
                        continue
                    if (
                        not script_is_compatible(target, compat_keys)
                        or (
                            api_compat is not None
                            and api_compat.script_is_hidden(target, root)
                        )
                    ):
                        result = False
                        break
                if result:
                    for name in sorted(called):
                        target = _find_called_script(name, root)
                        if target is None:
                            continue
                        if (
                            api_compat is not None
                            and api_compat.script_is_hidden(target, root)
                        ):
                            result = False
                            break
                        require_script_path(target)  # ArchitectureError hides
            except ValueError:
                result = False
            except Exception:  # noqa: BLE001
                result = True
            finally:
                active.discard(key)

    with _DEPENDENCY_COMPAT_LOCK:
        _DEPENDENCY_COMPAT_CACHE[key] = result
    return result


def script_is_compatible(script_path, compat_keys):
    """
    Check if a script is compatible with the given compatibility keys.

    In developer mode without COMPAT override, all scripts are considered compatible.

    Args:
        script_path (str): Path to the script file
        compat_keys (set): Set of compatibility keys for the current system

    Returns:
        bool: True if script is compatible, False otherwise
    """
    # ISA safety is independent of display/developer-mode compatibility overrides.
    try:
        if __package__:
            from .architecture import require_script_path
        else:
            # CLI route (python3 app/compat.py --check-script): the ``app``
            # package is not on sys.path unless the tree root is added.
            _sys_path_for_cli()
            from app.architecture import require_script_path
        require_script_path(script_path)
    except (OSError, ValueError):
        return False

    # Check if developer mode override is active
    try:
        from .dev_mode import get_dev_compat_override, is_dev_mode_enabled

        if is_dev_mode_enabled() and not get_dev_compat_override():
            # Developer mode without specific system simulation - show all scripts
            return True
    except ImportError:
        # dev_mode not available, continue with normal behavior
        pass

    os_compatible = True
    gpu_compatible = True  # Default for unset GPU header
    desktop_compatible = True  # Default for unset desktop header
    systemd_compatible = True  # Default for unset systemd header
    wsl_compatible = True  # Default for unset WSL header (works on WSL and non-WSL)
    wayland_compatible = True  # Default for unset wayland header (presume neutrality)
    cpu_compatible = True # Default for unset cpu header
    hybridgpu_compatible = True  # Default for unset hybridgpu header
    device_compatible = True  # Default for an unset deviceids header
    has_explicit_systemd_header = False  # Track if systemd header was explicitly set
    nixos_explicitly_compatible = False
    nixos_explicitly_excluded = False

    try:
        for line in get_script_file_data(script_path)["header_lines"]:
                if line.startswith("# compat:"):
                    compat_line = line[len("# compat:") :].strip()
                    key_strings = [k.strip() for k in compat_line.split(",")]
                    include_keys = set()
                    exclude_keys = set()

                    # Parse keys into include (whitelist) and exclude (blacklist)
                    for key_str in key_strings:
                        if key_str.startswith("!"):
                            exclude_keys.add(key_str[1:])
                        else:
                            include_keys.add(key_str)

                    # A positive nixos key is the alternate opt-in spelling for
                    # NixOS-only scripts. It is also the marker the explicit
                    # NixOS gate below looks for when no '# nixos:' header exists.
                    if "nixos" in include_keys:
                        nixos_explicitly_compatible = True
                    if "nixos" in exclude_keys:
                        nixos_explicitly_excluded = True

                    # Check whitelist (include keys) - if specified, script must match at least one
                    if include_keys:
                        os_compatible = bool(compat_keys & include_keys)
                    else:
                        # No whitelist specified, default to True
                        os_compatible = True

                    # Check blacklist (exclude keys) - if specified, script must not match any
                    if exclude_keys:
                        os_compatible = os_compatible and not bool(
                            compat_keys & exclude_keys
                        )
                elif line.startswith("# nixos:"):
                    # NixOS is opt-in: a script without an explicit marker stays
                    # hidden even when its generic compat header would otherwise
                    # allow it. Invalid values fail closed.
                    nixos_value = line[len("# nixos:") :].strip().lower()
                    if nixos_value in ("yes", "true"):
                        nixos_explicitly_compatible = True
                    elif nixos_value in ("no", "false"):
                        nixos_explicitly_excluded = True
                    else:
                        nixos_explicitly_excluded = True
                elif line.startswith("# gpu:"):
                    gpu_value = line[len("# gpu:") :].strip()
                    gpu_values = [v.strip() for v in gpu_value.split(",") if v.strip()]
                    gpu_script_keys = set()
                    gpu_exclude_keys = set()
                    gpu_key_map = {
                        "amd": "gpu-amd",
                        "intel": "gpu-intel",
                        "nvidia": "gpu-nvidia",
                        "rocm": "gpu-rocm",
                        "rusticl": "gpu-rusticl",
                        "xe": "gpu-xe",
                    }
                    for v in gpu_values:
                        v_lower = v.lower()
                        excluded = v_lower.startswith("!")
                        name = v_lower[1:].strip() if excluded else v_lower
                        key = gpu_key_map.get(name, "gpu")
                        if excluded:
                            gpu_exclude_keys.add(key)
                        else:
                            gpu_script_keys.add(key)
                    # Positive entries are alternatives; any exclusion takes precedence.
                    if gpu_script_keys:
                        gpu_compatible = bool(compat_keys & gpu_script_keys)
                    else:
                        gpu_compatible = "gpu" in compat_keys
                    gpu_compatible = gpu_compatible and not bool(
                        compat_keys & gpu_exclude_keys
                    )
                elif line.startswith("# desktop:"):
                    desktop_value = line[len("# desktop:") :].strip()
                    desktop_values = [
                        v.strip() for v in desktop_value.split(",") if v.strip()
                    ]
                    desktop_script_keys = set()
                    for v in desktop_values:
                        if v.lower() == "gnome":
                            desktop_script_keys.add("desktop-gnome")
                        elif v.lower() == "plasma":
                            desktop_script_keys.add("desktop-plasma")
                        elif v.lower() == "hyprland":
                            desktop_script_keys.add("desktop-hyprland")
                        elif v.lower() == "sway":
                            desktop_script_keys.add("desktop-sway")
                        elif v.lower() == "other":
                            desktop_script_keys.add("desktop-other")
                        else:
                            # Unknown value, treat as general desktop
                            desktop_script_keys.add("desktop")
                    if desktop_script_keys:
                        desktop_compatible = bool(compat_keys & desktop_script_keys)
                    else:
                        # Empty header, treat as general desktop
                        desktop_compatible = "desktop" in compat_keys
                elif line.startswith("# systemd:"):
                    has_explicit_systemd_header = True
                    # systemd header with optional value (e.g., "yes" or "no" - for flexibility)
                    systemd_value = line[len("# systemd:") :].strip().lower()
                    # If header exists and is explicitly "no", script requires non-systemd
                    if systemd_value == "no":
                        systemd_compatible = "systemd" not in compat_keys
                    else:
                        # Default: "yes" or empty means script requires systemd
                        systemd_compatible = "systemd" in compat_keys
                elif line.startswith("# wsl:"):
                    wsl_value = line[len("# wsl:") :].strip().lower()
                    if wsl_value == "yes":
                        wsl_compatible = is_wsl()
                    elif wsl_value == "no":
                        wsl_compatible = not is_wsl()
                    else:
                        # Invalid explicit values fail closed instead of silently
                        # making a script available in the wrong environment.
                        wsl_compatible = False
                elif line.startswith("# wayland:"):
                    wayland_value = line[len("# wayland:") :].strip().lower()
                    if wayland_value in ["yes", "true"]:
                        wayland_compatible = "wayland" in compat_keys
                    elif wayland_value in ["no", "false"]:
                        wayland_compatible = "x11" in compat_keys
                elif line.startswith("# cpu:"):
                    cpu_val = line[len("# cpu:") :].strip()
                    cpu_vals = [v.strip() for v in cpu_val.split(",") if v.strip()]
                    cpu_script_keys = set()
                    for v in cpu_vals:
                        v_lower = v.lower()
                        if v_lower == "amd":
                            cpu_script_keys.add("cpu-amd")
                        elif v_lower == "intel":
                            cpu_script_keys.add("cpu-intel")
                        else:
                            cpu_script_keys.add("cpu")
                    if cpu_script_keys:
                        cpu_compatible = bool(compat_keys & cpu_script_keys)
                    else:
                        # Empty header, treat as general GPU
                        cpu_compatible = "cpu" in compat_keys
                elif line.startswith("# hybridgpu:"):
                    hybridgpu_value = line[len("# hybridgpu:") :].strip().lower()
                    if hybridgpu_value == "only":
                        hybridgpu_compatible = "hybridgpu" in compat_keys
                    elif "hybridgpu" in compat_keys:
                        if hybridgpu_value == "no":
                            hybridgpu_compatible = False
                        elif hybridgpu_value not in ("", "yes"):
                            hybridgpu_values = [
                                value.strip()
                                for value in hybridgpu_value.split(",")
                                if value.strip()
                            ]
                            include_keys = {
                                value for value in hybridgpu_values if not value.startswith("!")
                            }
                            exclude_keys = {
                                value[1:]
                                for value in hybridgpu_values
                                if value.startswith("!") and len(value) > 1
                            }
                            hybridgpu_compatible = (
                                (not include_keys or bool(compat_keys & include_keys))
                                and not bool(compat_keys & exclude_keys)
                            )
                elif line.startswith("# deviceids:"):
                    device_ids = {
                        device_id.strip().lower().removeprefix("0x")
                        for device_id in line[len("# deviceids:") :].split(",")
                        if device_id.strip()
                    }
                    device_compatible = bool(device_ids & get_host_device_ids())
                if not line.startswith("#"):
                    break
    except Exception:
        pass

    # If no explicit systemd header was found, check for implicit systemd requirements
    # via function calls (pkg_flat or sysd_*)
    if not has_explicit_systemd_header and _script_requires_systemd_functions(script_path):
        systemd_compatible = "systemd" in compat_keys

    # If no explicit wayland header, presume neutrality (script works on both X11 and Wayland)
    # wayland_compatible remains True by default

    if not _dependencies_compatible(script_path, compat_keys):
        # A statically declared prerequisite cannot be offered on this host:
        # the dependent entry is hidden with it.
        return False

    if "nixos" in compat_keys and (
        not nixos_explicitly_compatible or nixos_explicitly_excluded
    ):
        # Scripts are presumed unavailable on NixOS unless their tree marks them
        # with '# nixos: yes' (or a positive nixos compat key).
        return False

    return os_compatible and gpu_compatible and desktop_compatible and systemd_compatible and wsl_compatible and wayland_compatible and cpu_compatible and hybridgpu_compatible and device_compatible



def script_is_localized(script_path, current_locale):
    """
    Check if a script should be shown for the current locale.
    No localize header means visible by default.
    """
    localize_line = get_script_file_data(script_path)["headers"].get("localize")
    if localize_line is None:
        return True
    localize_keys = {
        key.strip().lower()
        for key in localize_line.split(",")
        if key.strip()
    }
    return current_locale.lower() in localize_keys


def get_revert_capability(script_path, compat_keys=None):
    """Return the script's cached revert capability metadata."""
    if compat_keys is None:
        compat_keys = get_system_compat_keys()

    revert_line = get_script_file_data(script_path)["headers"].get("revert")
    if revert_line is None:
        return "yes"

    revert_line = revert_line.strip().lower()
    if revert_line in ("", "yes"):
        return "yes"
    if revert_line == "no":
        return "no"
    if revert_line == "internal":
        return "internal"

    key_strings = [key.strip() for key in revert_line.split(",")]
    include_keys = set()
    exclude_keys = set()
    for key_string in key_strings:
        if key_string.startswith("!"):
            exclude_keys.add(key_string[1:])
        else:
            include_keys.add(key_string)

    return {
        "type": "conditional",
        "include_keys": include_keys,
        "exclude_keys": exclude_keys,
        "compat_keys": compat_keys,
    }

def should_enable_manual_revert(script_path, compat_keys=None):
    """
    Determine if manual uninstallation (remove button) should be available for a script.

    Returns True if:
    - revert header is 'yes' or not set (default)
    - revert header is conditional and script matches the compat conditions

    Returns False if:
    - revert header is 'no'
    - revert header is 'internal'
    - revert header is conditional and system doesn't match the conditions

    Args:
        script_path (str): Path to the script file
        compat_keys (set): Set of compatibility keys for the current system (optional)

    Returns:
        bool: True if manual revert should be enabled, False otherwise
    """
    if compat_keys is None:
        compat_keys = get_system_compat_keys()

    revert_capability = get_revert_capability(script_path, compat_keys)

    if revert_capability == "yes":
        return True
    elif revert_capability == "no":
        return False
    elif revert_capability == "internal":
        return False
    elif isinstance(revert_capability, dict) and revert_capability.get("type") == "conditional":
        # Check if system matches the compat conditions
        include_keys = revert_capability.get("include_keys", set())
        exclude_keys = revert_capability.get("exclude_keys", set())
        script_compat_keys = revert_capability.get("compat_keys", compat_keys)

        # If include keys specified (whitelist)
        if include_keys:
            matches_include = bool(script_compat_keys & include_keys)
        else:
            # No whitelist specified
            matches_include = True

        # If exclude keys specified (blacklist)
        if exclude_keys:
            matches_exclude = bool(script_compat_keys & exclude_keys)
        else:
            # No blacklist specified
            matches_exclude = False

        return matches_include and not matches_exclude

    return True  # Default to True

def is_script_compatible_with_host(script_path):
    return script_is_compatible(script_path, get_system_compat_keys())

if __name__ == "__main__":
    import sys

    if len(sys.argv) == 2 and sys.argv[1] == "--is-containerized":
        sys.exit(0 if is_containerized() else 1)

    if len(sys.argv) == 3 and sys.argv[1] == "--check-script":
        sys.exit(
            0 if is_script_compatible_with_host(sys.argv[2]) else 1
        )

    sys.exit(2)
