#!/usr/bin/env python3
"""Client for the LinuxToys polkit privilege session.

The Bash core calls this helper instead of invoking sudo directly.  The first
call starts ``privilege_session.py`` through ``pkexec`` (polkit), then every
subsequent privileged command is sent to the already-authenticated root broker.
The broker exits after a sliding idle timeout, so a run keeps its authorization
while it works but the permission does not live forever.

Exit codes are part of the shell contract:

  0  success
  2  command could not be executed / protocol error
  3  no polkit session is available; the caller should use its sudo fallback
  4  polkit authentication was refused or cancelled
"""

from __future__ import annotations

import argparse
import array
import fcntl
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_TIMEOUT = 300
MIN_TIMEOUT = 5
MAX_TIMEOUT = 3600
SOCKET_NAME = "privilege.sock"
LOCK_NAME = "privilege.lock"
BROKER_NAME = "privilege_session.py"

# These are the only files an AppImage/package needs.  polkit is a host
# service, so its launchers are resolved from the host instead of being
# bundled.
_PKEXEC_CANDIDATES = (
    "/usr/bin/pkexec",
    "/run/wrappers/bin/pkexec",
)


def _runtime_dir() -> str:
    """Return a private directory shared by this user's LinuxToys processes."""
    uid = os.getuid()
    candidates: list[str] = []
    base = os.environ.get("XDG_RUNTIME_DIR", "")
    if base:
        candidates.append(os.path.join(base, "linuxtoys"))
    candidates.append(os.path.join(tempfile.gettempdir(), f"linuxtoys-{uid}"))

    for candidate in candidates:
        candidate = os.path.abspath(candidate)
        if len(os.path.join(candidate, SOCKET_NAME)) >= 100:
            # Unix-domain socket paths are limited to ~108 bytes; a long
            # XDG_RUNTIME_DIR still has the shorter /tmp fallback.
            continue
        try:
            os.makedirs(candidate, mode=0o700, exist_ok=True)
            info = os.stat(candidate)
            if info.st_uid != uid or not stat.S_ISDIR(info.st_mode):
                continue
            if info.st_mode & 0o077:
                os.chmod(candidate, 0o700)
                info = os.stat(candidate)
                if info.st_mode & 0o077:
                    continue
            return candidate
        except OSError:
            continue
    raise RuntimeError("could not create a private LinuxToys runtime directory")


def _socket_path() -> str:
    return os.path.join(_runtime_dir(), SOCKET_NAME)


def _timeout() -> int:
    raw = os.environ.get("LINUXTOYS_PRIV_TIMEOUT", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, value))


def _gui_mode() -> bool:
    """Whether polkit should use the desktop agent instead of its tty agent."""
    if os.environ.get("DISABLE_ZENITY") == "1":
        return False
    return bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def _pkexec_path() -> str:
    override = os.environ.get("LINUXTOYS_PKEXEC", "").strip()
    if override:
        return override if os.path.isfile(override) and os.access(override, os.X_OK) else ""
    for candidate in _PKEXEC_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("pkexec")
    return found or ""


def _broker_python() -> str:
    """Choose a Python that can run the stdlib-only broker as root.

    A packaged distro install should use the system interpreter.  AppImages and
    Nix wrappers can expose their own interpreter through ``python3``; the
    helper never needs PyGObject or any bundled module.
    """
    override = os.environ.get("LINUXTOYS_PRIV_PYTHON", "").strip()
    candidates: list[str] = []
    if override:
        candidates.append(override)
    candidates.extend(
        ("/usr/bin/python3", shutil.which("python3") or "", sys.executable)
    )
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


def _broker_script() -> str:
    path = Path(__file__).resolve().with_name(BROKER_NAME)
    return str(path) if path.is_file() else ""


