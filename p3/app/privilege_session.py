#!/usr/bin/env python3
"""Short-lived privileged command session for the polkit escalation path.

LinuxToys escalates through polkit first.  ``pkexec`` authenticates a user
once, then this helper keeps a small root-owned Unix-socket broker alive for a
bounded amount of time.  Package helpers keep talking to the same broker
instead of re-prompting (or depending on a sudo timestamp), which also makes
the app usable on hosts that do not ship sudo.

The broker only accepts connections from the user who started it, re-checks
peer credentials for every request, and exits after an idle timeout.  Command
arguments and file descriptors are supplied by that same user, so the broker
carries the same local trust model as a sudo timestamp: any process running as
the authorized user can use the open session until it expires.

The helper is intentionally self-contained (standard library only), because
``pkexec`` starts it with a sanitized environment and it may be the first
Python program executed from an AppImage mount.
"""

from __future__ import annotations

import argparse
import array
import json
import os
import pwd
import select
import signal
import socket
import stat
import subprocess
import sys
import time
from typing import Any

DEFAULT_TIMEOUT = 300
MIN_TIMEOUT = 5
MAX_TIMEOUT = 3600
MAX_REQUEST_BYTES = 1 << 20

# Root commands keep the ordinary system umask, matching sudo's own default.
# Privileged helpers create system configuration that unprivileged tools must
# read later (a package manager repository file is the critical case); running
# them under the broker's private 0077 turned those files into root-only 0600
# and made dnf's unprivileged metadata preflight fail with EACCES.
CHILD_UMASK = 0o022

# sudo uses a small secure path; NixOS and the Nix profile need their system
# profile locations for systemctl/bash/nixos-rebuild to resolve after the
# caller's PATH has been reset.
ROOT_PATH = ":".join(
    (
        "/usr/local/sbin",
        "/usr/local/bin",
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
        "/run/current-system/sw/bin",
        "/run/wrappers/bin",
        "/nix/var/nix/profiles/default/bin",
    )
)

