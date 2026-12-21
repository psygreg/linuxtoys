#!/usr/bin/env python3
"""User service for the non-NixOS Nix GPU integration.

A system service cannot switch the desktop user's Home Manager profile, so the
Nix subsystem installs a *user* unit instead. It starts after
``graphical-session.target`` (the polkit/askpass privilege prompt needs the desktop
session) and runs ``linuxtoys --nix-gpu-refresh``. The refresh command is a
no-op unless the pinned Home Manager NVIDIA driver version no longer matches
the loaded host driver, the PRIME offload profile no longer matches the current
GPU set, the legacy global graphics environment still exists, or the 32-bit
graphics bundle needs a rebuild.

The unit is installed by ``nixsys.bash`` after ``nix_subsystem_ensure`` /
``nix_setup`` have prepared the GPU integration. It uses the same launcher
resolution as the MCP user service: AppImages re-execute themselves, packages
use their exported ``LINUXTOYS_LAUNCHER``, and everything else runs this app
tree's ``linuxtoys.py``.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
P3_DIR = APP_DIR.parent
if str(P3_DIR) not in sys.path:
    sys.path.insert(0, str(P3_DIR))

from app import nix_catalog  # noqa: E402
from app.atomic_io import atomic_write_text  # noqa: E402

UNIT_NAME = "linuxtoys-nix-gpu-refresh.service"
SESSION_ENV_KEYS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS",
    "GDK_BACKEND",
    "XDG_CURRENT_DESKTOP",
)
EMBEDDED_UNIT_TEMPLATE = """[Unit]
Description=LinuxToys Nix GPU driver refresh
Documentation=https://linux.toys
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=oneshot
ExecStart=@EXEC_START@
TimeoutStartSec=1800
Nice=10
SuccessExitStatus=100
@ENVIRONMENT_LINES@
[Install]
WantedBy=graphical-session.target
"""


def user_unit_dir() -> str:
    override = os.environ.get("LINUXTOYS_NIX_GPU_UNIT_DIR")
    if override:
        return override
    return os.path.join(
        os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
        "systemd",
        "user",
    )


def user_unit_path() -> str:
    return os.path.join(user_unit_dir(), UNIT_NAME)


def bundled_unit_path() -> str:
    candidate = os.path.join(P3_DIR, "systemd", UNIT_NAME)
    return candidate if os.path.isfile(candidate) else ""


def _exec_start() -> str:
    """ExecStart for the installation that is installing the unit."""
    appimage = os.environ.get("APPIMAGE")
    if appimage and os.path.isfile(appimage):
        return f"{os.path.abspath(appimage)} --nix-gpu-refresh"
    launcher = os.environ.get("LINUXTOYS_LAUNCHER")
    if launcher and os.path.isfile(launcher):
        return f"{os.path.abspath(launcher)} --nix-gpu-refresh"
    entry = P3_DIR / "linuxtoys.py"
    python = sys.executable or "/usr/bin/python3"
    return f"{python} {entry} --nix-gpu-refresh"


def build_unit_text(session_env=None) -> str:
    """Render the user unit, baking the graphical session env for askpass."""
    session_env = session_env if session_env is not None else os.environ
    environment_lines = []
    for key in SESSION_ENV_KEYS:
        value = str(session_env.get(key) or "").strip()
        if value and "\n" not in value and "\r" not in value:
            environment_lines.append(f'Environment="{key}={value}"')

    template = EMBEDDED_UNIT_TEMPLATE
    bundled = bundled_unit_path()
    if bundled:
        try:
            template = Path(bundled).read_text(encoding="utf-8")
        except OSError:
            template = EMBEDDED_UNIT_TEMPLATE

    return template.replace("@EXEC_START@", _exec_start()).replace(
        "@ENVIRONMENT_LINES@",
        "\n".join(environment_lines) + "\n" if environment_lines else "",
    )


def _systemctl(*args):
    binary = shutil.which("systemctl")
    if binary is None:
        return None, "systemctl is not available on this system."
    env = os.environ.copy()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime_dir
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        bus = os.path.join(runtime_dir, "bus")
        if os.path.exists(bus):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    try:
        result = subprocess.run(
            [binary, "--user", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f"systemctl failed: {error}"
    if result.returncode != 0:
        return None, (result.stderr or result.stdout or "systemctl failed").strip()
    return (result.stdout or "").strip(), ""


def _enable_by_symlink() -> bool:
    """Enable the unit without a running user manager (headless setup)."""
    unit_path = user_unit_path()
    wants_dir = os.path.join(user_unit_dir(), "graphical-session.target.wants")
    link = os.path.join(wants_dir, UNIT_NAME)
    try:
        os.makedirs(wants_dir, exist_ok=True)
        if os.path.lexists(link):
            return True
        os.symlink(unit_path, link)
    except OSError:
        return False
    return True


def install(session_env=None):
    """Install (or refresh) and enable the user unit; no root required."""
    if os.geteuid() == 0:
        return False, "the Nix GPU refresh unit must be installed as the desktop user."
    if shutil.which("systemctl") is None:
        return False, "systemctl is not available on this system."
    unit_dir = user_unit_dir()
    try:
        os.makedirs(unit_dir, exist_ok=True)
        atomic_write_text(user_unit_path(), build_unit_text(session_env), mode=0o644)
    except OSError as error:
        return False, f"could not write {UNIT_NAME}: {error}"
    _output, error = _systemctl("daemon-reload")
    if error:
        # A setup performed from a TTY/SSH has no running user manager. The
        # unit still works at the next graphical login if its wants symlink is
        # written directly.
        if _enable_by_symlink():
            return True, user_unit_path()
        return False, error
    _output, error = _systemctl("enable", UNIT_NAME)
    if error:
        if _enable_by_symlink():
            return True, user_unit_path()
        return False, error
    return True, user_unit_path()


def uninstall():
    """Disable and remove the user unit; no root required.

    Cleanup also works from headless/no-bus sessions: systemctl failures are
    ignored as long as the unit files are removed.
    """
    has_systemctl = shutil.which("systemctl") is not None
    if has_systemctl:
        # Best-effort disable; a missing or inactive unit is fine here.
        _systemctl("disable", UNIT_NAME)
    try:
        os.unlink(user_unit_path())
    except FileNotFoundError:
        pass
    except OSError as error:
        return False, f"could not remove {UNIT_NAME}: {error}"
    for wants in (
        os.path.join(user_unit_dir(), "graphical-session.target.wants", UNIT_NAME),
        os.path.join(user_unit_dir(), "default.target.wants", UNIT_NAME),
    ):
        try:
            os.unlink(wants)
        except FileNotFoundError:
            pass
        except OSError as error:
            return False, f"could not remove {wants}: {error}"
    if has_systemctl:
        # Best-effort reload; a headless setup has no running user manager.
        _systemctl("daemon-reload")
    return True, ""


def _session_environment() -> dict[str, str]:
    """Prefer the user manager's current graphical-session variables.

    Units installed from a TTY/headless setup have no DISPLAY/WAYLAND_DISPLAY
    to bake, and baked values can go stale when the session type changes.
    The user manager normally has the current values imported; query them so
    the polkit agent and the fallback password dialog can still run.
    """
    env = os.environ.copy()
    output, error = _systemctl("show-environment")
    if error:
        return env
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in SESSION_ENV_KEYS and value:
            env[key] = value
    return env


def _refresh_environment() -> dict[str, str]:
    env = _session_environment()
    env["SCRIPT_DIR"] = str(P3_DIR)
    env["NIX_OPS"] = "1"
    env["LINUXTOYS_NIX_GPU_BOOT_REFRESH"] = "1"
    path_entries = []
    nix = nix_catalog.nix_executable()
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.expanduser(
        "~/.local/state"
    )
    candidates = [
        os.path.dirname(nix) if nix else "",
        os.path.expanduser("~/.nix-profile/bin"),
        os.path.expanduser("~/.local/state/nix/profile/bin"),
        os.path.join(state_home, "nix/profiles/profile/bin"),
        os.path.join(state_home, "nix/profiles/home-manager/bin"),
        "/nix/var/nix/profiles/default/bin",
    ]
    for candidate in candidates:
        if candidate and os.path.isdir(candidate) and candidate not in path_entries:
            path_entries.append(candidate)
    current = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(path_entries + ([current] if current else []))
    channels = os.path.expanduser("~/.nix-defexpr/channels")
    if "nixpkgs=" not in env.get("NIX_PATH", "") and os.path.isdir(
        os.path.join(channels, "nixpkgs")
    ):
        existing = env.get("NIX_PATH", "")
        env["NIX_PATH"] = f"nixpkgs={channels}/nixpkgs" + (
            f":{existing}" if existing else ""
        )
    return env


def _refresh_lock():
    """Return an open lock handle, or None when another refresh is running."""
    lock_dir = Path(nix_catalog.CACHE_DIR).parent / "nix"
    lock_path = lock_dir / "gpu-refresh.lock"
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "w", encoding="utf-8")
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _stale_unit_installed() -> bool:
    """True when the unit file or either wants symlink is still present."""
    paths = [user_unit_path()]
    for target in ("graphical-session.target.wants", "default.target.wants"):
        paths.append(os.path.join(user_unit_dir(), target, UNIT_NAME))
    return any(os.path.lexists(path) for path in paths)


def refresh() -> int:
    """Refresh the LinuxToys Nix GPU integration when it is actually stale."""
    if os.geteuid() == 0:
        return 0
    if not nix_catalog.enabled():
        return 0
    if not nix_catalog.gpu_setup_required():
        # A unit left behind by a misdetected non-GregOS setup should remove
        # itself once the host no longer needs the genericLinux GPU integration.
        if _stale_unit_installed():
            uninstall()
        return 0
    if not nix_catalog.home_manager_available():
        return 0
    paths = nix_catalog.active_paths()
    if not paths.get("home", {}).get("resolved"):
        return 0
    if not nix_catalog.gpu_configured():
        # Never enable the GPU integration from a login service; that is an
        # explicit setup action.
        return 0
    if nix_catalog.gpu_setup_ready():
        return 0

    lock = _refresh_lock()
    if lock is None:
        return 0
    try:
        print(
            "LinuxToys: Nix GPU setup is stale; refreshing the Home Manager "
            "integration...",
            flush=True,
        )
        bridge = (
            "set -e\n"
            'source "$SCRIPT_DIR/libs/linuxtoys.bash"\n'
            "nix_gpu_boot_refresh\n"
        )
        try:
            result = subprocess.run(
                ["bash", "-c", bridge],
                env=_refresh_environment(),
                timeout=1800,
                check=False,
            )
        except subprocess.TimeoutExpired:
            print("LinuxToys: Nix GPU refresh timed out.", file=sys.stderr)
            return 124
        except OSError as error:
            print(f"LinuxToys: could not start the Nix GPU refresh: {error}", file=sys.stderr)
            return 1
        return result.returncode
    finally:
        lock.close()


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    command = arguments[0] if arguments else "status"
    if command == "install":
        success, message = install()
        if not success:
            print(f"Nix GPU refresh service: {message}", file=sys.stderr)
            return 1
        print(message)
        return 0
    if command == "uninstall":
        success, message = uninstall()
        if not success:
            print(f"Nix GPU refresh service: {message}", file=sys.stderr)
            return 1
        return 0
    if command == "refresh":
        return refresh()
    if command == "offload-profile":
        profile = nix_catalog.gpu_offload_profile()
        if profile is None:
            print("offload_required=0")
        else:
            print("offload_required=1")
            print(f"offload_install={profile['install']}")
            print(f"offload_card={profile['card']}")
        return 0
    if command == "status":
        print(user_unit_path())
        return 0
    print(
        "usage: nix_gpu_service.py {install|uninstall|refresh|offload-profile|status}",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
