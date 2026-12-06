"""Resolve the active Home Manager and NixOS configuration files.

Home Manager does not record which source directory or file produced a
generation, and NixOS does not record the flake/config path either. LinuxToys
therefore resolves those paths from explicit overrides, its own durable record,
the conventional locations and a bounded discovery pass. When an existing
environment cannot be mapped back to a source path, the resolver reports it as
unresolved instead of silently creating a new default environment.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

if __package__:
    from .atomic_io import atomic_write_text
    from .compat import detect_nixos as _detect_host_nixos
else:  # Executed as ``python3 app/nix_paths.py`` from the Bash libraries.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app.atomic_io import atomic_write_text
    from app.compat import detect_nixos as _detect_host_nixos

SCHEMA = 1
MAX_SCAN_DIRS = 2000
_MAX_FILE_BYTES = 128 * 1024
_CACHE = None
_ENV_KEYS = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "HOME_MANAGER_CONFIG",
    "LINUXTOYS_NIX_HM_DIR",
    "LINUXTOYS_NIX_HM_MODULE",
    "LINUXTOYS_NIX_SYSTEM_DIR",
    "LINUXTOYS_NIX_SYSTEM_MODULE",
    "NIXOS_CONFIG",
    "NIX_PATH",
)
_HOME_FLAKE_MARKERS = (
    "homeConfigurations",
    "homeManagerConfiguration",
    "home-manager.lib",
)
_HOME_CLASSIC_MARKERS = (
    "home.username",
    "home.homeDirectory",
    "home.stateVersion",
)
_SYSTEM_FLAKE_MARKERS = (
    "nixosConfigurations",
    "nixosSystem",
)
_SYSTEM_CLASSIC_MARKERS = (
    "environment.systemPackages",
    "boot.loader",
    "networking.hostName",
    "services.",
)
_FLAKE_REFERENCE_PATTERN = re.compile(r"\./([A-Za-z0-9_./-]+\.nix)")
_LOCAL_IMPORT_PATTERN = re.compile(
    r"\./[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.nix"
)
_MAX_IMPORT_FILES = 24
_MAX_IMPORT_DEPTH = 2
# Directory names a user typically gives to a copy, backup or test fixture.
# Such a directory may contain a complete, marker-bearing configuration; it
# must never be chosen automatically as the active environment.
_COPY_DIR_TOKENS = {
    "backup",
    "backups",
    "bak",
    "build",
    "copy",
    "copies",
    "dist",
    "example",
    "examples",
    "fixture",
    "fixtures",
    "old",
    "older",
    "prev",
    "previous",
    "result",
    "sample",
    "samples",
    "stage",
    "staging",
    "temp",
    "template",
    "templates",
    "test",
    "tests",
    "tmp",
}
_COPY_DIR_SUFFIXES = (
    ".bak",
    ".backup",
    ".copy",
    ".disabled",
    ".old",
    ".orig",
    ".save",
    "~",
)
_SCAN_PRUNE = {
    ".cache",
    ".local",
    ".mozilla",
    ".thunderbird",
    ".var",
    ".steam",
    ".npm",
    ".cargo",
    ".rustup",
    ".gradle",
    ".android",
    "node_modules",
    "Downloads",
    "Documents",
    "Desktop",
    "Templates",
    "Public",
    "Pictures",
    "Music",
    "Videos",
    "VirtualBox VMs",
}
_KNOWN_HOME_DIRS = (
    "home-manager",
    "hm",
    "nix-config",
    "nixos-config",
    "nixcfg",
    "nixos",
    "nix",
    "dotfiles",
    ".dotfiles",
)
_KNOWN_HOME_CONFIG_DIRS = (
    "home-manager",
    "home-manager-config",
    "nixpkgs",
    "nix-config",
    "nixos-config",
)
_KNOWN_SYSTEM_DIRS = (
    "nixos",
    "nixos-config",
    "nix-config",
    "nixcfg",
    "dotfiles/nixos",
    ".config/nixos",
)


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or _home() / ".config")


def _xdg_state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or _home() / ".local" / "state")


def state_path() -> Path:
    """Durable record of the paths LinuxToys last resolved successfully."""
    return _xdg_state_home() / "linuxtoys" / "nix" / "active-paths.json"


def default_home_dir() -> Path:
    return _xdg_config_home() / "home-manager"


def default_system_dir() -> Path:
    return Path("/etc/nixos")


def user_nix_conf_path() -> Path:
    return _xdg_config_home() / "nix" / "nix.conf"


def nix_user_conf_is_external() -> bool:
    """Whether the user's nix.conf predates Home Manager/LinuxToys management."""
    config = user_nix_conf_path()
    if not config.exists() and not config.is_symlink():
        return False
    text = _read_text(config)
    if "# WARNING: this file is generated from the nix.settings option" in text:
        return False
    if config.is_symlink():
        try:
            target = config.resolve()
        except OSError:
            return True
        if str(target).startswith("/nix/store/"):
            return False
        return True
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line == "extra-experimental-features = nix-command flakes":
            continue
        return True
    return False