_SAFE_ENV_KEYS = (
    "COLORTERM",
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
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


def _error(message: str) -> None:
    print(f"linuxtoys-privilege: {message}", file=sys.stderr, flush=True)


def _account(uid: int) -> pwd.struct_passwd:
    try:
        return pwd.getpwuid(uid)
    except KeyError as exc:
        raise ValueError(f"unknown uid {uid}") from exc


def _validate_socket_directory(socket_path: str, uid: int) -> None:
    directory = os.path.dirname(os.path.abspath(socket_path))
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{directory} is not a directory")
    if info.st_uid != uid:
        raise ValueError(f"{directory} is not owned by uid {uid}")
    if info.st_mode & 0o077:
        raise ValueError(f"{directory} must not be accessible by other users")


def _filter_appimage_data_dirs(value: str, roots: tuple[str, ...] = ()) -> str:
    """Drop AppImage-mounted data dirs from an XDG_DATA_DIRS value.

    The LinuxToys AppImage (quick-sharun) prepends $APPDIR/share to
    XDG_DATA_DIRS, which for a mounted AppImage lives under /tmp/.mount_*.
    GLib/dconf scan every entry for dconf/profile/user; a FUSE AppImage mount
    is only readable by the user that mounted it, so the elevated root command
    logs a harmless but noisy "dconf-WARNING ... Permission denied" for each
    flatpak/gsettings call. The mount path is stale at best for root, so drop
    it (and any bundle-local entry) from the elevated environment.
    """
    kept: list[str] = []
    for entry in value.split(":"):
        if not entry or entry in kept:
            continue
        if entry.startswith("/tmp/.mount_"):
            continue
        if any(
            root and (entry == root or entry.startswith(root + "/"))
            for root in roots
        ):
            continue
        kept.append(entry)
    return ":".join(kept)


def _clean_environment(request_env: Any, uid: int) -> dict[str, str]:
    """Build the root command environment without inheriting caller state."""
    account = _account(uid)
    root = os.geteuid() == 0
    if root:
        home = "/root"
        user = "root"
        login = "root"
    else:
        home = account.pw_dir
        user = account.pw_name
        login = account.pw_name

    env = {
        "PATH": ROOT_PATH,
        "HOME": home,
        "USER": user,
        "LOGNAME": login,
        "SHELL": account.pw_shell or "/bin/sh",
        "SUDO_USER": account.pw_name,
        "SUDO_UID": str(uid),
        "SUDO_GID": str(account.pw_gid),
        # Elevated commands run without a controlling tty; keep debconf noninteractive.
        "DEBIAN_FRONTEND": "noninteractive",
    }
    if not isinstance(request_env, dict):
        return env

    for key in _SAFE_ENV_KEYS:
        value = request_env.get(key)
        if not isinstance(value, str):
            continue
        if not value or "\x00" in value:
            continue
        # NIX_CONFIG is intentionally a multi-line key/value document.
        if key != "NIX_CONFIG" and ("\n" in value or "\r" in value):
            continue
        env[key] = value

    # Keep the elevated Flatpak export directories in the search path even
    # though the caller's PATH/HOME are reset for the root command.
    roots = tuple(
        value
        for key in ("APPDIR", "SHARUN_DIR", "LINUXTOYS_APPIMAGE_DIR")
        if isinstance(request_env, dict)
        and isinstance(request_env.get(key), str)
        and (value := request_env[key].strip())
    )
    elevated_dirs = _filter_appimage_data_dirs(
        env.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share"), roots
    ) or "/usr/local/share:/usr/share"
    for export_dir in (
        "/var/lib/flatpak/exports/share",
        "/root/.local/share/flatpak/exports/share",
    ):
        if export_dir not in elevated_dirs.split(":"):
            elevated_dirs = f"{elevated_dirs}:{export_dir}"
    env["XDG_DATA_DIRS"] = elevated_dirs
    return env


def _close_fds(fds: list[int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def _recv_request(connection: socket.socket) -> dict[str, Any] | None:
    """Read one newline-terminated JSON request and any SCM_RIGHTS fds."""
    connection.settimeout(15)
    payload = b""
    received_fds: list[int] = []
    ancillary_size = socket.CMSG_SPACE(3 * array.array("i").itemsize)

    while b"\n" not in payload:
        try:
            message, ancillary, _flags, _address = connection.recvmsg(
                65536, ancillary_size
            )
        except OSError:
            _close_fds(received_fds)
            return None
        if not message:
            _close_fds(received_fds)
            return None
        payload += message
        for level, kind, data in ancillary:
            if level != socket.SOL_SOCKET or kind != socket.SCM_RIGHTS:
                continue
            array_size = array.array("i").itemsize
            valid = len(data) - (len(data) % array_size)
            if valid <= 0:
                continue
            fds = array.array("i")
            fds.frombytes(data[:valid])
            received_fds.extend(fds.tolist())
        if len(payload) > MAX_REQUEST_BYTES:
            _close_fds(received_fds)
            return None

    header, _separator, _rest = payload.partition(b"\n")
    try:
        request = json.loads(header.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _close_fds(received_fds)
        return None
    if not isinstance(request, dict):
        _close_fds(received_fds)
        return None
    request["_fds"] = received_fds
    return request


def _send_response(connection: socket.socket, response: dict[str, Any]) -> None:
    encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
    connection.sendall(encoded + b"\n")


def _write_stderr(fd: int, message: str) -> None:
    try:
        os.write(fd, message.encode("utf-8", "replace"))
    except OSError:
        pass


def _run_command(
    request: dict[str, Any], connection: socket.socket, uid: int
) -> int:
    argv = request.get("argv")
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(item, str) and item for item in argv)
    ):
        return 2

    received_fds = request.get("_fds")
    if isinstance(received_fds, list):
        fds = [fd for fd in received_fds if isinstance(fd, int)]
    else:
        fds = []

    opened: list[int] = []
    try:
        while len(fds) < 3:
            fd = os.open(os.devnull, os.O_RDWR)
            opened.append(fd)
            fds.append(fd)
    except OSError:
        _close_fds(fds)
        _close_fds(opened)
        return 1

    stdin_fd, stdout_fd, stderr_fd = fds[:3]
    env = _clean_environment(request.get("env"), uid)
    env["SUDO_COMMAND"] = " ".join(argv)
    cwd = request.get("cwd")
    if (
        not isinstance(cwd, str)
        or not cwd
        or "\x00" in cwd
        or not os.path.isabs(cwd)
        or not os.path.isdir(cwd)
    ):
        cwd = "/"
    env["PWD"] = cwd

    status = 1
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=stdin_fd,
            stdout=stdout_fd,
            stderr=stderr_fd,
            close_fds=True,
            start_new_session=True,
            # sudo-like modes for files the root command creates.
            umask=CHILD_UMASK,
        )
    except FileNotFoundError:
        _write_stderr(stderr_fd, f"linuxtoys: {argv[0]}: command not found\n")
        status = 127
    except PermissionError:
        _write_stderr(
            stderr_fd,
            f"linuxtoys: {argv[0]}: permission denied\n",
        )
        status = 126
    except (OSError, ValueError) as exc:
        _write_stderr(
            stderr_fd,
            f"linuxtoys: {argv[0]}: {getattr(exc, 'strerror', None) or exc}\n",
        )
        status = 1
    finally:
        _close_fds(opened)

    if process is None:
        _close_fds(fds)
        return status

    # Keep the session alive while the command runs.  If the client goes away
    # (Ctrl+C, terminal closed), do not leave a privileged child behind.
    while True:
        status = process.poll()
        if status is not None:
            break
        try:
            readable, _writable, _excluding = select.select(
                [connection], [], [], 0.2
            )
            if readable and connection.recv(1, socket.MSG_PEEK) == b"":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    process.wait()
                status = process.returncode
                break
        except (OSError, ValueError):
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            status = process.returncode if process.returncode is not None else 1
            break

    if status is None:
        status = 1
    if status < 0:
        status = 128 - status
    _close_fds(fds)
    return status & 0xFF


def _serve_loop(
    listener: socket.socket, socket_path: str, uid: int, timeout: int
) -> int:
    last_used = time.monotonic()
    try:
        while True:
            remaining = timeout - (time.monotonic() - last_used)
            if remaining <= 0:
                break
            listener.settimeout(max(0.05, min(remaining, 1.0)))
            try:
                connection, _address = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                continue

            with connection:
                try:
                    credentials = connection.getsockopt(
                        socket.SOL_SOCKET,
                        socket.SO_PEERCRED,
                        3 * array.array("i").itemsize,
                    )
                except OSError:
                    continue
                peer_values = array.array("i")
                peer_values.frombytes(
                    credentials[: 3 * array.array("i").itemsize]
                )
                if len(peer_values) < 3:
                    continue
                _pid, peer_uid, _peer_gid = peer_values
                if peer_uid != uid:
                    try:
                        _send_response(
                            connection,
                            {"returncode": 1, "error": "peer uid mismatch"},
                        )
                    except OSError:
                        pass
                    continue

                try:
                    request = _recv_request(connection)
                except (OSError, ValueError):
                    continue
                if request is None:
                    continue

                operation = request.get("op")
                if operation == "ping":
                    _close_fds(request.get("_fds") or [])
                    try:
                        _send_response(connection, {"returncode": 0})
                    except OSError:
                        continue
                    last_used = time.monotonic()
                    continue
                if operation == "stop":
                    _close_fds(request.get("_fds") or [])
                    try:
                        _send_response(connection, {"returncode": 0})
                    except OSError:
                        pass
                    break
                if operation != "run":
                    _close_fds(request.get("_fds") or [])
                    try:
                        _send_response(
                            connection,
                            {"returncode": 2, "error": "unknown operation"},
                        )
                    except OSError:
                        pass
                    continue

                try:
                    status = _run_command(request, connection, uid)
                except Exception:
                    _close_fds(request.get("_fds") or [])
                    status = 1
                try:
                    _send_response(connection, {"returncode": status})
                except OSError:
                    pass
                last_used = time.monotonic()
    finally:
        try:
            listener.close()
        except OSError:
            pass
        try:
            os.unlink(socket_path)
        except OSError:
            pass
    return 0


def serve(socket_path: str, uid: int, timeout: int) -> int:
    socket_path = os.path.abspath(socket_path)
    timeout = max(MIN_TIMEOUT, min(MAX_TIMEOUT, int(timeout)))

    if os.geteuid() != 0 and os.geteuid() != uid:
        _error("the privileged session must run as root (or as its own user for tests)")
        return 1
    if os.geteuid() == 0 and uid != os.getuid():
        # pkexec passes the caller identity through PKEXEC_UID.  Refuse a
        # request that tries to open a session for a different user.
        pkexec_uid = os.environ.get("PKEXEC_UID", "").strip()
        if pkexec_uid and pkexec_uid.isdigit() and int(pkexec_uid) != uid:
            _error("PKEXEC_UID does not match --uid")
            return 1
    try:
        account = _account(uid)
    except ValueError as exc:
        _error(str(exc))
        return 1

    try:
        _validate_socket_directory(socket_path, uid)
    except (OSError, ValueError) as exc:
        _error(str(exc))
        return 1

    if os.path.lexists(socket_path):
        try:
            info = os.lstat(socket_path)
            if not stat.S_ISSOCK(info.st_mode):
                _error(f"refusing to replace non-socket {socket_path}")
                return 1
            os.unlink(socket_path)
        except OSError as exc:
            _error(f"cannot remove stale socket: {exc}")
            return 1

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        listener.bind(socket_path)
        os.chmod(socket_path, 0o600)
        os.chown(socket_path, uid, account.pw_gid)
        listener.listen(8)
    except OSError as exc:
        _error(f"cannot create privilege socket: {exc}")
        listener.close()
        return 1

    try:
        pid = os.fork()
    except OSError as exc:
        _error(f"cannot daemonize privilege session: {exc}")
        listener.close()
        try:
            os.unlink(socket_path)
        except OSError:
            pass
        return 1

    if pid > 0:
        listener.close()
        return 0

    # Child: detach from the terminal and keep only the listener.  pkexec
    # waits for the parent, so authentication has already happened when the
    # caller sees the socket come up.
    try:
        os.setsid()
    except OSError:
        pass
    # Broker-private state only: commands run with CHILD_UMASK, and the socket
    # is already explicitly 0600.
    os.umask(0o077)
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)
    except OSError:
        pass

    def _terminate(_signum, _frame):
        raise SystemExit(0)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, _terminate)

    return _serve_loop(listener, socket_path, uid, timeout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="LinuxToys polkit privilege session helper"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_parser = subparsers.add_parser("serve")
    serve_parser.add_argument("--socket", required=True)
    serve_parser.add_argument("--uid", required=True, type=int)
    serve_parser.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT
    )

    arguments = parser.parse_args(argv)
    if arguments.command == "serve":
        return serve(arguments.socket, arguments.uid, arguments.timeout)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