def _broker_command() -> list[str]:
    pkexec = _pkexec_path()
    python = _broker_python()
    script = _broker_script()
    if not pkexec or not python or not script:
        return []
    try:
        socket_path = _socket_path()
    except RuntimeError:
        return []

    command = [pkexec]
    if _gui_mode():
        # The desktop's polkit agent is the intended surface in GUI sessions;
        # TUI/CLI keep pkexec's text agent so the prompt stays in the
        # terminal. The helper's own password dialog is the fallback when the
        # broker cannot start (owned by the Bash layer).
        command.append("--disable-internal-agent")
    command.extend(
        [
            python,
            "-I",
            script,
            "serve",
            "--socket",
            socket_path,
            "--uid",
            str(os.getuid()),
            "--timeout",
            str(_timeout()),
        ]
    )
    return command


def _connect(path: str, timeout: float = 0.5) -> socket.socket | None:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(path)
    except OSError:
        connection.close()
        return None
    return connection


def _read_response(connection: socket.socket) -> dict:
    payload = b""
    while b"\n" not in payload:
        chunk = connection.recv(65536)
        if not chunk:
            raise RuntimeError("privilege session closed the connection")
        payload += chunk
        if len(payload) > 1 << 20:
            raise RuntimeError("privilege session response is too large")
    header, _separator, _rest = payload.partition(b"\n")
    response = json.loads(header.decode("utf-8"))
    if not isinstance(response, dict):
        raise RuntimeError("invalid privilege session response")
    return response


def _available(path: str) -> bool:
    """Return whether the broker socket accepts connections.

    A live broker can be busy executing one command, so a full ping would
    time out while the request is queued and make the Bash layer start a
    second broker (or fall back to sudo) unnecessarily.  A refused connection
    is the reliable stale-socket signal.
    """
    connection = _connect(path, timeout=0.4)
    if connection is None:
        return False
    connection.close()
    return True


def _refresh_session(path: str) -> int:
    connection = _connect(path, timeout=0.4)
    if connection is None:
        return 3
    try:
        connection.sendall(b'{"op":"ping"}\n')
        connection.settimeout(0.8)
        response = _read_response(connection)
        return 0 if response.get("returncode") == 0 else 3
    except (OSError, RuntimeError, ValueError):
        return 3
    finally:
        connection.close()


def session_available() -> bool:
    if os.environ.get("LINUXTOYS_PRIV_DISABLE") == "1":
        return False
    try:
        path = _socket_path()
    except RuntimeError:
        return False
    return _available(path)


def _start_session() -> int:
    if os.environ.get("LINUXTOYS_PRIV_DISABLE") == "1":
        return 3
    command = _broker_command()
    if not command:
        return 3

    try:
        path = _socket_path()
    except RuntimeError:
        return 3

    if _available(path):
        return 0

    lock_path = os.path.join(os.path.dirname(path), LOCK_NAME)
    try:
        lock_file = open(lock_path, "a+", encoding="utf-8")
    except OSError:
        return 3

    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        except OSError:
            return 3
        if _available(path):
            return 0

        # Remove a socket left behind by a crashed session.  The broker itself
        # also checks that the path is a socket before replacing it.
        try:
            info = os.lstat(path)
            if stat.S_ISSOCK(info.st_mode):
                os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            return 3

        env = os.environ.copy()
        # Keep pkexec's own diagnostics/prompts in English so the TUI can
        # recognize a text-mode password prompt and the GUI fallback can
        # distinguish a missing agent from a user cancellation. The desktop
        # polkit agent is a separate process with its own localized UI.
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        env["LANGUAGE"] = "C"

        try:
            if _gui_mode():
                result = subprocess.run(
                    command,
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=300,
                    check=False,
                )
                stderr = (result.stderr or "").lower()
                unavailable = (
                    "authentication agent" in stderr
                    or "system bus" in stderr
                    or "not found" in stderr
                    or "cannot execute" in stderr
                )
            else:
                result = subprocess.run(
                    command,
                    env=env,
                    timeout=300,
                    check=False,
                )
                unavailable = False
        except (OSError, subprocess.TimeoutExpired):
            return 3

        if result.returncode == 0:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _available(path):
                    return 0
                time.sleep(0.05)
            return 3
        if result.returncode == 126:
            # pkexec uses 126 for an authorization refusal/cancellation.  In a
            # GUI session a missing agent is also reported this way; the
            # stderr check keeps the internal password prompt available for
            # that environment without prompting again after a real cancel.
            if _gui_mode() and unavailable:
                return 3
            return 4
        return 3
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_file.close()