def _expand(value) -> Path | None:
    text = str(value or "").strip()
    return Path(os.path.expanduser(text)) if text else None


def _read_text(path: Path) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(_MAX_FILE_BYTES)
    except OSError:
        return ""


def _app_source_root() -> Path | None:
    """LinuxToys' own source tree, which must never be treated as user config.

    The repository carries test fixtures and, in this case, a user-supplied
    copy of their modules. If it lives below ``$HOME`` the bounded discovery
    pass would otherwise be able to select it as the active configuration.
    """
    try:
        root = Path(__file__).resolve().parent.parent.parent
    except OSError:
        return None
    home = _home().resolve()
    if root == Path("/") or root == home:
        return None
    return root


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _copy_like_name(name: str) -> bool:
    value = str(name or "").casefold()
    if not value:
        return False
    if value in _COPY_DIR_TOKENS:
        return True
    if value.endswith(_COPY_DIR_SUFFIXES):
        return True
    parts = [part for part in re.split(r"[-_.]", value) if part]
    return any(part in _COPY_DIR_TOKENS for part in parts)


def _copy_like_path(path: Path, base: Path | None = None) -> bool:
    """Whether a candidate's own path components mark it as a copy.

    Components of the *base* (usually the home directory) are not inspected:
    a user named "old" or a home below a directory named "test" must not
    hide every valid configuration.
    """
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    parts = resolved.parts[-2:]
    if base is not None:
        try:
            parts = resolved.relative_to(base.resolve()).parts
        except (OSError, ValueError):
            parts = resolved.parts[-2:]
    return any(_copy_like_name(part) for part in parts if part)


def _is_excluded_path(
    path: Path,
    base: Path | None = None,
    *,
    include_copy_like: bool = False,
) -> bool:
    """Reject app-source fixtures and, unless asked otherwise, copies."""
    root = _app_source_root()
    if root is not None and _within(path, root):
        return True
    if include_copy_like:
        return False
    return _copy_like_path(path, base)


def _has_markers_deep(
    path: Path,
    markers: tuple[str, ...],
    depth: int = _MAX_IMPORT_DEPTH,
) -> bool:
    """Check a config and its local imports for the expected option markers.

    Configurations commonly keep ``home.username``/``home.stateVersion`` or a
    flake's outputs in an imported file. A shallow scan would fail to recognize
    the real configuration, leaving a copy as the only discovery candidate.
    Only local ``./...nix`` references are followed, with a small file/depth
    budget so a hostile or cyclic import chain cannot stall discovery.
    """
    queue: list[tuple[Path, int]] = [(path, 0)]
    visited: set[str] = set()
    read = 0
    while queue and read < _MAX_IMPORT_FILES:
        current, level = queue.pop(0)
        try:
            key = os.fspath(current.resolve())
        except OSError:
            key = os.fspath(current)
        if key in visited:
            continue
        visited.add(key)
        if not current.is_file():
            continue
        read += 1
        text = _read_text(current)
        if any(marker in text for marker in markers):
            return True
        if level >= depth:
            continue
        for reference in _LOCAL_IMPORT_PATTERN.findall(text):
            candidate = current.parent / reference
            if candidate.is_file():
                queue.append((candidate, level + 1))
    return False


