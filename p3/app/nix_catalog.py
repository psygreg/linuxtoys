"""Nixpkgs catalog, setup discovery and queued operation materialization.

The Nix subsystem is deliberately self-managed: LinuxToys never installs
packages through ``nix-env``. It maintains a declarative ``linuxtoys.nix``
module for home-manager and for NixOS system packages, then rebuilds the
affected profile when the user applies queued operations.

This module owns discovery, the package snapshot cache and the generated
helper scripts. The heavy normalization/filtering lives in Rust
(``_catalog_rs.NixCatalog``), mirroring the other catalogs. The snapshot is
host-specific: its ``legacyPackages.<system>`` prefix must match the shared
architecture policy (x86_64-linux or aarch64-linux), and unsupported hosts
hide the subsystem instead of falling back to a foreign package set. The
evaluated snapshot also carries nixpkgs' broken/deprecated metadata so those
non-installable entries never reach the catalog.

Active Home Manager and NixOS source paths are resolved by ``nix_paths`` so
discovery, generated modules and rebuilds use the same non-default location
and never create a second environment by accident.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import _catalog_rs, nix_paths
from .atomic_io import atomic_write_text

_CACHE_ROOT = Path(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
)
CACHE_DIR = _CACHE_ROOT / "linuxtoys" / "nix-catalog"
RAW_PATH = CACHE_DIR / "packages.json"
MAX_AGE = 14 * 24 * 60 * 60
MAX_BYTES = 128 * 1024 * 1024
SEARCH_TIMEOUT = 15 * 60
SNAPSHOT_SCHEMA = 2
_SNAPSHOT_MARKER = "_linuxtoys_snapshot"

# ``nix search`` only exposes pname/version/description. The snapshot therefore
# evaluates the top-level package set directly so broken and deprecated
# packages can be filtered by the Rust catalog instead of being offered for
# installation. Every package is isolated with tryEval, matching nix search's
# behaviour for attributes that fail evaluation.
_NIX_SNAPSHOT_EXPRESSION = r"""
pkgs:
let
  names = builtins.attrNames pkgs;
  prefix = "legacyPackages.__SYSTEM__.";
  row = name:
    let
      result = builtins.tryEval (
        let
          package = pkgs.${name};
          meta = package.meta or { };
          problems = meta.problems or { };
        in
        if (package.type or "") != "derivation" then null
        else {
          pname = package.pname or name;
          version = package.version or "";
          description = meta.description or "";
          broken = (meta.broken or false) || ((problems.broken or false) != false);
          deprecated = (meta.deprecated or false) || ((problems.deprecated or false) != false);
        }
      );
    in
    if result.success && result.value != null
    then [{ name = prefix + name; value = result.value; }]
    else [ ];