def ensure_session() -> int:
    if session_available():
        return 0
    return _start_session()


def _stdio_fd(fd: int) -> int:
    try:
        os.fstat(fd)
        return fd
    except OSError:
        return os.open(os.devnull, os.O_RDWR)


def run_command(argv: list[str], *, start_session: bool = True) -> int:
    if not argv:
        return 2
    if os.geteuid() == 0:
        try:
            os.execvp(argv[0], argv)
        except OSError:
            return 127

    if start_session:
        status = ensure_session()
        if status != 0:
            return status

    try:
        path = _socket_path()
    except RuntimeError:
        return 3
    connection = _connect(path, timeout=1.0)
    if connection is None:
        return 3

    stdin_fd = _stdio_fd(0)
    stdout_fd = _stdio_fd(1)
    stderr_fd = _stdio_fd(2)
    fds = [stdin_fd, stdout_fd, stderr_fd]
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = "/"
    payload = {
        "op": "run",
        "argv": argv,
        "cwd": cwd,
        "env": {
            key: os.environ.get(key, "")
            for key in (
                "DBUS_SESSION_BUS_ADDRESS",
                "DISPLAY",
                "COLORTERM",
                "LANG",
                "LANGUAGE",
                "LC_ALL",
                "LC_CTYPE",
                "LC_MESSAGES",
                "LOCALE_ARCHIVE",
                "NIX_CONFIG",
                "NIX_PATH",
                "NO_COLOR",
                "TERM",
                "TZ",
                "TZDIR",
                "WAYLAND_DISPLAY",
                "XAUTHORITY",
                "XDG_CURRENT_DESKTOP",
                "XDG_DATA_DIRS",
                "XDG_RUNTIME_DIR",
            )
            if os.environ.get(key)
        },
    }
    header = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    ancillary = [
        (socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))
    ]
    try:
        sent = connection.sendmsg([header], ancillary)
        if sent < len(header):
            connection.sendall(header[sent:])
    except OSError:
        return 3
    try:
        connection.settimeout(None)
        response = _read_response(connection)
        return int(response.get("returncode", 1))
    except (OSError, RuntimeError, ValueError):
        # The command may already have started; do not let the Bash layer
        # retry it through sudo just because the response was lost.
        return 2
    finally:
        for fd in (stdin_fd, stdout_fd, stderr_fd):
            if fd > 2:
                try:
                    os.close(fd)
                except OSError:
                    pass
        connection.close()