def _first_file(directory: Path, names: tuple[str, ...]) -> Path | None:
    for name in names:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def _referenced_config(
    directory: Path, flake_text: str, markers: tuple[str, ...]
) -> Path | None:
    for reference in _FLAKE_REFERENCE_PATTERN.findall(flake_text):
        candidate = directory / reference
        if _has_markers_deep(candidate, markers):
            return candidate
    return None


def _home_layout(
    directory: Path, *, allow_excluded: bool = False
) -> dict | None:
    """Return the Home Manager layout rooted at *directory*, if any."""
    if not directory.is_dir():
        return None
    if not allow_excluded and _is_excluded_path(directory, _home()):
        return None
    flake = directory / "flake.nix"
    if flake.is_file():
        flake_text = _read_text(flake)
        if _has_markers_deep(flake, _HOME_FLAKE_MARKERS):
            config = _referenced_config(
                directory, flake_text, _HOME_CLASSIC_MARKERS
            )
            return {
                "flake": True,
                "config": config
                or _first_file(directory, ("home.nix", "default.nix")),
            }
    for name in ("home.nix", "default.nix"):
        candidate = directory / name
        if _has_markers_deep(candidate, _HOME_CLASSIC_MARKERS):
            return {"flake": False, "config": candidate}
    return None


def _system_layout(
    directory: Path,
    require_evidence: bool = False,
    *,
    allow_excluded: bool = False,
) -> dict | None:
    """Return the NixOS layout rooted at *directory*, if any."""
    if not directory.is_dir():
        return None
    if not allow_excluded and _is_excluded_path(directory, _home()):
        return None
    config = directory / "configuration.nix"
    flake = directory / "flake.nix"
    if flake.is_file():
        flake_text = _read_text(flake)
        if _has_markers_deep(flake, _SYSTEM_FLAKE_MARKERS):
            referenced = _referenced_config(
                directory, flake_text, _SYSTEM_CLASSIC_MARKERS
            )
            return {
                "flake": True,
                "config": config if config.is_file() else referenced,
            }
    if config.is_file():
        if require_evidence and not _has_markers_deep(
            config, _SYSTEM_CLASSIC_MARKERS
        ):
            return None
        return {"flake": False, "config": config}
    return None


def _is_nixos() -> bool:
    try:
        return bool(_detect_host_nixos())
    except Exception:
        # A plain Nix install on another distribution may carry
        # /etc/nixos/configuration.nix for a cross-install; only the NixOS
        # activation marker identifies the host.
        return Path("/etc/NIXOS").exists()


def _standalone_generation_exists() -> bool:
    home = _home()
    return (
        (home / ".local" / "state" / "home-manager" / "gcroots" / "current-home").exists()
        or (home / ".local" / "state" / "nix" / "profiles" / "home-manager").exists()
    )


def _json_path(value) -> str:
    return os.fspath(value) if value else ""


def _mtime(path) -> int:
    if not isinstance(path, Path):
        return -1
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return -1


def _entry_mtime(entry: dict) -> int:
    """Newest relevant file timestamp for a resolved entry."""
    candidates = []
    config = entry.get("config")
    if isinstance(config, Path):
        candidates.append(config)
    directory = entry.get("dir")
    if isinstance(directory, Path):
        for name in (
            "flake.nix",
            "home.nix",
            "default.nix",
            "configuration.nix",
        ):
            candidates.append(directory / name)
    return max((_mtime(path) for path in candidates), default=-1)