in
{ "__SNAPSHOT_MARKER__" = { schema = __SNAPSHOT_SCHEMA__; pname = ""; description = ""; }; } //
builtins.listToAttrs (builtins.concatMap row names)
"""


def active_paths(refresh=False):
    """Return the resolved Home Manager/NixOS paths from ``nix_paths``."""
    return nix_paths.resolve(refresh=refresh)


def home_config_dir() -> Path:
    return Path(active_paths()["home"]["dir"])


def home_config_file() -> Path | None:
    value = active_paths()["home"]["config"]
    return Path(value) if value else None


def home_module_path() -> Path:
    return Path(active_paths()["home"]["module"])


def system_config_file() -> Path | None:
    value = active_paths()["system"]["config"]
    return Path(value) if value else None


def system_module_path() -> Path:
    return Path(active_paths()["system"]["module"])


_ZONEINFO_LINK = Path("/etc/zoneinfo")
_ZONEINFO_SOURCE = Path("/usr/share/zoneinfo")
_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_'-]*$")
_MODULE_PACKAGE_RE = re.compile(
    r"^\s*pkgs\.([A-Za-z_][A-Za-z0-9_'-]*)\s*(?:#.*)?$", re.MULTILINE
)
_NIX_PACKAGE_RE = re.compile(r"^\s*nix\.package\s*=", re.MULTILINE)
_GPU_ENABLE_RE = re.compile(
    r"\b(?:targets\.genericLinux\.)?gpu\.enable\s*=\s*"
    r"(?:lib\.)?(?:mkDefault\s+|mkForce\s+)?true\b"
)
_GPU_BLOCK_ENABLE_RE = re.compile(
    r"\bgpu\s*=\s*\{[^{}]*\benable\s*=\s*"
    r"(?:lib\.)?(?:mkDefault\s+|mkForce\s+)?true\b",
    re.DOTALL,
)
_NVIDIA_VERSION_RE = re.compile(r"^[0-9]{3}\.[0-9]{2,3}(\.[0-9]{2,3})?$")
_NVIDIA_STATE_RE = re.compile(
    r"^# LinuxToys NVIDIA driver state: version=([0-9.]+)",
    re.MULTILINE,
)
_NVIDIA_ENABLE_RE = re.compile(
    r"\bgpu\.nvidia\.enable\s*=\s*"
    r"(?:lib\.)?(?:mkDefault\s+|mkForce\s+)?true\b"
)
_NVIDIA_BLOCK_RE = re.compile(r"\bnvidia\s*=\s*\{(.*?)\}", re.DOTALL)
_NVIDIA_BLOCK_ENABLE_RE = re.compile(
    r"\benable\s*=\s*(?:lib\.)?(?:mkDefault\s+|mkForce\s+)?true\b"
)
_GPU_ENV_KEYS = {
    "LD_LIBRARY_PATH",
    "LIBGL_DRIVERS_PATH",
    "LIBVA_DRIVERS_PATH",
    "VDPAU_DRIVER_PATH",
    "VK_DRIVER_FILES",
    "VK_ICD_FILENAMES",
    "__EGL_VENDOR_LIBRARY_FILENAMES",
    "__EGL_EXTERNAL_PLATFORM_CONFIG_DIRS",
    "OCL_ICD_VENDORS",
}
_LEGACY_GPU_ENV_FILES = (
    "/etc/environment.d/90-linuxtoys-nix-graphics.conf",
    "/etc/profile.d/90-linuxtoys-nix-graphics.sh",
)
_NVIDIA_LIB_ROOTS = (
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/usr/lib",
    "/lib64",
    "/lib",
    "/usr/lib/aarch64-linux-gnu",
    "/lib/aarch64-linux-gnu",
)
_NVIDIA_LIB_PATTERNS = (
    "libGLX_nvidia.so*",
    "libEGL_nvidia.so*",
    "libnvidia-glcore.so*",
)
# Keep in sync with bundle_format in p3/libs/nix-gpu32.bash. Format 6 excludes
# the host VA-API/VDPAU loaders so the Nix application's patched copies search
# the bundle instead of the distribution's driver directories. It also drops
# nvidia-settings' GTK plugin (libnvidia-gtk3) and matches only exact core glibc
# SONAMEs, so dependencies such as libmount/libcairo/libcrypto are bundled.
_GPU32_BUNDLE_FORMAT = "6"
_GPU32_BUNDLE_ROOT = Path("/var/lib/linuxtoys/nix-graphics-32")
_GPU32_RUNTIME = Path("/run/opengl-driver-32")
_GPU32_SERVICE = Path("/etc/systemd/system/linuxtoys-nix-graphics.service")
# Current releases install the helper in LinuxToys' writable state directory
# because /usr is read-only on rpm-ostree systems (and newer atomic images may
# not provide the legacy /usr/local -> /var/usrlocal link at all). The legacy
# path stays accepted for installations created by earlier releases.
_GPU32_SCRIPT = Path("/var/lib/linuxtoys/nix-gpu32")
_GPU32_LEGACY_SCRIPT = Path("/usr/local/lib/linuxtoys/nix-gpu32")
_GPU32_SCRIPTS = (_GPU32_SCRIPT, _GPU32_LEGACY_SCRIPT)
_GPU_DRM_ROOT = Path("/sys/class/drm")
_GPU_OFFLOAD_STATE_RE = re.compile(
    r"^# LinuxToys GPU offload state: install=(\w+) card=(\S+)",
    re.MULTILINE,
)
_PCI_ADDRESS_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
_LOCK = threading.RLock()
_REFRESH_LOCK = threading.Lock()
_MUTATION_LOCK = threading.Lock()
_VALIDATED_SNAPSHOT = None
_FILTERED_EXTENSIONS = None
_FILTERED_SERVICES = None
_SERVICE_BACKUP_PATH = CACHE_DIR / "hidden-services.json"
_SERVICE_BACKUP_SCHEMA = 1
_CATALOG_WARMERS = []
# ``nix config show`` costs ~15-20 ms. The setup readiness check runs on the
# GTK thread every time the Nix category is entered, so cache the answer and
# invalidate it whenever the setup script is materialized.
_FLAKES_CACHE = {"executable": None, "value": None, "checked": 0.0}
_FLAKES_CACHE_TTL = 300.0
# The catalog's installed-state checks resolve the Nix client once per entry.
# PATH probing is expensive when repeated across tens of thousands of catalog
# rows, so remember the answer briefly; install flows invalidate it when they
# may have added the client mid-session. Home Manager lookup and the host scope
# probe share the same invalidation path because they are called per entry too.
_EXECUTABLE_CACHE = {"path": None, "checked": 0.0}
_EXECUTABLE_CACHE_TTL = 30.0
_HOME_MANAGER_BIN_CACHE = {
    "path": None,
    "checked": 0.0,
    "key": None,
}
_HOME_MANAGER_BIN_CACHE_TTL = 30.0
_SCOPES_CACHE = {"scopes": (), "checked": 0.0, "key": None}
_SCOPES_CACHE_TTL = 10.0
logger = logging.getLogger(__name__)


def invalidate_executable_cache():
    """Forget the discovered Nix client so a newly installed binary is seen."""
    _EXECUTABLE_CACHE.update({"path": None, "checked": 0.0})
    _HOME_MANAGER_BIN_CACHE.update({"path": None, "checked": 0.0, "key": None})
    _SCOPES_CACHE.update({"scopes": (), "checked": 0.0, "key": None})


def nix_executable():
    """Discover the Nix client without relying on a desktop session PATH."""
    now = time.monotonic()
    cached = _EXECUTABLE_CACHE
    if cached["checked"] and now - cached["checked"] < _EXECUTABLE_CACHE_TTL:
        return cached["path"]

    state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser(
        "~/.local/state"
    )
    candidates = [
        shutil.which("nix"),
        os.environ.get("NIX_BIN"),
        os.path.expanduser("~/.nix-profile/bin/nix"),
        os.path.expanduser("~/.local/state/nix/profile/bin/nix"),
        os.path.join(state_home, "nix/profiles/profile/bin/nix"),
        "/nix/var/nix/profiles/default/bin/nix",
        "/run/current-system/sw/bin/nix",
        "/usr/bin/nix",
    ]
    found = None
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            found = os.path.abspath(candidate)
            break
    _EXECUTABLE_CACHE.update({"path": found, "checked": now})
    return found


def auto_enabled():
    """Hosts where the Nix subsystem is enabled without a manual opt-in.

    NixOS and its derivatives ship Nix as their native package source, and
    GregOS includes Nix, Home Manager and the host GPU integration in the
    image. Those hosts keep the Nix catalog available even if the binary is
    temporarily missing from the current PATH.
    """
    if is_nixos():
        return True
    try:
        from .compat import is_gregos

        return bool(is_gregos())
    except Exception:
        return False


def enabled():
    # Presence is authoritative, exactly like Homebrew; the shared ISA policy
    # must also support the host before the Nix subsystem is offered. The
    # native Nix hosts (NixOS/derivatives and GregOS) are enabled by default.
    return bool(linux_arch()) and (nix_executable() is not None or auto_enabled())


def home_manager_bin():
    """Return the Home Manager CLI used by the active configuration, if any."""
    env_key = (
        os.environ.get("PATH", ""),
        os.environ.get("HOME", ""),
        os.environ.get("XDG_STATE_HOME", ""),
        os.environ.get("USER", ""),
        os.environ.get("LOGNAME", ""),
    )
    now = time.monotonic()
    cached = _HOME_MANAGER_BIN_CACHE
    if (
        cached["key"] == env_key
        and cached["checked"]
        and now - cached["checked"] < _HOME_MANAGER_BIN_CACHE_TTL
    ):
        return cached["path"]

    candidate = shutil.which("home-manager")
    if candidate:
        cached.update({"path": candidate, "checked": now, "key": env_key})
        return candidate
    state_home = Path(
        os.environ.get("XDG_STATE_HOME")
        or os.path.expanduser("~/.local/state")
    )
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    entries = [
        Path(os.path.expanduser("~/.nix-profile/bin/home-manager")),
        Path(os.path.expanduser("~/.local/state/nix/profile/bin/home-manager")),
        state_home / "nix/profiles/profile/bin/home-manager",
        state_home / "nix/profiles/home-manager/bin/home-manager",
        Path("/nix/var/nix/profiles/default/bin/home-manager"),
        Path("/run/current-system/sw/bin/home-manager"),
    ]
    if user:
        entries.append(
            Path(
                f"/nix/var/nix/profiles/per-user/{user}/profile/bin/home-manager"
            )
        )
    for entry in entries:
        if entry.is_file() and os.access(entry, os.X_OK):
            cached.update(
                {"path": os.fspath(entry), "checked": now, "key": env_key}
            )
            return cached["path"]
    cached.update({"path": None, "checked": now, "key": env_key})
    return None


def home_manager_available():
    return home_manager_bin() is not None


def is_nixos():
    """Return True on NixOS and NixOS derivatives (cached host probe)."""
    try:
        from .compat import is_nixos as host_is_nixos

        return host_is_nixos()
    except Exception:
        # /etc/nixos/configuration.nix is not a host marker: a plain Nix
        # install on another distribution can carry one for a cross-install.
        return os.path.exists("/etc/NIXOS")


def linux_arch():
    """Return the nixpkgs system of this host; empty on unsupported hosts.

    Nix itself understands many systems, but LinuxToys' architecture policy
    deliberately supports only x86_64 and aarch64. Returning an empty value
    (rather than silently claiming x86_64) keeps unsupported hosts from
    resolving or exporting a foreign package set.
    """
    try:
        from .architecture import label

        return f"{label('host')}-linux"
    except Exception:
        return ""


def scopes():
    """Available install scopes, user-level first."""
    if not enabled():
        return []
    now = time.monotonic()
    env_key = (
        os.environ.get("HOME", ""),
        os.environ.get("XDG_STATE_HOME", ""),
        os.environ.get("PATH", ""),
    )
    cached = _SCOPES_CACHE
    if (
        cached["key"] == env_key
        and cached["checked"]
        and now - cached["checked"] < _SCOPES_CACHE_TTL
    ):
        return list(cached["scopes"])

    paths = active_paths()
    result = []
    if home_manager_available() and paths["home"]["resolved"]:
        result.append("home-manager")
    if is_nixos() and paths["system"]["resolved"]:
        result.append("system")
    cached.update({"scopes": tuple(result), "checked": now, "key": env_key})
    return result


def availability_fingerprint():
    paths = active_paths()
    return (
        nix_executable(),
        home_manager_available(),
        is_nixos(),
        paths["home"]["dir"],
        paths["home"]["config"],
        paths["home"]["module"],
        paths["home"]["resolved"],
        paths["system"]["dir"],
        paths["system"]["config"],
        paths["system"]["module"],
        paths["system"]["resolved"],
    )


def catalog_metadata():
    """Return the API category map used to distribute Nix packages.

    Packages the Nix Software API places in a proper application category are
    folded into the matching LinuxToys category on every host, not only on
    NixOS. Unmatched packages still fall back to the standalone Nix Packages
    category. The boolean is the Rust classification switch: it stays enabled
    so the category map is always consulted, while host-wide source preference
    is decided separately from the host compatibility keys.
    """
    try:
        from . import nix_metadata

        categories = nix_metadata.index_category_map()
    except Exception:
        categories = {}
    return categories, True


def _path_state(path):
    try:
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None


def fingerprint():
    return json.dumps(
        {
            "executable": nix_executable(),
            "arch": linux_arch(),
            "raw": _path_state(RAW_PATH),
            "binary": _path_state(RAW_PATH.with_suffix(".bin")),
            "scopes": scopes(),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _snapshot_system(path=None):
    """Read the nixpkgs system prefix from the start of a search snapshot.

    The snapshot emits keys such as ``legacyPackages.aarch64-linux.firefox``.
    All rows in one snapshot share the evaluated system, so the first key is
    enough. An empty result means the format was not recognized; callers keep
    the Rust snapshot validation as the authority in that case.
    """
    target = Path(path) if path is not None else RAW_PATH
    try:
        with target.open("rb") as handle:
            head = handle.read(8192)
    except OSError:
        return ""
    match = re.search(rb"legacyPackages\.([A-Za-z0-9_-]+)\.", head)
    return match.group(1).decode("ascii", "replace") if match else ""


def _snapshot_schema(path=None):
    """Read the LinuxToys snapshot schema marker written by the evaluator."""
    target = Path(path) if path is not None else RAW_PATH
    try:
        with target.open("rb") as handle:
            head = handle.read(16384)
    except OSError:
        return 0
    marker = re.escape(_SNAPSHOT_MARKER.encode("ascii"))
    match = re.search(
        rb'"' + marker + rb'"\s*:\s*\{[^{}]*?"schema"\s*:\s*(\d+)',
        head,
    )
    return int(match.group(1)) if match else 0


def valid_snapshot():
    """Validate the cached nixpkgs snapshot on a worker."""
    global _VALIDATED_SNAPSHOT
    expected_system = linux_arch()
    if not expected_system:
        return False
    try:
        stat = RAW_PATH.stat()
        token = (
            os.fspath(RAW_PATH),
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            expected_system,
        )
        if _VALIDATED_SNAPSHOT == token:
            return True
        if not 0 < stat.st_size <= MAX_BYTES:
            return False
        snapshot_system = _snapshot_system()
        if snapshot_system and snapshot_system != expected_system:
            return False
        if _catalog_rs.nix_snapshot_valid(os.fspath(RAW_PATH), MAX_BYTES):
            _VALIDATED_SNAPSHOT = token
            return True
        return False
    except (OSError, ValueError, UnicodeError):
        return False


def cached_path():
    """Return valid local metadata; never download. Call on a worker."""
    return RAW_PATH if enabled() and valid_snapshot() else None


def binary_snapshot_available():
    """Cheap UI readiness check; the Rust loader rebuilds stale binaries."""
    expected_system = linux_arch()
    if not expected_system or not enabled():
        return False
    with _LOCK:
        snapshot_system = _snapshot_system()
        if snapshot_system and snapshot_system != expected_system:
            return False
        try:
            source = RAW_PATH.stat()
            binary = RAW_PATH.with_suffix(".bin").stat()
            return source.st_size > 0 and binary.st_size > 0 and binary.st_mtime_ns >= source.st_mtime_ns
        except OSError:
            return False


def needs_refresh():
    if not enabled():
        return False
    if not valid_snapshot():
        return True
    # Refresh once when an older snapshot lacks broken/deprecated metadata.
    if _snapshot_schema() < SNAPSHOT_SCHEMA:
        return True
    try:
        return time.time() - RAW_PATH.stat().st_mtime >= MAX_AGE
    except OSError:
        return True


def _snapshot_expression(system):
    return (
        _NIX_SNAPSHOT_EXPRESSION
        .replace("__SYSTEM__", system)
        .replace("__SNAPSHOT_MARKER__", _SNAPSHOT_MARKER)
        .replace("__SNAPSHOT_SCHEMA__", str(SNAPSHOT_SCHEMA))
    )


def _nix_snapshot_command(executable, system):
    return [
        executable,
        "--extra-experimental-features",
        "nix-command flakes",
        "eval",
        "--json",
        f"nixpkgs#legacyPackages.{system}",
        "--apply",
        _snapshot_expression(system),
    ]


def register_catalog_warmer(callback):
    """Register a callback that warms a derived catalog after a snapshot warmup.

    GUI/AppStream callers register their Rust runtime-catalog warmer here
    without making the core catalog module import a GTK-facing module.
    """
    if callback not in _CATALOG_WARMERS:
        _CATALOG_WARMERS.append(callback)


def _build_candidate_binary(path):
    """Build the Rust compact binary catalog beside a candidate snapshot."""
    try:
        categories, nixos = catalog_metadata()
        _catalog_rs.NixCatalog(
            os.fspath(path),
            scopes(),
            json.dumps(
                categories,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            nixos,
        )
    except Exception as error:
        logger.warning("Could not build Nix binary catalog for candidate: %s", error)
        return False
    try:
        return path.with_suffix(".bin").stat().st_size > 0
    except OSError:
        return False


def _publish_snapshot_candidate(candidate_raw):
    """Atomically publish a fully prepared snapshot candidate.

    The old raw snapshot and compact binary stay in place until the candidate
    has been evaluated, filtered and compacted. Readers that race the tiny
    publish window still see a valid raw snapshot.
    """
    global _VALIDATED_SNAPSHOT, _FILTERED_EXTENSIONS, _FILTERED_SERVICES
    candidate_bin = candidate_raw.with_suffix(".bin")
    with _MUTATION_LOCK:
        with _LOCK:
            os.replace(os.fspath(candidate_raw), os.fspath(RAW_PATH))
            os.replace(os.fspath(candidate_bin), os.fspath(RAW_PATH.with_suffix(".bin")))
            _VALIDATED_SNAPSHOT = None
            _FILTERED_EXTENSIONS = None
            _FILTERED_SERVICES = None
            _CATALOG_CACHE["key"] = None
            _CATALOG_CACHE["catalog"] = None


def _derived_cache_paths():
    """Return files owned by the derived Nix discovery caches."""
    from . import nix_extensions, nix_hardware, nix_services

    return (
        nix_extensions.EXTENSIONS_PATH,
        nix_services.SERVICES_PATH,
        nix_services.SERVICES_BINARY_PATH,
        nix_hardware.HARDWARE_PATH,
        _SERVICE_BACKUP_PATH,
    )


def _snapshot_derived_files():
    """Capture derived cache files so a failed candidate keeps old metadata."""
    saved = {}
    for path in _derived_cache_paths():
        try:
            stat = path.stat()
            saved[path] = (path.read_bytes(), stat.st_mode, stat.st_atime_ns, stat.st_mtime_ns)
        except OSError:
            saved[path] = None
    return saved


def _restore_derived_files(saved):
    """Restore previously captured derived cache files and invalidate caches."""
    for path, entry in saved.items():
        try:
            if entry is None:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            data, mode, atime_ns, mtime_ns = entry
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                fd, temporary = tempfile.mkstemp(
                    dir=path.parent, prefix=f".{path.name}.", suffix=".restore"
                )
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary, mode & 0o777)
                os.replace(temporary, path)
                temporary = None
                os.utime(path, ns=(atime_ns, mtime_ns))
            finally:
                if temporary:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
        except Exception:
            pass
    try:
        from . import nix_extensions, nix_hardware, nix_services

        with nix_extensions._LOCK:
            nix_extensions._CACHE.update(
                {"path": None, "mtime": None, "capabilities": {}}
            )
        with nix_services._LOCK:
            nix_services._CACHE.update(
                {"path": None, "mtime": None, "services": {}}
            )
            nix_services._RUST_CACHE.update({"key": None, "catalog": None})
            nix_services._ENTRY_CACHE.update(
                {"path": None, "mtime": None, "scopes": (), "entries": ()}
            )
        with nix_hardware._LOCK:
            nix_hardware._CACHE.update(
                {"path": None, "mtime": None, "hardware": {}}
            )
            nix_hardware._ENTRY_CACHE.update(
                {"path": None, "mtime": None, "entries": ()}
            )
    except Exception:
        pass


def _prepare_candidate(payload_path):
    """Run derived discovery and filtering against a staged snapshot copy."""
    candidate = Path(payload_path)
    try:
        from . import nix_extensions

        nix_extensions.load_or_refresh(snapshot_path=candidate)
    except Exception as error:
        logger.warning("Nix extension discovery failed: %s", error)
    try:
        from . import nix_services

        nix_services.load_or_refresh(snapshot_path=candidate)
    except Exception as error:
        logger.warning("Nix service discovery failed: %s", error)
    try:
        from . import nix_hardware

        nix_hardware.load_or_refresh(force=True)
    except Exception as error:
        logger.warning("Nix hardware discovery failed: %s", error)
    try:
        filter_unavailable_services(path=candidate)
    except Exception as error:
        logger.warning(
            "Could not remove incompatible Nix service packages: %s", error
        )
    if not _build_candidate_binary(candidate):
        raise RuntimeError("Could not build Nix binary catalog")
    # Filtering rewrites the candidate after the discovery caches were
    # written. Keep those caches newer than the published snapshot so
    # readiness checks do not re-run discovery immediately after publish.
    for path in _derived_cache_paths()[:4]:
        try:
            if path.exists():
                os.utime(path, None)
        except OSError:
            pass
    return candidate


def _ensure_binary_snapshot(path=None):
    """Rebuild the compact binary if a standalone filter changed RAW_PATH."""
    try:
        if binary_snapshot_available():
            return
        with _LOCK:
            _CATALOG_CACHE["key"] = None
            _CATALOG_CACHE["catalog"] = None
        _catalog()
    except Exception:
        pass


def _warm_binary_snapshot(path=None):
    """Build and cache the compact Rust catalog from a validated snapshot.

    Building the catalog is the same work the first category view used to do
    on the GTK thread. Doing it here (startup/refresh workers) also populates
    ``_CATALOG_CACHE`` so the first UI lookup reuses the loaded catalog.
    """
    try:
        if not binary_snapshot_available():
            # A missing/stale compact cache must be rebuilt even when the
            # in-memory catalog still matches the source metadata.
            _CATALOG_CACHE["key"] = None
            _CATALOG_CACHE["catalog"] = None
        if _catalog() is None:
            return
        for warmer in tuple(_CATALOG_WARMERS):
            try:
                warmer()
            except Exception:
                pass
    except Exception:
        pass


_ASYNC_REFRESH_LOCK = threading.Lock()
_ASYNC_REFRESH_STATE = {"running": False, "pending": False}


def refresh_all_async(force=False, callback=None):
    """Refresh packages, extensions and services without blocking startup.

    The AppStream starter owns the synchronous Nix seed only on NixOS, where
    Nixpkgs is the native package source. Every other host (and all follow-up
    refreshes) enters here after the first usable UI is published, so package
    evaluation and service discovery cannot delay it. Concurrent requests are
    coalesced into one follow-up run.
    """
    # A just-enabled subsystem or a newly installed client must not be hidden
    # by an earlier discovery result.
    invalidate_executable_cache()
    if not enabled():
        return False
    with _ASYNC_REFRESH_LOCK:
        if _ASYNC_REFRESH_STATE["running"]:
            _ASYNC_REFRESH_STATE["pending"] = True
            return False
        _ASYNC_REFRESH_STATE["running"] = True

    def worker():
        while True:
            path = None
            try:
                path = load_or_refresh(force=force)
            except Exception as error:
                logger.warning("Nix catalog background refresh failed: %s", error)
            if path is not None:
                # Warm the setup readiness probe too; otherwise the first Nix
                # category entry spawns ``nix config show`` on the GTK thread.
                try:
                    _flakes_enabled()
                except Exception:
                    pass
            if callback is not None:
                try:
                    callback(path is not None)
                except Exception:
                    pass
            with _ASYNC_REFRESH_LOCK:
                if _ASYNC_REFRESH_STATE["pending"]:
                    _ASYNC_REFRESH_STATE["pending"] = False
                    continue
                _ASYNC_REFRESH_STATE["running"] = False
                break

    threading.Thread(
        target=worker,
        daemon=True,
        name="linuxtoys-nix-catalog-refresh",
    ).start()
    return True


def load_or_refresh(force=False):
    """Fetch the nixpkgs package list only while Nix is present.

    The previous valid snapshot is retained when a refresh fails, so a transient
    network/registry problem never empties the Nix category. A refresh is also
    when a Nix installed since the last snapshot should become visible, so the
    cached discovery result is discarded first.
    """
    invalidate_executable_cache()
    if not enabled():
        return None
    if not _REFRESH_LOCK.acquire(blocking=False):
        # Another refresh owns the transaction. With a published catalog the
        # UI can keep using it immediately; without one, wait for the current
        # refresh instead of failing the first-open spinner.
        existing = cached_path()
        if existing is not None:
            return existing
        _REFRESH_LOCK.acquire()
    temporary = None
    candidate = None
    derived_backup = None
    refreshed_snapshot = False
    try:
        try:
            fresh = not needs_refresh()
        except OSError:
            fresh = False
        if force or not fresh:
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(
                    dir=CACHE_DIR, prefix="packages-", suffix=".json"
                )
                executable = nix_executable()
                if not executable:
                    return None
                expected_system = linux_arch()
                if not expected_system:
                    return None
                environment = {
                    **os.environ,
                    "NIX_CONFIG": (
                        (os.environ.get("NIX_CONFIG", "") + "\n")
                        if os.environ.get("NIX_CONFIG")
                        else ""
                    )
                    + "extra-experimental-features = nix-command flakes\n",
                    "LC_ALL": "C",
                }
                with os.fdopen(fd, "wb") as handle:
                    result = subprocess.run(
                        _nix_snapshot_command(executable, expected_system),
                        stdout=handle,
                        stderr=subprocess.PIPE,
                        timeout=SEARCH_TIMEOUT,
                        check=False,
                        env=environment,
                    )
                if result.returncode:
                    detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
                    raise RuntimeError(
                        detail[-1] if detail else "nix package evaluation failed"
                    )
                size = os.path.getsize(temporary)
                if not 0 < size <= MAX_BYTES:
                    raise ValueError("Nix package metadata is empty or too large")
                if not _catalog_rs.nix_snapshot_valid(temporary, MAX_BYTES):
                    raise ValueError("Invalid Nix package metadata")
                snapshot_system = _snapshot_system(temporary)
                if not expected_system or (
                    snapshot_system and snapshot_system != expected_system
                ):
                    raise ValueError(
                        "Nix package metadata was generated for a different architecture"
                    )
                if not enabled():
                    return None
                candidate = Path(temporary)
                temporary = None
                derived_backup = _snapshot_derived_files()
                _prepare_candidate(candidate)
                _publish_snapshot_candidate(candidate)
                candidate = None
                derived_backup = None
                refreshed_snapshot = True
            except Exception as error:
                if derived_backup is not None:
                    _restore_derived_files(derived_backup)
                    derived_backup = None
                logger.warning(
                    "Nix package list refresh failed; retaining cached data: %s", error
                )
        path = cached_path()
        if path is not None:
            if not refreshed_snapshot:
                # Extension/service discovery is much cheaper than the package
                # snapshot but still a Nix evaluation. Refresh it alongside the
                # catalog so app pages opened from any category already have
                # their Extensions/Services tabs. Standalone filters may rewrite
                # RAW_PATH; rebuild its compact cache immediately so UI checks
                # never wait for the next long discovery pass.
                try:
                    from . import nix_extensions

                    nix_extensions.load_or_refresh()
                    _ensure_binary_snapshot(path)
                except Exception as error:
                    logger.warning("Nix extension discovery failed: %s", error)
                try:
                    from . import nix_services

                    nix_services.load_or_refresh()
                    _ensure_binary_snapshot(path)
                except Exception as error:
                    logger.warning("Nix service discovery failed: %s", error)
                try:
                    from . import nix_hardware

                    nix_hardware.load_or_refresh()
                except Exception as error:
                    logger.warning("Nix hardware discovery failed: %s", error)
                try:
                    filter_unavailable_services()
                    _ensure_binary_snapshot(path)
                except Exception as error:
                    logger.warning(
                        "Could not remove incompatible Nix service packages: %s",
                        error,
                    )
            # Warm the runtime catalog used by category views so the first Nix
            # entry is decode-only.
            _warm_binary_snapshot(path)
        return path
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        if candidate is not None:
            for leftover in (candidate, candidate.with_suffix(".bin")):
                try:
                    leftover.unlink()
                except OSError:
                    pass
        _REFRESH_LOCK.release()


def _query_flakes_enabled(executable):
    """Ask Nix whether the flakes experimental feature is enabled."""
    for args in (["config", "show", "experimental-features"], ["show-config"]):
        try:
            result = subprocess.run(
                [executable, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode:
            continue
        if args[0] == "show-config":
            for line in result.stdout.splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "experimental-features":
                    return "flakes" in value.split()
            continue
        values = result.stdout.replace(",", " ").split()
        return "flakes" in values
    return False


def _invalidate_flakes_cache():
    _FLAKES_CACHE.update(
        {"executable": None, "value": None, "checked": 0.0}
    )


def _flakes_enabled():
    executable = nix_executable()
    if not executable:
        return False
    now = time.time()
    cached = _FLAKES_CACHE
    if (
        cached["value"] is not None
        and cached["executable"] == executable
        and now - cached["checked"] < _FLAKES_CACHE_TTL
    ):
        return bool(cached["value"])
    value = _query_flakes_enabled(executable)
    cached.update(
        {"executable": executable, "value": value, "checked": time.time()}
    )
    return value


def _unfree_enabled():
    if os.environ.get("NIXPKGS_ALLOW_UNFREE") in ("1", "true", "yes"):
        return True
    marker = _CACHE_ROOT / "linuxtoys" / "nix" / "allow-unfree"
    try:
        if marker.read_text(encoding="utf-8").strip() == "1":
            return True
    except OSError:
        pass
    candidates = [
        home_module_path(),
        system_module_path(),
        Path(os.path.expanduser("~/.config/nixpkgs/config.nix")),
        home_config_dir() / "home.nix",
        home_config_dir() / "flake.nix",
        Path("/etc/nixos/configuration.nix"),
    ]
    home_config = home_config_file()
    if home_config is not None:
        candidates.append(home_config)
    system_config = system_config_file()
    if system_config is not None:
        candidates.append(system_config)
    pattern = re.compile(r"allowUnfree\s*=\s*true")
    for candidate in candidates:
        try:
            if pattern.search(candidate.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


def gpu_setup_required():
    """Whether this host needs Home Manager's non-NixOS GPU integration.

    NixOS already exposes /run/opengl-driver, and gregOS installs its own
    kernel-matched driver stack there. Every other host uses the genericLinux
    GPU target when Home Manager manages Nix packages.
    """
    if not enabled() or is_nixos():
        return False
    try:
        from .compat import is_gregos

        if is_gregos():
            return False
    except Exception:
        pass
    return True


def _gpu_config_paths():
    home_dir = home_config_dir()
    paths = [
        home_module_path(),
        home_dir / "home.nix",
        home_dir / "default.nix",
        home_dir / "flake.nix",
    ]
    home_config = home_config_file()
    if home_config is not None:
        paths.append(home_config)
    seen = set()
    for path in paths:
        key = os.fspath(path)
        if key in seen:
            continue
        seen.add(key)
        yield path


def gpu_configured():
    """Whether the Home Manager configuration enables genericLinux GPU support."""
    if not gpu_setup_required():
        return True
    for path in _gpu_config_paths():
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if _GPU_ENABLE_RE.search(line):
                return True
        if _GPU_BLOCK_ENABLE_RE.search(content):
            return True
    return False


def _nvidia_module_path() -> Path:
    """The generated module carrying the pinned proprietary driver values."""
    return home_module_path().parent / "linuxtoys-nvidia.nix"


# Releases before the module-shape fix joined the generated values with
# `} // lib.optionalAttrs (options ? ...)`. Home Manager then forces the option
# set while collecting the module result and aborts with infinite recursion.
_GPU_MODULE_LEGACY = "lib.optionalAttrs (options ?"


def _gpu_module_legacy(path: Path) -> bool:
    """Whether a generated GPU module still has the recursive join shape."""
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _GPU_MODULE_LEGACY in content


def _nvidia_module_version() -> str:
    try:
        content = _nvidia_module_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = _NVIDIA_STATE_RE.search(content)
    version = match.group(1) if match else ""
    return version if _NVIDIA_VERSION_RE.fullmatch(version) else ""


def _user_nvidia_configured() -> bool:
    """Whether a user-maintained configuration enables the nvidia target."""
    module = _nvidia_module_path()
    for path in _gpu_config_paths():
        if os.fspath(path) == os.fspath(module):
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if _NVIDIA_ENABLE_RE.search(line):
                return True
        cleaned = "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith("#")
        )
        for block in _NVIDIA_BLOCK_RE.findall(cleaned):
            if _NVIDIA_BLOCK_ENABLE_RE.search(block):
                return True
    return False


def _host_nvidia_userspace() -> bool:
    """Whether the proprietary NVIDIA userspace stack is installed."""
    roots = _NVIDIA_LIB_ROOTS
    override = os.environ.get("LINUXTOYS_NIX_NVIDIA_LIB_DIRS", "")
    if override:
        roots = tuple(entry for entry in override.split(":") if entry)
    for root in roots:
        directory = Path(root)
        if not directory.is_dir():
            continue
        for pattern in _NVIDIA_LIB_PATTERNS:
            try:
                if any(directory.glob(pattern)):
                    return True
            except OSError:
                continue
    return False


def _host_nvidia_driver_version() -> str:
    """Exact host driver version (Home Manager's nvidia.version format)."""
    override = os.environ.get("LINUXTOYS_NIX_NVIDIA_VERSION", "").strip()
    if override:
        return override if _NVIDIA_VERSION_RE.fullmatch(override) else ""
    try:
        text = Path("/proc/driver/nvidia/version").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        text = ""
    if text:
        match = re.search(r"Kernel Module\s+([0-9][0-9.]*)", text)
        if match:
            version = match.group(1).rstrip(".")
            if _NVIDIA_VERSION_RE.fullmatch(version):
                return version
    binary = None
    for candidate in ("/usr/bin/nvidia-smi", "/usr/sbin/nvidia-smi"):
        if os.access(candidate, os.X_OK):
            binary = candidate
            break
    if binary is None:
        binary = shutil.which("nvidia-smi")
    if binary is None:
        return ""
    try:
        result = subprocess.run(
            [
                binary,
                "--query-gpu=driver_version",
                "--format=csv,noheader",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    lines = (result.stdout or "").splitlines()
    version = lines[0].strip() if lines else ""
    return version if _NVIDIA_VERSION_RE.fullmatch(version) else ""


def _home_manager_supports_nvidia() -> bool:
    """targets.genericLinux.gpu.nvidia exists since Home Manager 25.11."""
    binary = home_manager_bin()
    if binary is None:
        return False
    try:
        result = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.search(r"([0-9]+)\.([0-9]+)", (result.stdout or "") + (result.stderr or ""))
    if match is None:
        return False
    return (int(match.group(1)), int(match.group(2))) >= (25, 11)


def nvidia_setup_ready() -> bool:
    """Whether the generated NVIDIA pin matches the host and is effective."""
    configured = _nvidia_module_version()
    if _user_nvidia_configured():
        return True
    mode = os.environ.get("LINUXTOYS_NIX_NVIDIA", "auto").strip().lower()
    if mode in ("0", "false", "no"):
        return not configured
    if not _host_nvidia_userspace() and mode != "1":
        return not configured
    if not _home_manager_supports_nvidia():
        return not configured
    host_version = _host_nvidia_driver_version()
    if not host_version:
        # The userspace stack is installed but no loaded module/driver version
        # is available (for example an Optimus laptop currently on the iGPU).
        # Treat the current state as valid so setup does not loop.
        return True
    if not configured:
        return False
    return host_version == configured


def _drm_gpu_inventory():
    """Return the DRM GPUs (one entry per PCI device), primary first.

    ``/sys/class/drm/cardN/device`` is the PCI device behind a DRM card. The
    inventory is used only for PRIME offloading: it must not count connector
    nodes (``card0-eDP-1``) as separate GPUs.
    """
    cards = []
    seen = set()
    try:
        entries = sorted(
            (entry for entry in _GPU_DRM_ROOT.glob("card[0-9]*")
             if re.fullmatch(r"card[0-9]+", entry.name)),
            key=lambda entry: int(entry.name[4:]),
        )
    except OSError:
        return cards
    for card in entries:
        device = card / "device"
        try:
            pci = device.resolve().name
            vendor = (device / "vendor").read_text(
                encoding="utf-8", errors="replace"
            ).strip().lower()
            device_id = (device / "device").read_text(
                encoding="utf-8", errors="replace"
            ).strip().lower()
        except (OSError, RuntimeError):
            continue
        if not pci or pci in seen:
            continue
        connected = 0
        try:
            connectors = _GPU_DRM_ROOT.glob(f"{card.name}-*/status")
            for status in connectors:
                try:
                    if status.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip() == "connected":
                        connected += 1
                except OSError:
                    continue
        except OSError:
            pass
        seen.add(pci)
        cards.append(
            {
                "name": card.name,
                "pci": pci,
                "vendor": vendor,
                "device": device_id,
                "nvidia": vendor == "0x10de",
                "connected": connected,
            }
        )
    return cards


def gpu_offload_profile():
    """Return the PRIME offload profile for a multi-GPU host, or ``None``.

    The profile is the Home Manager ``targets.genericLinux.nixGL.prime`` pair:
    ``install`` is ``nvidia`` (proprietary Nvidia secondary) or ``mesa``, and
    ``card`` is the secondary PCI bus id in Mesa's ``DRI_PRIME`` format.
    """
    cards = _drm_gpu_inventory()
    if len(cards) < 2:
        return None

    # The GPU with a connected connector is the one driving the session; card0
    # is the fallback for headless/PRIME-only systems.
    primary = next((card for card in cards if card["connected"] > 0), cards[0])
    others = [card for card in cards if card["pci"] != primary["pci"]]
    if not others:
        return None

    proprietary_nvidia = _host_nvidia_userspace()
    nvidia_integration = bool(_nvidia_module_version()) or _user_nvidia_configured()
    nvidia_others = [card for card in others if card["nvidia"]]
    non_nvidia_others = [card for card in others if not card["nvidia"]]

    secondary = None
    install = "mesa"
    if nvidia_others and proprietary_nvidia:
        if nvidia_integration:
            secondary = nvidia_others[0]
            install = "nvidia"
        elif non_nvidia_others:
            secondary = non_nvidia_others[0]
        else:
            # The only offload target needs a Nix Nvidia driver that this Home
            # Manager configuration does not provide; do not generate a script
            # that would force the Nvidia vendor against a Mesa-only tree.
            return None
    else:
        # Prefer a non-Nvidia secondary when Nvidia is the primary GPU; for
        # nouveau/AMD/Intel the Mesa DRI_PRIME route is correct.
        secondary = (non_nvidia_others or others)[0]
        if secondary["nvidia"] and proprietary_nvidia and nvidia_integration:
            install = "nvidia"

    card = "1"
    if _PCI_ADDRESS_RE.fullmatch(secondary["pci"]):
        card = "pci-" + secondary["pci"].replace(":", "_").replace(".", "_")
    return {"install": install, "card": card}


def gpu_offload_module_path() -> Path:
    return home_module_path().parent / "linuxtoys-gpu-offload.nix"


def _gpu_offload_module_state():
    try:
        content = gpu_offload_module_path().read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return ("", "")
    match = _GPU_OFFLOAD_STATE_RE.search(content)
    if match is None:
        return ("", "")
    return (match.group(1), match.group(2))


def _user_gpu_offload_configured() -> bool:
    """Whether a user-maintained config sets the PRIME offload script."""
    for path in _gpu_config_paths():
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            if line.lstrip().startswith("#"):
                continue
            if re.search(r"nixGL\.prime\.installScript\s*=", line):
                return True
        cleaned = "\n".join(
            line for line in content.splitlines() if not line.lstrip().startswith("#")
        )
        if re.search(
            r"nixGL\s*=\s*\{.*?\bprime\b.*?installScript",
            cleaned,
            re.DOTALL,
        ):
            return True
        for block in re.finditer(r"nixGL\s*=\s*\{(.*?)\n\s*\};", cleaned, re.DOTALL):
            body = block.group(1)
            if "prime" in body and "installScript" in body:
                return True
        for block in re.finditer(
            r"nixGL\.prime\s*=\s*\{(.*?)\n\s*\};", cleaned, re.DOTALL
        ):
            if "installScript" in block.group(1):
                return True
    return False


def _gpu_offload_imported() -> bool:
    try:
        content = home_module_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "./linuxtoys-gpu-offload.nix" in content


def gpu_offload_ready() -> bool:
    """Whether the generated PRIME offload block matches the current GPUs."""
    if _user_gpu_offload_configured():
        return True
    profile = gpu_offload_profile()
    install, card = _gpu_offload_module_state()
    if profile is None:
        return not install
    if not _gpu_offload_imported():
        return False
    return install == profile["install"] and card == profile["card"]


def nix_gpu_env_polluted() -> bool:
    """Whether a legacy LinuxToys host-wide Nix graphics environment exists."""
    root = os.environ.get("LINUXTOYS_NIX_GPU_ENV_ROOT", "")
    for relative in _LEGACY_GPU_ENV_FILES:
        if Path(root + relative).exists():
            return True
    environment = Path(root + "/etc/environment")
    try:
        lines = environment.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() not in _GPU_ENV_KEYS:
            continue
        for entry in value.split(":"):
            if entry.startswith("/run/opengl-driver"):
                return True
    return False


def _elf32(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(5) == b"\x7fELF\x01"
    except OSError:
        return False


def _host_has_32bit_graphics() -> bool:
    """Whether the host has usable 32-bit graphics drivers for the bundle."""
    icd_dir = Path("/usr/share/vulkan/icd.d")
    try:
        if any(icd_dir.glob("*.i686.json")) or any(icd_dir.glob("*.x86.json")):
            return True
    except OSError:
        pass
    for root in (
        "/usr/lib/i386-linux-gnu",
        "/usr/lib32",
        "/usr/lib",
        "/lib",
    ):
        directory = Path(root)
        if not directory.is_dir():
            continue
        for pattern in ("libvulkan_*.so*", "libGLX_*.so*", "libEGL_*.so*"):
            if any(_elf32(candidate) for candidate in directory.glob(pattern)):
                return True
    return False


def gpu32_setup_required():
    """Whether the non-NixOS host needs the 32-bit Nix GPU complement."""
    if not gpu_setup_required():
        return False
    if os.uname().machine != "x86_64":
        return False
    return _host_has_32bit_graphics()


def _gpu32_service_script():
    """Return the installed helper referenced by the boot service, if any.

    The readiness check must agree with the helper's own ``status`` command:
    a unit pointing at a missing script is not a working installation even
    when another copy happens to exist elsewhere.
    """
    try:
        content = _GPU32_SERVICE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        if not line.startswith("ExecStart="):
            continue
        for candidate in _GPU32_SCRIPTS:
            if candidate.is_file() and str(candidate) in line:
                return candidate
    return None


def gpu32_setup_ready():
    """Whether the 32-bit bundle, service and runtime mount are installed."""
    try:
        raw_format = (_GPU32_BUNDLE_ROOT / ".format").read_text(
            encoding="utf-8", errors="replace"
        )
        format_ok = raw_format.strip() == _GPU32_BUNDLE_FORMAT
    except OSError:
        format_ok = False
    return (
        (_GPU32_RUNTIME / "libs.list").is_file()
        and _GPU32_SERVICE.is_file()
        and _gpu32_service_script() is not None
        and format_ok
    )


def gpu_setup_ready():
    """Whether the 64-bit and 32-bit non-NixOS GPU integrations are present."""
    if not gpu_setup_required():
        return True
    if not (gpu_configured() and os.path.exists("/run/opengl-driver")):
        return False
    if _gpu_module_legacy(_nvidia_module_path()) or _gpu_module_legacy(
        gpu_offload_module_path()
    ):
        return False
    if nix_gpu_env_polluted():
        return False
    if not nvidia_setup_ready():
        return False
    if not gpu_offload_ready():
        return False
    return not gpu32_setup_required() or gpu32_setup_ready()


def zoneinfo_setup_required():
    """Whether this host needs the /etc/zoneinfo compatibility link.

    Nix packages' bubblewrap wrappers bind /etc/zoneinfo, but some
    distributions keep tzdata only under /usr/share/zoneinfo. NixOS provides
    the path itself, and gregOS ships it in the image.
    """
    if not enabled() or is_nixos():
        return False
    try:
        from .compat import is_gregos

        if is_gregos():
            return False
    except Exception:
        pass
    return _ZONEINFO_SOURCE.is_dir()


def zoneinfo_configured():
    """Whether /etc/zoneinfo exists (as a file, directory or symlink)."""
    if not zoneinfo_setup_required():
        return True
    return os.path.lexists(_ZONEINFO_LINK)


_NIX_GC_MARKER = "systemd.user.services.nix-gc.Service.ExecStart"


def maintenance_setup_required():
    """Whether LinuxToys should manage non-NixOS Nix generation cleanup.

    GregOS ships a Home Manager configuration with a weekly ``nix.gc`` job, so
    the image already owns generation cleanup there.
    """
    if not enabled() or is_nixos():
        return False
    try:
        from .compat import is_gregos

        if is_gregos():
            return False
    except Exception:
        pass
    return True


def maintenance_configured():
    """Whether the module has the cleanup service and its nix.package."""
    if not maintenance_setup_required():
        return True
    script = Path(os.path.expanduser("~/.local/share/linuxtoys/nix-gc.sh"))
    if not script.is_file():
        return False
    try:
        content = home_module_path().read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return False
    external = nix_paths.nix_user_conf_is_external()
    if _NIX_GC_MARKER not in content:
        return False
    package_marker = bool(_NIX_PACKAGE_RE.search(content))
    if external:
        return not package_marker
    return package_marker


def setup_status():
    """Return the first-click readiness report used by the setup dialog."""
    flakes = _flakes_enabled()
    unfree = _unfree_enabled()
    home_manager = home_manager_available()
    system = is_nixos()
    paths = active_paths()
    home_path = paths["home"]
    system_path = paths["system"]
    home_backend = bool(home_manager and home_path["resolved"])
    system_backend = bool(system and system_path["resolved"])
    gpu_required = gpu_setup_required()
    gpu32_required = gpu32_setup_required()
    gpu32 = gpu32_setup_ready() if gpu32_required else True
    gpu = gpu_setup_ready() if gpu_required else True
    zoneinfo_required = zoneinfo_setup_required()
    zoneinfo = zoneinfo_configured() if zoneinfo_required else True
    maintenance_required = maintenance_setup_required()
    maintenance = maintenance_configured() if maintenance_required else True
    return {
        "nix": bool(nix_executable()),
        "flakes": flakes,
        "unfree": unfree,
        "home_manager": home_manager,
        "home_manager_resolved": bool(home_path["resolved"]),
        "home_manager_dir": home_path["dir"],
        "home_manager_config": home_path["config"],
        "home_manager_module": home_path["module"],
        "system": system,
        "system_resolved": bool(system_path["resolved"]),
        "system_dir": system_path["dir"],
        "system_config": system_path["config"],
        "system_module": system_path["module"],
        "gpu_required": gpu_required,
        "gpu": gpu,
        "gpu32_required": gpu32_required,
        "gpu32": gpu32,
        "zoneinfo_required": zoneinfo_required,
        "zoneinfo": zoneinfo,
        "maintenance_required": maintenance_required,
        "maintenance": maintenance,
        "backend": home_backend or system_backend,
        "ready": bool(
            nix_executable() and flakes and (home_backend or system_backend)
        ),
    }


def setup_missing(status=None):
    status = status or setup_status()
    missing = []
    if not status["flakes"]:
        missing.append("flakes")
    if not status["unfree"]:
        missing.append("unfree")
    home_backend = bool(
        status["home_manager"]
        and status.get("home_manager_resolved", status["home_manager"])
    )
    system_backend = bool(
        status["system"]
        and status.get("system_resolved", status["system"])
    )
    if not home_backend and not system_backend:
        missing.append("home-manager")
    if status.get("gpu_required") and not status.get("gpu"):
        missing.append("gpu")
    if status.get("zoneinfo_required") and not status.get("zoneinfo"):
        missing.append("zoneinfo")
    if status.get("maintenance_required") and not status.get("maintenance"):
        missing.append("maintenance")
    return missing


def module_path(scope):
    return system_module_path() if scope == "system" else home_module_path()


def _module_packages(path):
    try:
        from . import nix_module

        recovered = nix_module.read_packages(path)
        if recovered:
            return set(recovered)
    except Exception:
        pass
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(_MODULE_PACKAGE_RE.findall(content))


def installed_names(scope=None):
    """Observe the packages, services and hardware LinuxToys manages in Nix modules.

    A host package wrapped with extensions lives in the generated extension
    module instead of the plain package list; a NixOS service lives in the
    generated service module and a hardware selection in the hardware module.
    All still count as installed.
    """
    paths = (
        [module_path(scope)]
        if scope
        else [home_module_path(), system_module_path()]
    )
    names = set()
    for path in paths:
        names.update(_module_packages(path))
    try:
        from . import nix_extensions

        scopes_to_read = (
            [scope] if scope in ("home-manager", "system")
            else ["home-manager", "system"]
        )
        for item in scopes_to_read:
            names.update(nix_extensions.installed_hosts(item))
    except Exception:
        pass
    try:
        from . import nix_services

        service_scopes = (
            [scope] if scope in ("home-manager", "system") else ["home-manager", "system"]
        )
        for item in service_scopes:
            names.update(nix_services.installed_services(item))
    except Exception:
        pass
    try:
        from . import nix_hardware

        if scope in (None, "", "system"):
            names.update(nix_hardware.installed_hardware())
    except Exception:
        pass
    return names


def is_installed(info):
    attr = str(
        info.get("nix_name") or info.get("package-name") or ""
    ).strip()
    if not attr:
        return False
    scope = str(info.get("nix_scope") or "").strip()
    return attr in installed_names(scope or None)


def validate_attr(attr):
    value = str(attr or "").strip()
    if not _ATTR_RE.fullmatch(value):
        raise ValueError("Invalid Nix package name")
    return value


def _materialize_script(function, name, description, registry=None):
    registry_line = f"# registry: {registry}\n" if registry else ""
    fd, path = tempfile.mkstemp(prefix="linuxtoys-nix-", suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/usr/bin/env bash\n"
            f"# name: {name}\n"
            f"# description: {description}\n"
            "# icon: nix.svg\n"
            "# architectures: x86_64, aarch64\n"
            f"{registry_line}"
            "set -eo pipefail\n"
            'source "$SCRIPT_DIR/libs/linuxtoys.bash"\n'
            'source "$SCRIPT_DIR/libs/nixsys.bash"\n'
            f"{function}\n"
        )
    os.chmod(path, 0o700)
    info = {
        "name": name,
        "description": description,
        "icon": "nix.svg",
        "path": path,
        "version": "",
        "is_script": True,
        "is_subcategory": False,
        "revert": "no",
        "reboot": "no",
        "repo": "",
    }
    if registry:
        info["registry"] = registry
    # Pin the Git history root into every generated Nix script so a sanitized
    # terminal environment cannot split it from the app's state directory.
    try:
        from . import nix_git

        info["nix_git_home"] = os.fspath(nix_git.STATE_ROOT)
    except Exception:
        pass
    return info


def materialize_setup():
    """Script that checks/offers flakes, unfree, home-manager and GPU setup."""
    _invalidate_flakes_cache()
    invalidate_executable_cache()
    return _materialize_script(
        "nix_setup",
        "Nix package management setup",
        "Check and configure flakes, unfree packages, home-manager, GPU "
        "acceleration and time zone compatibility.",
    )


def materialize_subsystem_enable():
    """Script that prepares the Nix subsystem without interactive questions."""
    _invalidate_flakes_cache()
    invalidate_executable_cache()
    script = _materialize_script(
        "nix_subsystem_ensure",
        "Enable Nix subsystem",
        "Prepare flake support, unfree packages, Home Manager, GPU integration, "
        "time zone compatibility and weekly cleanup.",
    )
    script["registry"] = "no"
    script["cleanup_path"] = script["path"]
    return script


def materialize_install(attr, name=None, scope="home-manager"):
    """Script that queues one nixpkgs package and applies it.

    Used by ``call_script`` so catalog scripts can install a Nix package the
    same way the app does: the package enters the persistent queue, the
    subsystem is prepared non-interactively, and the normal apply pass writes
    the declarative module and rebuilds the scope. The ``Nix: <attr>``
    registry entry produced by that pass is the removal record, so the wrapper
    opts out of the script transaction registry.
    """
    clean_attr = validate_attr(attr)
    clean_scope = str(scope or "home-manager").strip()
    if clean_scope not in ("home-manager", "system"):
        raise ValueError("Invalid Nix install scope")
    display_name = re.sub(r"\s+", " ", str(name or clean_attr)).strip()
    display_name = display_name or clean_attr
    lines = []
    try:
        from . import nix_queue

        queue_path = os.fspath(nix_queue.effective_queue_path())
    except Exception:
        queue_path = ""
    if queue_path:
        lines.append(
            "export LINUXTOYS_NIX_QUEUE=" + shlex.quote(queue_path)
        )
    try:
        from . import nix_git

        git_home = os.fspath(nix_git.STATE_ROOT)
    except Exception:
        git_home = ""
    if git_home:
        lines.append(
            "export LINUXTOYS_NIX_GIT_HOME=" + shlex.quote(git_home)
        )
    lines.append(
        " ".join(
            (
                "nix_install_packages --scope",
                shlex.quote(clean_scope),
                shlex.quote(clean_attr),
            )
        )
    )
    function = "\n".join(lines)
    script = _materialize_script(
        function,
        display_name,
        f"Install {display_name} from nixpkgs through the Nix subsystem.",
        registry="no",
    )
    # Pin the queue file for terminal runners; nested call_script execution
    # uses the export embedded in the generated script.
    if queue_path:
        script["nix_queue_path"] = queue_path
    return script


def materialize_apply(translations=None):
    """Script that applies every queued Nix install/removal.

    The terminal viewer renders the run's title and short description, so the
    script metadata carries localized text. The script header keeps the stable
    English identity used by the execution registry.
    """
    if translations is None:
        from .lang_utils import load_translations

        translations = load_translations()
    script = _materialize_script(
        "nix_apply_operations",
        "Apply Nix package operations",
        "Rebuild home-manager and/or the NixOS system profile.",
    )
    script["name"] = translations.get(
        "nix_apply_operations", script["name"]
    )
    script["description"] = translations.get(
        "nix_apply_operations_desc", script["description"]
    )
    script["registry_name"] = "Apply Nix package operations"
    # Pin the queue file the app just wrote. The terminal process then reads
    # exactly this path even if its HOME/XDG environment differs from the GUI's
    # (a launch context may sanitize these variables).
    try:
        from . import nix_queue

        script["nix_queue_path"] = os.fspath(nix_queue.effective_queue_path())
    except Exception:
        pass
    return script


# ---------------------------------------------------------------------------
# Action Registry export/import
# ---------------------------------------------------------------------------

_CATALOG_CACHE = {"key": None, "catalog": None}


def _catalog():
    """Return a cached Rust NixCatalog for attribute/name lookups."""
    path = cached_path()
    if path is None:
        return None
    categories, nixos = catalog_metadata()
    try:
        stat = path.stat()
        category_signature = "unavailable"
        if nixos:
            from . import nix_metadata

            category_signature = nix_metadata.index_category_fingerprint(categories)
        key = (
            os.fspath(path),
            stat.st_size,
            stat.st_mtime_ns,
            tuple(scopes()),
            linux_arch(),
            category_signature,
            nixos,
        )
    except OSError:
        return None
    with _LOCK:
        if _CATALOG_CACHE["key"] == key:
            return _CATALOG_CACHE["catalog"]
        try:
            catalog = _catalog_rs.NixCatalog(
                os.fspath(path),
                scopes(),
                json.dumps(
                    categories,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                nixos,
            )
        except Exception:
            return None
        _CATALOG_CACHE["key"] = key
        _CATALOG_CACHE["catalog"] = catalog
        return catalog


def package_attr(name):
    """Resolve a package name to the exact nixpkgs top-level attribute.

    Used when a manifest's native package can be replaced by a system-level
    Nix package on NixOS. Returns "" when the snapshot is unavailable or the
    name does not match an attribute/pname.
    """
    value = str(name or "").strip()
    if not value:
        return ""
    catalog = _catalog()
    if catalog is None:
        return ""
    try:
        entry = catalog.find_by_name(value)
    except Exception:
        return ""
    if not isinstance(entry, dict):
        return ""
    attr = str(entry.get("nix_name") or "").strip()
    return attr if _ATTR_RE.fullmatch(attr) else ""


def attr_available(attr):
    """Whether an exact top-level nixpkgs attribute or Nix service exists here."""
    value = str(attr or "").strip()
    if not _ATTR_RE.fullmatch(value):
        return False
    catalog = _catalog()
    if catalog is not None:
        try:
            if isinstance(catalog.find_by_attr(value), dict):
                return True
        except Exception:
            pass
    try:
        from . import nix_services

        return nix_services.service_for_name(value) is not None
    except Exception:
        return False


def installed_packages():
    """Return the LinuxToys-managed Nix package state by scope."""
    return {
        scope: sorted(installed_names(scope))
        for scope in ("home-manager", "system")
    }


def _extension_filter_token(stat, wrappers, plugins):
    return (
        stat.st_size,
        stat.st_mtime_ns,
        tuple(sorted(wrappers)),
        tuple(
            sorted(
                (
                    attr,
                    tuple(
                        sorted(
                            (
                                str(plugin.get("pname") or ""),
                                str(plugin.get("version") or ""),
                                str(plugin.get("description") or ""),
                            )
                            for plugin in values
                        )
                    ),
                )
                for attr, values in plugins.items()
            )
        ),
    )


def filter_extension_packages(capabilities=None, path=None):
    """Remove plugin packages and host wrappers from the snapshot catalog.

    Members of a supported plugin set and every wrapper variant of its host
    belong to that host's Extensions tab. They are implementation details, not
    standalone applications, so they are removed from the package snapshot
    after discovery. The Rust compact cache is invalidated; the next catalog
    load rebuilds it from the filtered snapshot.

    ``path`` lets a refresh filter its staged candidate without touching the
    currently published snapshot.

    Returns the number of removed rows.
    """
    target = Path(path) if path is not None else RAW_PATH
    global _FILTERED_EXTENSIONS, _VALIDATED_SNAPSHOT
    if not enabled():
        return 0
    if capabilities is None:
        try:
            from . import nix_extensions

            capabilities = nix_extensions.cached_capabilities()
        except Exception:
            capabilities = {}
    excluded_wrappers = set()
    excluded_plugins = {}
    for capability in (capabilities or {}).values():
        if not isinstance(capability, dict):
            continue
        for name in capability.get("wrappers") or ():
            value = str(name or "").strip()
            if value:
                excluded_wrappers.add(value)
        for plugin in capability.get("plugins") or ():
            if not isinstance(plugin, dict):
                continue
            attr = str(plugin.get("attr") or "").strip()
            if attr:
                excluded_plugins.setdefault(attr, []).append(plugin)
    if not excluded_wrappers and not excluded_plugins:
        return 0
    globals_ok = target == RAW_PATH
    with _MUTATION_LOCK:
        try:
            stat = target.stat()
        except OSError:
            return 0
        token = _extension_filter_token(
            stat, excluded_wrappers, excluded_plugins
        )
        if globals_ok and _FILTERED_EXTENSIONS == token:
            return 0
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, UnicodeError):
            return 0
        if not isinstance(payload, dict):
            return 0
        removed = 0
        for key in list(payload):
            if key.startswith("_linuxtoys"):
                continue
            _prefix, _separator, attr = key.rpartition(".")
            if not attr:
                continue
            row = payload[key]
            if attr in excluded_wrappers:
                del payload[key]
                removed += 1
                continue
            plugins = excluded_plugins.get(attr)
            if not plugins or not isinstance(row, dict):
                continue
            pname = str(row.get("pname") or "")
            version = str(row.get("version") or "")
            description = str(row.get("description") or "")
            for plugin in plugins:
                if pname != str(plugin.get("pname") or ""):
                    continue
                if plugin.get("version") and version != str(plugin["version"]):
                    continue
                if plugin.get("description") and description != str(
                    plugin["description"]
                ):
                    continue
                del payload[key]
                removed += 1
                break
        if not removed:
            if globals_ok:
                _FILTERED_EXTENSIONS = token
            return 0
        atomic_write_text(
            os.fspath(target),
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
            mode=0o600,
            fsync=True,
        )
        try:
            target.with_suffix(".bin").unlink()
        except OSError:
            pass
        if globals_ok:
            _VALIDATED_SNAPSHOT = None
            try:
                filtered = target.stat()
                _FILTERED_EXTENSIONS = _extension_filter_token(
                    filtered, excluded_wrappers, excluded_plugins
                )
            except OSError:
                _FILTERED_EXTENSIONS = None
        logger.info(
            "Removed %s Nix extension package(s) from the catalog snapshot",
            removed,
        )
        return removed


def _service_filter_token(stat, attrs):
    return (stat.st_size, stat.st_mtime_ns, tuple(sorted(attrs)))


def _read_service_backup_payload(stat):
    """Persisted service-filter payload for the current snapshot, if any."""
    try:
        payload = json.loads(_SERVICE_BACKUP_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != _SERVICE_BACKUP_SCHEMA:
        return None
    snapshot = payload.get("snapshot")
    if snapshot != [stat.st_size, stat.st_mtime_ns]:
        return None
    if not isinstance(payload.get("removed"), dict):
        return None
    return payload


def _read_service_backup(stat):
    """Rows removed by the previous service filter, if the snapshot is the same."""
    payload = _read_service_backup_payload(stat)
    if payload is None:
        return {}
    removed = payload["removed"]
    return {
        str(key): row
        for key, row in removed.items()
        if isinstance(row, dict) and key.startswith("legacyPackages.")
    }


def _service_filter_wanted_digest(attrs):
    """Stable digest of the attributes the service filter must remove."""
    return hashlib.sha256(
        "\n".join(sorted(attrs)).encode("utf-8")
    ).hexdigest()


def _service_filter_is_current(stat, digest):
    """Whether the persisted filter already ran for this snapshot and attr set."""
    payload = _read_service_backup_payload(stat)
    return bool(payload is not None and payload.get("wanted") == digest)


def _write_service_backup(stat, removed, wanted_digest=None):
    if not removed and wanted_digest is None:
        try:
            _SERVICE_BACKUP_PATH.unlink()
        except OSError:
            pass
        return
    payload = {
        "schema": _SERVICE_BACKUP_SCHEMA,
        "snapshot": [stat.st_size, stat.st_mtime_ns],
        "removed": removed,
    }
    if wanted_digest is not None:
        payload["wanted"] = wanted_digest
    atomic_write_text(
        os.fspath(_SERVICE_BACKUP_PATH),
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        mode=0o600,
        fsync=True,
    )


def filter_unavailable_services(attrs=None, path=None):
    """Remove (or restore) service packages this host cannot manage.

    On non-NixOS systems a package whose only service capability is a NixOS
    system module is not compatible: installing it as a plain package would
    leave the daemon/units undefined. Removed rows are backed up beside the
    snapshot so a package that later gains a Home Manager service (or becomes
    installable after a subsystem change) reappears without waiting for the
    full nixpkgs snapshot refresh.

    ``path`` lets a refresh filter its staged candidate without touching the
    currently published snapshot.
    """
    target = Path(path) if path is not None else RAW_PATH
    global _FILTERED_SERVICES, _VALIDATED_SNAPSHOT
    if not enabled():
        return 0
    if attrs is None:
        try:
            from . import nix_services

            attrs = nix_services.unavailable_service_attrs()
        except Exception:
            return 0
    wanted = {
        str(attr or "").strip()
        for attr in attrs or ()
        if _ATTR_RE.fullmatch(str(attr or "").strip())
    }
    globals_ok = target == RAW_PATH
    with _MUTATION_LOCK:
        try:
            stat = target.stat()
        except OSError:
            return 0
        token = _service_filter_token(stat, wanted)
        if globals_ok and _FILTERED_SERVICES == token:
            return 0
        wanted_digest = _service_filter_wanted_digest(wanted)
        if globals_ok and _service_filter_is_current(stat, wanted_digest):
            # The persisted filter already matched this exact snapshot and attr
            # set. Re-parsing the multi-megabyte snapshot here stalled the GTK
            # thread through the GIL on every launch; reuse the recorded pass.
            _FILTERED_SERVICES = token
            return 0
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, UnicodeError):
            return 0
        if not isinstance(payload, dict):
            return 0

        previous = _read_service_backup(stat)
        removed_rows = dict(previous)
        changed = False
        restored = 0
        for key, row in previous.items():
            _prefix, _separator, attr = key.rpartition(".")
            if attr in wanted:
                continue
            removed_rows.pop(key, None)
            if key not in payload:
                payload[key] = row
                changed = True
                restored += 1

        newly_removed = 0
        for key in list(payload):
            if key.startswith("_linuxtoys"):
                continue
            _prefix, _separator, attr = key.rpartition(".")
            if attr and attr in wanted:
                removed_rows[key] = payload.pop(key)
                changed = True
                newly_removed += 1

        if not changed:
            if globals_ok:
                _FILTERED_SERVICES = token
                try:
                    filtered = target.stat()
                except OSError:
                    pass
                else:
                    _write_service_backup(filtered, removed_rows, wanted_digest)
            return 0

        if newly_removed or restored or wanted:
            atomic_write_text(
                os.fspath(target),
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n",
                mode=0o600,
                fsync=True,
            )
            try:
                target.with_suffix(".bin").unlink()
            except OSError:
                pass
            if globals_ok:
                _VALIDATED_SNAPSHOT = None
        try:
            filtered = target.stat()
        except OSError:
            if globals_ok:
                _FILTERED_SERVICES = None
            return newly_removed
        _write_service_backup(filtered, removed_rows, wanted_digest)
        if globals_ok:
            _FILTERED_SERVICES = _service_filter_token(filtered, wanted)
        if newly_removed:
            logger.info(
                "Removed %s incompatible Nix service package(s) from the catalog snapshot",
                newly_removed,
            )
        if restored:
            logger.info(
                "Restored %s compatible Nix service package(s) to the catalog snapshot",
                restored,
            )
        return newly_removed


def manifest_bundle_dir(manifest_path):
    """Directory that carries a manifest's exported Nix flake and modules."""
    path = Path(manifest_path).expanduser()
    name = path.stem if path.suffix else path.name
    return path.parent / f"{name}-nix"


def _render_package_list(packages):
    return "\n".join(f"    pkgs.{attr}" for attr in sorted(set(packages)))


def render_home_module(packages, imports=()):
    """Render the home-manager module for an exported manifest."""
    import_line = ""
    clean_imports = [
        str(item).strip() for item in imports if str(item).strip()
    ]
    if clean_imports:
        import_line = "  imports = [ " + " ".join(clean_imports) + " ];\n"
    return (
        "{ pkgs, ... }:\n"
        "\n"
        "# Generated by LinuxToys from the Action Registry.\n"
        "{\n"
        "  nixpkgs.config.allowUnfree = true;\n"
        f"{import_line}"
        "  home.packages = [\n"
        f"{_render_package_list(packages)}\n"
        "  ];\n"
        "}\n"
    )


def render_system_module(packages, imports=()):
    """Render the NixOS module for exported system-level packages."""
    import_line = ""
    clean_imports = [
        str(item).strip() for item in imports if str(item).strip()
    ]
    if clean_imports:
        import_line = "  imports = [ " + " ".join(clean_imports) + " ];\n"
    return (
        "{ pkgs, ... }:\n"
        "\n"
        "# Generated by LinuxToys from the Action Registry.\n"
        "{\n"
        "  nixpkgs.config.allowUnfree = true;\n"
        f"{import_line}"
        "  environment.systemPackages = [\n"
        f"{_render_package_list(packages)}\n"
        "  ];\n"
        "}\n"
    )


def render_flake(system=None):
    """Render a self-contained home-manager flake for the exported module."""
    import getpass

    system = system or linux_arch()
    if not system:
        raise ValueError("Nix export requires a supported x86_64 or aarch64 host")
    user = getpass.getuser()
    home = os.path.expanduser("~")
    user_literal = json.dumps(user, ensure_ascii=False)
    home_literal = json.dumps(home, ensure_ascii=False)
    return (
        "{\n"
        '  description = "LinuxToys exported Nix packages";\n'
        "  inputs = {\n"
        '    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";\n'
        "    home-manager = {\n"
        '      url = "github:nix-community/home-manager";\n'
        '      inputs.nixpkgs.follows = "nixpkgs";\n'
        "    };\n"
        "  };\n"
        "  outputs = { self, nixpkgs, home-manager, ... }:\n"
        "    let\n"
        f'      system = "{system}";\n'
        f"      username = {user_literal};\n"
        f"      homeDirectory = {home_literal};\n"
        "    in {\n"
        "      homeConfigurations.${username} = home-manager.lib.homeManagerConfiguration {\n"
        "        pkgs = import nixpkgs { inherit system; config.allowUnfree = true; };\n"
        "        modules = [\n"
        "          ./linuxtoys.nix\n"
        "          {\n"
        "            home.username = username;\n"
        "            home.homeDirectory = homeDirectory;\n"
        '            home.stateVersion = "24.05";\n'
        "          }\n"
        "        ];\n"
        "      };\n"
        "    };\n"
        "}\n"
    )


def export_manifest_bundle(manifest_path, home_packages, system_packages, names=None):
    """Write the flake and modules that accompany an exported manifest.

    Besides the package lists, the bundle carries the generated extension,
    flake and service modules. Their state is also recorded in ``meta.json``:
    extension/service selections are merged into the target modules on import,
    and flake records use portable references instead of the exporting host's
    wrapper paths.
    """
    home = sorted({validate_attr(attr) for attr in home_packages if attr})
    system = sorted({validate_attr(attr) for attr in system_packages if attr})
    target_system = linux_arch()
    if not target_system:
        raise ValueError("Nix export requires a supported x86_64 or aarch64 host")
    from . import nix_extensions, nix_flakes, nix_hardware, nix_services

    directory = manifest_bundle_dir(manifest_path)
    directory.mkdir(parents=True, exist_ok=True)

    extension_state = {}
    service_state = {}
    hardware_state = {}
    flake_records = {}
    submodule_text = {}
    for scope in ("home-manager", "system"):
        try:
            extension_state[scope] = nix_extensions.read_state(
                nix_extensions.module_path(scope)
            )
            extension_text = nix_extensions.render_module(
                scope, extension_state[scope]
            )
        except Exception:
            extension_state[scope] = {}
            extension_text = nix_extensions.empty_module(scope)
        submodule_text[nix_extensions.import_name(scope)] = extension_text

        try:
            service_state[scope] = nix_services.read_state(
                nix_services.module_path(scope)
            )
            service_text = nix_services.render_module(
                scope, service_state[scope]
            )
        except Exception:
            service_state[scope] = {}
            service_text = nix_services.empty_module(scope)
        submodule_text[nix_services.import_name(scope)] = service_text

        try:
            flake_text = nix_flakes.render_export_module(scope)
            flake_records[scope] = nix_flakes.portable_records(scope)
        except Exception:
            flake_text = nix_flakes.empty_module()
            flake_records[scope] = []
        submodule_text[nix_flakes.import_name(scope)] = flake_text

    try:
        hardware_state["system"] = nix_hardware.read_state(nix_hardware.module_path())
        hardware_text = nix_hardware.render_module(hardware_state["system"])
    except Exception:
        hardware_state["system"] = {}
        hardware_text = nix_hardware.empty_module()
    submodule_text[nix_hardware.import_name()] = hardware_text

    home_imports = [
        f"./{nix_extensions.import_name('home-manager')}",
        f"./{nix_flakes.import_name('home-manager')}",
        f"./{nix_services.import_name('home-manager')}",
    ]
    system_imports = [
        f"./{nix_extensions.import_name('system')}",
        f"./{nix_flakes.import_name('system')}",
        f"./{nix_services.import_name('system')}",
        f"./{nix_hardware.import_name()}",
    ]
    for name, text in submodule_text.items():
        atomic_write_text(
            os.fspath(directory / name),
            text,
            mode=0o644,
            fsync=True,
        )
    atomic_write_text(
        os.fspath(directory / "linuxtoys.nix"),
        render_home_module(home, home_imports),
        mode=0o644,
        fsync=True,
    )
    atomic_write_text(
        os.fspath(directory / "linuxtoys-system.nix"),
        render_system_module(system, system_imports),
        mode=0o644,
        fsync=True,
    )
    atomic_write_text(
        os.fspath(directory / "flake.nix"),
        render_flake(target_system),
        mode=0o644,
        fsync=True,
    )
    metadata = {
        "schema": 2,
        "source_nixos": bool(is_nixos()),
        "source_system": target_system,
        "home": home,
        "system": system,
        "names": {
            str(attr): str((names or {}).get(attr) or attr)
            for attr in sorted(set(home) | set(system))
        },
        "extensions": extension_state,
        "services": service_state,
        "hardware": hardware_state,
        "flakes": flake_records,
    }
    atomic_write_text(
        os.fspath(directory / "meta.json"),
        json.dumps(
            metadata,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n",
        fsync=True,
    )
    return directory


def _bundle_candidates(manifest_path):
    path = Path(manifest_path).expanduser()
    yield manifest_bundle_dir(path)
    yield Path(str(path) + ".d")
    parent = path.parent
    if parent.name.endswith("-nix") or (
        (parent / "meta.json").is_file()
        and (parent / "linuxtoys.nix").is_file()
    ):
        yield parent
    # Files literally alongside the manifest: only accept the shared directory
    # when both expected files are present, so an unrelated flake.nix elsewhere
    # is never mistaken for a LinuxToys export.
    if (parent / "flake.nix").is_file() and (parent / "linuxtoys.nix").is_file():
        yield parent


def find_manifest_bundle(manifest_path):
    """Locate the Nix directory exported alongside a manifest, if any."""
    seen = set()
    for candidate in _bundle_candidates(manifest_path):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if not candidate.is_dir():
            continue
        if any(
            (candidate / name).is_file()
            for name in ("meta.json", "flake.nix", "linuxtoys.nix", "linuxtoys-system.nix")
        ):
            return candidate
    return None


def read_manifest_bundle(manifest_path):
    """Read exported Nix packages from the files next to a manifest.

    Metadata is preferred when present because it preserves the source OS and
    the original scope split. The generated modules are the fallback, so a
    hand-written bundle containing only ``linuxtoys.nix`` also works.
    """
    directory = find_manifest_bundle(manifest_path)
    if directory is None:
        return None

    home = []
    system = []
    names = {}
    source_nixos = False
    source_system = ""
    extensions = {}
    services = {}
    hardware = {}
    flakes = {}
    metadata_path = directory / "meta.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        metadata = None
    if isinstance(metadata, dict) and metadata.get("schema") in (1, 2):
        home = [
            str(attr) for attr in metadata.get("home") or ()
            if _ATTR_RE.fullmatch(str(attr))
        ]
        system = [
            str(attr) for attr in metadata.get("system") or ()
            if _ATTR_RE.fullmatch(str(attr))
        ]
        raw_names = metadata.get("names")
        if isinstance(raw_names, dict):
            names = {
                str(attr): str(name)
                for attr, name in raw_names.items()
                if _ATTR_RE.fullmatch(str(attr)) and str(name).strip()
            }
        source_nixos = bool(metadata.get("source_nixos"))
        source_system = str(metadata.get("source_system") or "").strip()
        if metadata.get("schema") == 2:
            if isinstance(metadata.get("extensions"), dict):
                extensions = metadata["extensions"]
            if isinstance(metadata.get("services"), dict):
                services = metadata["services"]
            if isinstance(metadata.get("hardware"), dict):
                hardware = metadata["hardware"]
            if isinstance(metadata.get("flakes"), dict):
                flakes = metadata["flakes"]
    else:
        home = sorted(_module_packages(directory / "linuxtoys.nix"))
        system = sorted(_module_packages(directory / "linuxtoys-system.nix"))

    return {
        "dir": os.fspath(directory),
        "home": sorted(set(home)),
        "system": sorted(set(system)),
        "names": names,
        "source_nixos": source_nixos,
        "source_system": source_system,
        "extensions": extensions,
        "services": services,
        "hardware": hardware,
        "flakes": flakes,
    }


def materialize_import(manifest_path, home_packages, system_packages, bundle=None):
    """Create a one-shot script that applies an exported manifest's Nix files."""
    home = sorted({validate_attr(attr) for attr in home_packages if attr})
    system = sorted({validate_attr(attr) for attr in system_packages if attr})
    bundle_dir = (
        Path(bundle).expanduser()
        if bundle
        else find_manifest_bundle(manifest_path)
    )
    if bundle_dir is not None:
        try:
            bundle_dir = bundle_dir.resolve()
        except OSError:
            pass
    payload = json.dumps(
        {
            "home": home,
            "system": system,
            "bundle": os.fspath(bundle_dir) if bundle_dir else "",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    fd, path = tempfile.mkstemp(prefix="linuxtoys-nix-import-", suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(
            "#!/usr/bin/env bash\n"
            "# name: Import Nix manifest packages\n"
            "# description: Apply the Nix packages exported alongside the manifest.\n"
            "# icon: nix.svg\n"
            "# architectures: x86_64, aarch64\n"
            "set -eo pipefail\n"
            'source "$SCRIPT_DIR/libs/linuxtoys.bash"\n'
            'source "$SCRIPT_DIR/libs/nixsys.bash"\n'
            'json=$(mktemp "${TMPDIR:-/tmp}/linuxtoys-nix-import.XXXXXX")\n'
            "trap 'rm -f -- \"$json\"' EXIT\n"
            "cat >\"$json\" <<'LINUXTOYS_NIX_JSON'\n"
            f"{payload}\n"
            "LINUXTOYS_NIX_JSON\n"
            'nix_import_manifest "$json"\n'
        )
    os.chmod(path, 0o700)
    return {
        "name": "Import Nix manifest packages",
        "description": "Apply the Nix packages exported alongside the manifest.",
        "icon": "nix.svg",
        "path": path,
        "version": "",
        "is_script": True,
        "is_subcategory": False,
        "revert": "no",
        "reboot": "no",
        "repo": "",
        "cleanup_path": path,
    }