def sudo_command(arguments: list[str]) -> int:
    """Compatibility entry point for the exported Bash ``sudo`` function.

    Catalog scripts use bare ``sudo`` for repository files, udev rules and
    vendor installers.  The wrapper understands the option subset those
    scripts use, so the same broker serves them without a sudo ticket.
    """
    noninteractive = False
    reset_requested = False
    user = ""
    command: list[str] = []
    index = 0

    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            command = arguments[index + 1 :]
            break
        if argument in ("-V", "--version", "-h", "--help"):
            # Let the real sudo binary answer introspection requests; a
            # broker is not a sudo implementation.
            return 3
        if argument in ("-v", "--validate"):
            if os.geteuid() == 0:
                return 0
            if noninteractive:
                return 0 if session_available() else 3
            try:
                path = _socket_path()
            except RuntimeError:
                return _start_session()
            if session_available():
                if _refresh_session(path) == 0:
                    return 0
                # The broker may be busy with a long command; a connectable
                # socket still means the authorization is held.
                return 0 if session_available() else 3
            return ensure_session()
        if argument in ("-k", "--reset-timestamp"):
            # sudo accepts -k either alone (invalidate and exit) or before a
            # command (ignore cached credentials, authenticate, run). The
            # broker has no timestamp ticket, so with a command the flag is
            # deliberately a no-op: the run already carries the authorization
            # obtained for this LinuxToys session. Without a command it keeps
            # its standalone meaning and stops the broker session.
            reset_requested = True
            index += 1
            continue
        if argument in ("-K", "--remove-timestamp"):
            # sudo refuses to combine -K with a command; it only removes
            # cached credentials, which is exactly what stopping the broker
            # does here.
            return 0 if os.geteuid() == 0 else stop_session()
        if argument in ("-l", "--list", "-ll"):
            # The broker authorizes arbitrary root commands, so its sudoers
            # equivalent is "allowed". Give the real sudo fallback a chance
            # only when no broker is active.
            return 0 if session_available() else 3
        if argument in ("-n", "--non-interactive"):
            noninteractive = True
            index += 1
            continue
        if argument in ("-S", "--stdin"):
            index += 1
            continue
        if argument in ("-E", "--preserve-env") or argument.startswith(
            "--preserve-env="
        ):
            index += 1
            continue
        if argument in ("-H", "--set-home", "-i", "--login", "-s", "--shell"):
            index += 1
            continue
        if argument in ("-u", "--user"):
            if index + 1 >= len(arguments):
                return 2
            user = arguments[index + 1]
            index += 2
            continue
        if argument.startswith("--user="):
            user = argument.split("=", 1)[1]
            index += 1
            continue
        if argument.startswith("-u") and len(argument) > 2:
            user = argument[2:]
            index += 1
            continue
        if argument in (
            "-p",
            "--prompt",
            "-g",
            "--group",
            "-C",
            "--close-from",
            "-D",
            "--chdir",
            "-r",
            "--role",
            "-t",
            "--type",
            "-T",
            "--command-timeout",
            "-R",
            "--chroot",
        ):
            if index + 1 >= len(arguments):
                return 2
            index += 2
            continue
        if argument.startswith("-"):
            index += 1
            continue
        command = arguments[index:]
        break

    if not command:
        if reset_requested:
            return 0 if os.geteuid() == 0 else stop_session()
        return 2
    if user and user not in ("root", "0"):
        command = ["runuser", "-u", user, "--", *command]
    if os.geteuid() == 0:
        return run_command(command, start_session=False)
    if noninteractive:
        if not session_available():
            return 3
    else:
        status = ensure_session()
        if status != 0:
            return status
    return run_command(command, start_session=False)


def stop_session() -> int:
    try:
        path = _socket_path()
    except RuntimeError:
        return 0
    connection = _connect(path, timeout=0.4)
    if connection is None:
        return 0
    try:
        connection.sendall(b'{"op":"stop"}\n')
        connection.settimeout(1.0)
        _read_response(connection)
    except (OSError, RuntimeError, ValueError):
        pass
    finally:
        connection.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="LinuxToys polkit privilege session client"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("status")
    subparsers.add_parser("ensure")
    subparsers.add_parser("stop")
    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("arguments", nargs=argparse.REMAINDER)
    sudo_parser = subparsers.add_parser("sudo")
    sudo_parser.add_argument("arguments", nargs=argparse.REMAINDER)

    arguments = parser.parse_args(argv)
    if arguments.command == "status":
        return 0 if session_available() else 3
    if arguments.command == "ensure":
        return ensure_session()
    if arguments.command == "stop":
        return stop_session()
    if arguments.command == "run":
        command = list(arguments.arguments)
        if command and command[0] == "--":
            command.pop(0)
        return run_command(command)
    if arguments.command == "sudo":
        command = list(arguments.arguments)
        if command and command[0] == "--":
            command.pop(0)
        return sudo_command(command)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        # Closing the client socket makes the broker terminate the command
        # process group, so Ctrl+C cancels a long privileged operation too.
        raise SystemExit(130)