def _record_paths(home: dict, system: dict) -> None:
    payload = {
        "schema": SCHEMA,
        "home": {
            "dir": _json_path(home["dir"]),
            "config": _json_path(home["config"]),
            "module": _json_path(home["module"]),
            "flake": bool(home["flake"]),
            "source": home["source"],
            "explicit": bool(home.get("explicit")),
        },
        "system": {
            "dir": _json_path(system["dir"]),
            "config": _json_path(system["config"]),
            "module": _json_path(system["module"]),
            "flake": bool(system["flake"]),
            "source": system["source"],
            "explicit": bool(system.get("explicit")),
        },
    }
    import json

    path = state_path()
    try:
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if existing == payload:
                return
    except (OSError, ValueError, TypeError, UnicodeError):
        pass
    try:
        atomic_write_text(
            os.fspath(path),
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            mode=0o600,
        )
    except OSError:
        # Path tracking is best effort; never block setup because the state
        # directory is read-only.
        pass


def _load_recorded() -> dict:
    path = state_path()
    try:
        import json

        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, UnicodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        return {}
    return payload


def _state_entry(scope: str, layout) -> dict | None:
    recorded = _load_recorded().get(scope)
    if not isinstance(recorded, dict):
        return None
    if str(recorded.get("source") or "") in ("unresolved", "unavailable"):
        # Never treat a failed resolution as a durable choice.
        return None
    directory = _expand(recorded.get("dir"))
    if directory is None or not directory.is_dir():
        return None
    # A record may point at a copy/backup (for example a directory that was
    # discovered once before the real configuration appeared). Do not keep
    # trusting it: re-resolve instead, unless the user explicitly recorded it.
    if _is_excluded_path(directory, _home()) and not recorded.get("explicit"):
        return None
    layout_data = layout(
        directory, allow_excluded=bool(recorded.get("explicit"))
    )
    if layout_data is None:
        return None
    config = _expand(recorded.get("config"))
    flake = bool(recorded.get("flake"))
    if not recorded.get("explicit"):
        config = layout_data["config"] or config
        flake = bool(layout_data["flake"])
    module = _expand(recorded.get("module"))
    if (
        module is not None
        and not recorded.get("explicit")
        and directory not in module.parents
    ):
        module = None
    return {
        "dir": directory,
        "config": config,
        "module": module or directory / "linuxtoys.nix",
        "flake": flake,
        "source": str(recorded.get("source") or "state"),
    }


def _candidate_dirs(include_excluded: bool = False) -> list[Path]:
    home = _home()
    candidates = [home / name for name in _KNOWN_HOME_DIRS]
    candidates.extend(_xdg_config_home() / name for name in _KNOWN_HOME_CONFIG_DIRS)
    return [
        path
        for path in candidates
        if not _is_excluded_path(
            path, home, include_copy_like=include_excluded
        )
    ]


def _walk_configs(
    roots: list[Path],
    names: set[str],
    include_excluded: bool = False,
) -> list[Path]:
    """Find configuration files in shallow, non-data directories."""
    found: list[Path] = []
    visited = 0
    for root in roots:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for directory, child_dirs, files in os.walk(root, topdown=True):
            current = Path(directory)
            if _is_excluded_path(
                current, root, include_copy_like=include_excluded
            ):
                child_dirs[:] = []
                continue
            visited += 1
            if visited > MAX_SCAN_DIRS:
                return found
            depth = len(current.parts) - base_depth
            if depth >= 3:
                child_dirs[:] = []
            else:
                child_dirs[:] = sorted(
                    name
                    for name in child_dirs
                    if name not in _SCAN_PRUNE
                    and (
                        include_excluded or not _copy_like_name(name)
                    )
                    and (not name.startswith(".") or name in {".config", ".dotfiles"})
                )
            if names.intersection(files):
                found.append(current)
    return found


def _discover_home(include_excluded: bool = False) -> list[dict]:
    seen: set[str] = set()
    found: list[dict] = []
    home = _home()
    xdg_config = _xdg_config_home()
    directories = list(_candidate_dirs(include_excluded))
    if xdg_config.is_dir():
        directories.extend(
            child
            for child in xdg_config.iterdir()
            if child.is_dir()
            and (
                include_excluded
                or not _is_excluded_path(child, xdg_config)
            )
        )
    scan_roots = [home, xdg_config]
    directories.extend(
        _walk_configs(
            scan_roots,
            {"flake.nix", "home.nix", "default.nix"},
            include_excluded=include_excluded,
        )
    )
    for directory in directories:
        if _is_excluded_path(
            directory, home, include_copy_like=True
        ):
            # The application's own source tree is never a user candidate,
            # even for the diagnostics pass.
            continue
        excluded = _is_excluded_path(directory, home)
        if excluded and not include_excluded:
            continue
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        key = os.fspath(resolved)
        if key in seen:
            continue
        seen.add(key)
        layout = _home_layout(
            directory, allow_excluded=excluded
        )
        if layout is None:
            continue
        found.append(
            {
                "dir": directory,
                "config": layout["config"],
                "module": directory / "linuxtoys.nix",
                "flake": bool(layout["flake"]),
                "source": "discovered",
                "excluded": excluded,
            }
        )
    return found


def _discover_system(include_excluded: bool = False) -> list[dict]:
    seen: set[str] = set()
    found: list[dict] = []
    home = _home()
    default = default_system_dir()
    directories = [default]
    directories.extend(home / name for name in _KNOWN_SYSTEM_DIRS)
    directories.extend(
        _walk_configs(
            [home],
            {"configuration.nix", "flake.nix"},
            include_excluded=include_excluded,
        )
    )
    for directory in directories:
        if _is_excluded_path(
            directory, home, include_copy_like=True
        ):
            continue
        excluded = _is_excluded_path(directory, home)
        if excluded and not include_excluded:
            continue
        try:
            resolved = directory.resolve()
        except OSError:
            continue
        key = os.fspath(resolved)
        if key in seen:
            continue
        seen.add(key)
        # A discovered configuration must carry real NixOS option evidence;
        # the canonical /etc/nixos is trusted even when it is minimal.
        layout = _system_layout(
            directory,
            require_evidence=directory != default,
            allow_excluded=excluded,
        )
        if layout is None:
            continue
        found.append(
            {
                "dir": directory,
                "config": layout["config"],
                "module": directory / "linuxtoys.nix",
                "flake": bool(layout["flake"]),
                "source": "discovered",
                "excluded": excluded,
            }
        )
    return found


def _home_from_env() -> dict | None:
    module = _expand(os.environ.get("LINUXTOYS_NIX_HM_MODULE"))
    config = _expand(os.environ.get("HOME_MANAGER_CONFIG"))
    directory = _expand(os.environ.get("LINUXTOYS_NIX_HM_DIR"))
    if module is None and config is None and directory is None:
        return None
    if module is not None:
        directory = module.parent
    elif config is not None:
        config = config.resolve(strict=False)
        directory = config if config.is_dir() else config.parent
    assert directory is not None
    layout = _home_layout(directory, allow_excluded=True)
    if config is not None and config.is_dir():
        config = layout["config"] if layout else _first_file(
            directory, ("home.nix", "default.nix")
        )
    elif config is None and layout is not None:
        config = layout["config"]
    explicit_file = config is not None and not config.is_dir()
    return {
        "dir": directory,
        "config": config,
        "module": module or directory / "linuxtoys.nix",
        "flake": bool(layout and layout["flake"]) and not explicit_file,
        "source": "env",
        "explicit": True,
    }


def _system_from_env() -> dict | None:
    module = _expand(os.environ.get("LINUXTOYS_NIX_SYSTEM_MODULE"))
    config = _expand(os.environ.get("NIXOS_CONFIG"))
    directory = _expand(os.environ.get("LINUXTOYS_NIX_SYSTEM_DIR"))
    if module is None and config is None and directory is None:
        for entry in os.environ.get("NIX_PATH", "").split(":"):
            key, separator, value = entry.partition("=")
            if separator and key == "nixos-config" and value.strip():
                config = _expand(value)
                break
    if module is None and config is None and directory is None:
        return None
    if module is not None:
        directory = module.parent
    elif config is not None:
        config = config.resolve(strict=False)
        directory = config if config.is_dir() else config.parent
    assert directory is not None
    layout = _system_layout(directory, allow_excluded=True)
    if config is not None and config.is_dir():
        config = layout["config"] if layout else None
    elif config is None and layout is not None:
        config = layout["config"]
    explicit_file = config is not None and not config.is_dir()
    return {
        "dir": directory,
        "config": config,
        "module": module or directory / "linuxtoys.nix",
        "flake": bool(layout and layout["flake"]) and not explicit_file,
        "source": "env",
        "explicit": True,
    }


def _resolve_home() -> dict:
    from_env = _home_from_env()
    if from_env is not None:
        return {**from_env, "resolved": True, "candidates": []}

    recorded = _state_entry("home", _home_layout)
    if recorded is not None:
        # A one-off discovered path must not keep winning after the canonical
        # ~/.config/home-manager appears (for example when the user moves the
        # real configuration back). A newer conventional config is the active
        # one; an older conventional copy does not override the record.
        default = default_home_dir()
        if (
            recorded.get("source") == "discovered"
            and _json_path(recorded["dir"]) != _json_path(default)
        ):
            layout = _home_layout(default, allow_excluded=True)
            if layout is not None:
                candidate = {
                    "dir": default,
                    "config": layout["config"],
                    "module": default / "linuxtoys.nix",
                    "flake": bool(layout["flake"]),
                    "source": "default",
                }
                if _entry_mtime(candidate) > _entry_mtime(recorded):
                    return {
                        **candidate,
                        "resolved": True,
                        "candidates": [],
                    }
        return {**recorded, "resolved": True, "candidates": []}

    default = default_home_dir()
    layout = _home_layout(default, allow_excluded=True)
    if layout is not None:
        return {
            "dir": default,
            "config": layout["config"],
            "module": default / "linuxtoys.nix",
            "flake": bool(layout["flake"]),
            "source": "default",
            "resolved": True,
            "candidates": [],
        }

    # On NixOS, Home Manager is commonly owned by the system configuration.
    # Without a standalone generation there is no reliable way to tell an
    # unrelated user flake from the active setup, so only explicit/recorded/
    # conventional paths may activate the standalone scope.
    if _is_nixos() and not _standalone_generation_exists():
        return {
            "dir": default,
            "config": None,
            "module": default / "linuxtoys.nix",
            "flake": False,
            "source": "unresolved",
            "resolved": False,
            "candidates": [],
        }

    discovered_all = _discover_home(include_excluded=True)
    discovered = [
        item for item in discovered_all if not item.get("excluded")
    ]
    excluded = [item for item in discovered_all if item.get("excluded")]
    if len(discovered) == 1:
        entry = {
            key: value
            for key, value in discovered[0].items()
            if key != "excluded"
        }
        return {**entry, "resolved": True, "candidates": []}
    if len(discovered) > 1:
        return {
            "dir": default,
            "config": None,
            "module": default / "linuxtoys.nix",
            "flake": False,
            "source": "unresolved",
            "resolved": False,
            "candidates": [
                os.fspath(item["dir"])
                for item in discovered + excluded
            ],
        }
    if excluded:
        # The only config-like directories are copies/backups. Do not create
        # a second environment silently; report them so the user can choose.
        return {
            "dir": default,
            "config": None,
            "module": default / "linuxtoys.nix",
            "flake": False,
            "source": "unresolved",
            "resolved": False,
            "candidates": [os.fspath(item["dir"]) for item in excluded],
        }

    # A first-time standalone setup may create the conventional directory.
    # On NixOS, Home Manager is often owned by the system configuration; a
    # missing standalone generation/config must not create a second one.
    if not _is_nixos() and not _standalone_generation_exists():
        return {
            "dir": default,
            "config": None,
            "module": default / "linuxtoys.nix",
            "flake": False,
            "source": "new",
            "resolved": True,
            "candidates": [],
        }
    return {
        "dir": default,
        "config": None,
        "module": default / "linuxtoys.nix",
        "flake": False,
        "source": "unresolved",
        "resolved": False,
        "candidates": [],
    }


def _resolve_system() -> dict:
    from_env = _system_from_env()
    if from_env is not None:
        return {**from_env, "resolved": True, "candidates": []}

    default = default_system_dir()
    # System scope is a NixOS feature. Do not resolve /etc/nixos (or a stale
    # record/discovery hit below $HOME) on another distribution: a staging or
    # cross-install configuration there is not the host's system profile.
    if not _is_nixos():
        return {
            "dir": default,
            "config": None,
            "module": default / "linuxtoys.nix",
            "flake": False,
            "source": "unavailable",
            "resolved": False,
            "candidates": [],
        }

    recorded = _state_entry("system", _system_layout)
    if recorded is not None:
        # /etc/nixos is the canonical NixOS location. A discovered path only
        # stays active while the canonical configuration is absent/stale; a
        # newer canonical config (with real NixOS evidence) takes precedence.
        if (
            recorded.get("source") == "discovered"
            and _json_path(recorded["dir"]) != _json_path(default)
        ):
            layout = _system_layout(
                default, require_evidence=True, allow_excluded=True
            )
            if layout is not None:
                candidate = {
                    "dir": default,
                    "config": layout["config"],
                    "module": default / "linuxtoys.nix",
                    "flake": bool(layout["flake"]),
                    "source": "default",
                }
                if _entry_mtime(candidate) > _entry_mtime(recorded):
                    return {
                        **candidate,
                        "resolved": True,
                        "candidates": [],
                    }
        return {**recorded, "resolved": True, "candidates": []}

    layout = _system_layout(default, allow_excluded=True)
    if layout is not None:
        return {
            "dir": default,
            "config": layout["config"],
            "module": default / "linuxtoys.nix",
            "flake": bool(layout["flake"]),
            "source": "default",
            "resolved": True,
            "candidates": [],
        }

    discovered_all = _discover_system(include_excluded=True)
    discovered = [
        item for item in discovered_all if not item.get("excluded")
    ]
    excluded = [item for item in discovered_all if item.get("excluded")]
    if len(discovered) == 1:
        entry = {
            key: value
            for key, value in discovered[0].items()
            if key != "excluded"
        }
        return {**entry, "resolved": True, "candidates": []}
    return {
        "dir": default,
        "config": None,
        "module": default / "linuxtoys.nix",
        "flake": False,
        "source": "unresolved",
        "resolved": False,
        "candidates": [
            os.fspath(item["dir"])
            for item in discovered + excluded
        ],
    }


def _cache_key():
    try:
        stat = state_path().stat()
        state_signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        state_signature = None
    return (
        state_signature,
        tuple(os.environ.get(key, "") for key in _ENV_KEYS),
    )


def resolve(refresh: bool = False) -> dict:
    """Return the active paths, discovering and recording them if needed."""
    global _CACHE
    key = _cache_key()
    if _CACHE is not None and not refresh and _CACHE[0] == key:
        return _CACHE[1]
    home = _resolve_home()
    system = _resolve_system()
    result = {"home": home, "system": system}
    _record_paths(home, system)
    _CACHE = (_cache_key(), result)
    return result


def record_flake(scope: str, directory, config=None, module=None) -> dict:
    """Record a newly generated flake as the active scope configuration."""
    if scope not in ("home-manager", "system"):
        raise ValueError("Invalid scope")
    paths = resolve()
    home = paths["home"]
    system = paths["system"]
    key = "system" if scope == "system" else "home"
    entry = paths[key]
    entry.update(
        {
            "dir": Path(directory).expanduser(),
            "config": Path(config).expanduser() if config else None,
            "module": Path(module).expanduser()
            if module
            else Path(directory).expanduser() / "linuxtoys.nix",
            "flake": True,
            "source": "generated-flake",
            "resolved": True,
            "candidates": [],
            "explicit": False,
        }
    )
    _record_paths(home, system)
    reset_cache()
    return paths


def reset_cache() -> None:
    """Forget the in-process resolution (tests and environment changes)."""
    global _CACHE
    _CACHE = None


def _shell_value(value: Path | str | None) -> str:
    if value is None:
        return ""
    return os.fspath(value)


def shell_assignments(paths: dict | None = None) -> str:
    """Render Bash assignments for the active paths."""
    paths = paths or resolve()
    home = paths["home"]
    system = paths["system"]
    fields = {
        "_NIX_ACTIVE_HOME_DIR": _shell_value(home.get("dir")),
        "_NIX_ACTIVE_HOME_CONFIG": _shell_value(home.get("config")),
        "_NIX_ACTIVE_HOME_MODULE": _shell_value(home.get("module")),
        "_NIX_ACTIVE_HOME_FLAKE": "1" if home.get("flake") else "0",
        "_NIX_ACTIVE_HOME_RESOLVED": "1" if home.get("resolved") else "0",
        "_NIX_ACTIVE_HOME_SOURCE": str(home.get("source") or ""),
        "_NIX_ACTIVE_SYSTEM_DIR": _shell_value(system.get("dir")),
        "_NIX_ACTIVE_SYSTEM_CONFIG": _shell_value(system.get("config")),
        "_NIX_ACTIVE_SYSTEM_MODULE": _shell_value(system.get("module")),
        "_NIX_ACTIVE_SYSTEM_FLAKE": "1" if system.get("flake") else "0",
        "_NIX_ACTIVE_SYSTEM_RESOLVED": "1" if system.get("resolved") else "0",
        "_NIX_ACTIVE_SYSTEM_SOURCE": str(system.get("source") or ""),
    }
    lines = [f"{key}={shlex.quote(str(value))}" for key, value in fields.items()]
    lines.append("_NIX_ACTIVE_PATHS_READY=1")
    return "\n".join(lines)


def unresolved_message(scope: str, paths: dict | None = None) -> str:
    paths = paths or resolve()
    entry = paths.get("system" if scope == "system" else "home", {})
    candidates = entry.get("candidates") or []
    if scope == "system":
        message = (
            "Could not determine the active NixOS configuration. Set "
            "NIXOS_CONFIG, NIX_PATH's nixos-config entry, "
            "LINUXTOYS_NIX_SYSTEM_DIR or LINUXTOYS_NIX_SYSTEM_MODULE to the "
            "active configuration so LinuxToys does not create a second NixOS "
            "configuration."
        )
    else:
        message = (
            "Could not determine the active Home Manager configuration. Set "
            "HOME_MANAGER_CONFIG, LINUXTOYS_NIX_HM_DIR or "
            "LINUXTOYS_NIX_HM_MODULE to the active home.nix or flake "
            "directory so LinuxToys does not create a second Home Manager "
            "environment."
        )
    if candidates:
        message += " Candidate directories: " + ", ".join(candidates)
    return message


def _main(argv: list[str] | None = None) -> int:
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "shell"
    if command == "shell":
        print(shell_assignments())
        return 0
    if command == "json":
        print(
            json.dumps(
                resolve(refresh="--refresh" in args),
                ensure_ascii=False,
                default=str,
            )
        )
        return 0
    if command == "message":
        scope = args[1] if len(args) > 1 else "home-manager"
        print(unresolved_message(scope))
        return 0
    if command == "record-flake" and len(args) >= 3:
        record_flake(
            args[1],
            args[2],
            args[3] if len(args) > 3 and args[3] else None,
            args[4] if len(args) > 4 and args[4] else None,
        )
        return 0
    print(f"Unknown command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
