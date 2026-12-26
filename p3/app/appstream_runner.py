"""Persistent hidden-PTY runner and session queue for AppStream installations."""

import os
import re
import shutil
from collections import deque
import select
import shlex
import subprocess
import tempfile
import time
import threading
import uuid

from . import homebrew_catalog, appimage_catalog, package_guard
from . import aur_security, disk_space, flatpak_residue
from .antenna import antenna
from .gtk_common import GLib, resolve_symbolic_icon
from .library_loader import bash_executable, script_command, script_environment
from .appstream_resolver import resolve_native_appstream_package
from .appstream_logs import (
    appstream_log_path,
    appstream_log_directory,
    append_appstream_log,
)
from .term_registry import ExecutionRegistry


class _StallTimeout(RuntimeError):
    """Raised when a job's PTY transcript goes quiet and never resumes."""


class AppStreamRunner:
    """Serialize AppStream jobs through one session-lifetime PTY."""

    # Exit code for jobs refused because another package-manager process is
    # already running (see _native_transaction_conflict). Distinct from 0, 100
    # and the AUR security codes so callers can tell a refusal from a failure.
    _NATIVE_TRANSACTION_BUSY_EXIT = 90

    # PTY captures contain terminal protocol that VTE normally consumes rather
    # than displays. Keep failure dialogs textual without changing the terminal
    # session itself.
    _ANSI_CSI_RE = re.compile(
        rb"\x1b\[[0-?]*[ -/]*[@-~]"
    )
    _ANSI_OSC_RE = re.compile(
        rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    )
    _ANSI_SINGLE_RE = re.compile(
        rb"\x1b[@-_]"
    )
    # ESC with intermediate bytes, e.g. the character-set designation
    # ESC ( B that otherwise survives as a literal "(B" in logs.
    _ANSI_ESC_INTERMEDIATE_RE = re.compile(
        rb"\x1b[ -/]+[0-?]*[@-~]"
    )

    # Internal result used when the AUR pre-install inspection blocks a package.
    _AUR_SECURITY_BLOCKED = aur_security.AUR_SECURITY_BLOCKED
    _AUR_SECURITY_UNAVAILABLE = aur_security.AUR_SECURITY_UNAVAILABLE

    # Exit code for a job whose PTY transcript stopped making progress (e.g. a
    # hidden `sudo` password prompt the marker can never follow, or a completion
    # marker that was lost). Distinct from the other codes so a stall is reported
    # as a failure rather than leaving the record stuck in "running" forever.
    _STALL_EXIT = 124

    # A job may legitimately spend a long time downloading/building without
    # emitting its completion marker, but it must keep producing PTY output.
    # This is the maximum time we wait after the *last* byte of output before
    # declaring the job stalled and recovering the queue. It is deliberately
    # generous: quiet-but-alive package managers pause between progress lines.
    _STALL_IDLE_TIMEOUT = 300.0

    # Upper bound on how long a terminal viewer will wait to take the package
    # managers from the background queue. The job it waits for is itself bounded
    # by _STALL_IDLE_TIMEOUT, so this is only a backstop against a pathological
    # hold; it is generous enough never to fire during normal operation.
    _EXCLUSIVE_WAIT_TIMEOUT = 900.0

    def __init__(self, parent):
        self.parent = parent
        self._jobs = deque()
        self._records = []
        self._condition = threading.Condition()
        self._thread = None
        self._process = None
        self._master_fd = None
        self._stopping = threading.Event()
        self._start_lock = threading.Lock()
        # Serialization against terminal-viewer operations: _exclusive_hold is
        # set while a terminal operation waits for/holds the package managers,
        # and _job_active is True while one queued job executes. _exclusive_holders
        # tracks who holds the lock so an abandoned hold can never park the queue.
        self._exclusive_hold = False
        self._exclusive_holders = set()
        self._job_active = False
        self._current_job_output_parts = []
        self._change_notify_lock = threading.Lock()
        self._change_notify_source_id = None

    def _record_job_output(self, output):
        if output:
            self._current_job_output_parts.append(output)

    def has_active_or_queued_jobs(self):
        """Whether a job is executing or records are waiting in the queue."""
        with self._condition:
            return self._job_active or bool(self._jobs)

    def request_exclusive_hold(self, owner=None):
        """Block until the runner is idle with the queue held for a caller.

        Intended for terminal-viewer operations, which share the package
        managers with queued jobs: the hold prevents the next queued record
        from starting, and the wait ends as soon as the in-flight job does.

        ``owner`` identifies the holder so a hold whose caller disappears (its
        view is destroyed before the wait is granted) cannot park the queue
        forever. Returns a token to pass to release_exclusive_hold(), or None
        when the runner is shutting down. The legacy no-owner form is still
        accepted and behaves as before.
        """
        with self._condition:
            token = owner if owner is not None else object()
            self._exclusive_hold = True
            self._exclusive_holders.add(token)
            # Bound the wait: a job that is itself stuck should not be able to
            # block this caller forever. _read_until_marker already bounds the
            # job, but keep a generous ceiling here as a backstop.
            deadline = time.monotonic() + self._EXCLUSIVE_WAIT_TIMEOUT
            while not self._stopping.is_set() and self._job_active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._condition.wait(timeout=min(0.5, remaining))
            if self._stopping.is_set():
                self._release_holder_locked(token)
                return None
            return token

    def release_exclusive_hold(self, token=None):
        """Resume queue processing after a request_exclusive_hold() session."""
        with self._condition:
            self._release_holder_locked(token)

    def _release_holder_locked(self, token):
        """Drop one holder; the queue resumes once no holders remain."""
        if token is not None:
            self._exclusive_holders.discard(token)
        else:
            self._exclusive_holders.clear()
        # A hold with no surviving owner is a bug/hang waiting to happen: never
        # keep the queue parked for a caller that will never release it.
        self._exclusive_hold = bool(self._exclusive_holders)
        self._condition.notify_all()

    def enqueue(self, scripts, *, deferred=False):
        if not scripts:
            return []
        if not deferred:
            self._ensure_started()
        added = []
        with self._condition:
            for script_info in scripts:
                record = {
                    "id": uuid.uuid4().hex,
                    "info": dict(script_info),
                    "name": script_info.get("name", "Unknown application"),
                    "icon": script_info.get("icon", "application-x-executable"),
                    "status": "standby" if deferred else "queued",
                    "exit_code": None,
                    "failure_reason": "",
                }
                self._records.append(record)
                if not deferred:
                    self._jobs.append(record)
                added.append(record["id"])
            self._condition.notify()
        self._notify_changed()
        return added

    def enqueue_deferred(self, scripts):
        return self.enqueue(scripts, deferred=True)

    @staticmethod
    def terminal_script_identity(info: dict) -> str:
        """Stable identity for a terminal-staged script or repository entry.

        A repository script changes its concrete path when it is materialized;
        both stages still carry the same repo:// reference, so that reference
        (with its optional repo/name metadata) identifies the logical entry.
        Ordinary scripts are identified by their path.
        """
        if not isinstance(info, dict):
            return ""
        name = str(info.get("name") or "").strip()
        repo = info.get("repo")
        virtual_path = info.get("virtual_path")
        path = info.get("path")
        repo_ref = ""
        for value in (virtual_path, path):
            if isinstance(value, str) and value.startswith("repo://"):
                repo_ref = value.strip()
                break
        if repo_ref:
            parts = ["repo", repo_ref]
            if isinstance(repo, dict):
                parts.extend(
                    f"{key}={repo[key]}"
                    for key in sorted(repo, key=lambda item: str(item))
                )
            elif repo:
                parts.append(str(repo))
            if name:
                parts.append(name)
            return "|".join(parts)
        if isinstance(path, str) and path.strip():
            return "path|" + path.strip()
        if repo:
            return "meta|" + str(repo) + ("|" + name if name else "")
        if name:
            return "name|" + name
        return ""

    def enqueue_terminal_scripts_deferred(
        self, scripts_infos: list[dict]
    ) -> list[str]:
        """Stage scripts for the terminal viewer without creating hidden jobs."""
        added = []
        with self._condition:
            for info in scripts_infos:
                if not isinstance(info, dict):
                    continue
                record = {
                    "id": uuid.uuid4().hex,
                    "info": dict(info),
                    "name": info.get("name", "Unknown application"),
                    "icon": info.get("icon", "application-x-executable"),
                    "status": "standby",
                    "exit_code": None,
                    "failure_reason": "",
                    "action": "terminal_script",
                    "identity": self.terminal_script_identity(info),
                }
                self._records.append(record)
                added.append(record["id"])
        if added:
            self._notify_changed()
        return added

    def has_pending_terminal_script(self, info: dict) -> bool:
        identity = self.terminal_script_identity(info)
        if not identity:
            return False
        with self._condition:
            return any(
                record.get("action") == "terminal_script"
                and record.get("identity") == identity
                and record["status"] in ("standby", "queued", "running")
                for record in self._records
            )

    def prepare_terminal_batch(self) -> list[dict]:
        """Promote staged terminal scripts to queued and hand their infos out."""
        with self._condition:
            selected = [
                record for record in self._records
                if record.get("action") == "terminal_script"
                and record["status"] == "standby"
            ]
            if not selected:
                return []
            batch = []
            for record in selected:
                record["status"] = "queued"
                record["exit_code"] = None
                record["failure_reason"] = ""
                info = dict(record["info"])
                info["_terminal_queue_record_id"] = record["id"]
                batch.append(info)
        self._notify_changed()
        return batch

    def set_terminal_script_status(
        self,
        record_id: str,
        status: str,
        exit_code: int | None = None,
        failure_reason: str = "",
    ) -> bool:
        """Apply a viewer-reported transition; ignore late/duplicate updates."""
        if status not in ("running", "success", "failed", "cancelled") or not record_id:
            return False
        changed = False
        with self._condition:
            for record in self._records:
                if record.get("id") != record_id or record.get("action") != "terminal_script":
                    continue
                current = record["status"]
                if current not in ("queued", "running"):
                    return False
                if status == "running":
                    if current == "running":
                        return True
                    record["status"] = "running"
                    record["exit_code"] = None
                    record["failure_reason"] = ""
                    changed = True
                    break
                record["status"] = status
                if status == "success":
                    record["exit_code"] = 0 if exit_code is None else exit_code
                    record["failure_reason"] = ""
                elif status == "failed":
                    record["exit_code"] = -1 if exit_code is None else exit_code
                    record["failure_reason"] = str(failure_reason or "")
                else:  # cancelled
                    record["exit_code"] = 100 if exit_code is None else exit_code
                    record["failure_reason"] = ""
                changed = True
                break
        if changed:
            self._notify_changed()
        return changed

    def cancel_unfinished_terminal_scripts(
        self, record_ids: list[str] | None = None
    ) -> int:
        """Finish staged/active terminal records when the viewer tears down."""
        wanted = set(record_ids) if record_ids is not None else None
        changed = 0
        with self._condition:
            for record in self._records:
                if record.get("action") != "terminal_script":
                    continue
                if record["status"] not in ("standby", "queued", "running"):
                    continue
                if wanted is not None and record["id"] not in wanted:
                    continue
                record["status"] = "cancelled"
                record["exit_code"] = 100
                record["failure_reason"] = ""
                changed += 1
        if changed:
            self._notify_changed()
        return changed

    def confirm_standby(self):
        with self._condition:
            if any(
                record.get("action") == "terminal_script"
                and record["status"] in ("queued", "running")
                for record in self._records
            ):
                return 0
            selected = [
                record for record in self._records
                if record["status"] == "standby"
                and record.get("action") != "terminal_script"
            ]
        if not selected:
            return 0
        self._ensure_started()
        changed = 0
        with self._condition:
            for record in selected:
                if record["status"] != "standby":
                    continue
                record["status"] = "queued"
                self._jobs.append(record)
                changed += 1
            if changed:
                self._condition.notify()
        if changed:
            self._notify_changed()
        return changed

    def enqueue_skill_install(self, script_text, label="Install LinuxToys MCP skill"):
        """Queue the agent-skill installer through the hidden PTY.

        Only the canonical reviewed skill-install operation is accepted. It
        still passes through script_environment/script_command and M1 at
        dispatch. No transmap or package-manager transaction is needed for
        user skill data.
        """
        from .mcp_skill import skill_install_script

        if script_text != skill_install_script():
            raise ValueError("Unreviewed MCP skill installation operation")
        self._ensure_started()
        record = {
            "id": uuid.uuid4().hex,
            "info": {
                "name": label,
                "icon": resolve_symbolic_icon("puzzle-piece-symbolic"),
            },
            "name": label,
            "icon": resolve_symbolic_icon("puzzle-piece-symbolic"),
            "status": "queued",
            "exit_code": None,
            "failure_reason": "",
            "action": "skill_install",
            "script": script_text,
        }
        with self._condition:
            self._records.append(record)
            self._jobs.append(record)
            self._condition.notify()
        self._notify_changed()
        return record["id"]

    def enqueue_local_package(self, package_path, metadata=None):
        """Queue a local package through the same hidden PTY used by AppStream."""
        package_path = os.path.realpath(os.fspath(package_path))
        try:
            stat = os.stat(package_path)
        except OSError:
            return None
        metadata = dict(metadata or {})
        name = str(metadata.get("name") or os.path.basename(package_path))
        payload = {
            "name": name,
            "description": str(metadata.get("description") or ""),
            "icon": str(metadata.get("icon_name") or "package-x-generic"),
            "registry_name": name,
            "is_local_package": True,
            "local_package_path": package_path,
            "local_package_kind": str(metadata.get("kind") or ""),
            "local_package_signature": (
                stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
            ),
        }
        ids = self.enqueue([payload])
        return ids[0] if ids else None

    def enqueue_extension(self, info):
        """Queue a Flatpak extension install through the persistent PTY."""
        payload = dict(info)
        payload["is_flatpak_extension"] = True
        return self.enqueue([payload])

    def enqueue_apt_refresh(self, on_complete=None):
        """Queue one `apt-get update` through the persistent PTY.

        Debian-family AppStream (DEP-11) metadata is fetched by the apt hook in
        the 'appstream' package, so fresh systems only gain a native catalog
        after an apt update ran at least once. Running it here gives the user
        the same sudo/password flow as ordinary installations, and `on_complete`
        lets the caller rebuild the catalog once the metadata exists.
        """
        label = "Refresh package metadata"
        self._ensure_started()
        record = {
            "id": uuid.uuid4().hex,
            "info": {
                "name": label,
                "icon": resolve_symbolic_icon("view-refresh-symbolic"),
                "is_apt_refresh": True,
            },
            "name": label,
            "icon": resolve_symbolic_icon("view-refresh-symbolic"),
            "status": "queued",
            "exit_code": None,
            "failure_reason": "",
            "action": "apt_refresh",
            "on_complete": on_complete,
        }
        with self._condition:
            self._records.append(record)
            self._jobs.append(record)
            self._condition.notify()
        self._notify_changed()
        return record["id"]

    def enqueue_extension_removal(self, info, record_id=None):
        """Queue removal of a Flatpak extension without Action Registry state."""
        self._ensure_started()
        ref = str(info.get("flatpak_ref") or "").strip()
        if not ref:
            return None
        with self._condition:
            record = None
            if record_id:
                record = next((item for item in self._records if item["id"] == record_id), None)
            if record is None:
                record = next((item for item in reversed(self._records)
                    if item["status"] == "success"
                    and str(item["info"].get("flatpak_ref") or "").strip() == ref), None)
            if record is None:
                record = {
                    "id": uuid.uuid4().hex, "info": dict(info),
                    "name": info.get("name", ref),
                    "icon": info.get("icon") or resolve_symbolic_icon("application-x-addon-symbolic"),
                    "status": "queued", "exit_code": None,
                    "failure_reason": "",
                }
                self._records.append(record)
            elif record["status"] in ("queued", "running"):
                return None
            else:
                record["status"] = "queued"
                record["exit_code"] = None
                record["failure_reason"] = ""
            record["action"] = "extension_remove"
            self._jobs.append(record)
            self._condition.notify()
        self._notify_changed()
        return record["id"]

    def enqueue_removal(self, app_info, remove_info, record_id=None, remove_leftover_data=False):
        """Queue an AppStream uninstall through the persistent PTY."""
        self._ensure_started()
        with self._condition:
            record = None
            if record_id:
                record = next(
                    (item for item in self._records if item["id"] == record_id),
                    None,
                )

            if record is None:
                appstream_id = str(app_info.get("appstream_id", "") or "").casefold()
                record = next(
                    (
                        item for item in reversed(self._records)
                        if item["status"] == "success"
                        and str(
                            item["info"].get("appstream_id", "") or ""
                        ).casefold() == appstream_id
                    ),
                    None,
                )

            if record is None:
                record = {
                    "id": uuid.uuid4().hex,
                    "info": dict(app_info),
                    "name": app_info.get("name", "Unknown application"),
                    "icon": app_info.get("icon", "application-x-executable"),
                    "status": "queued",
                    "exit_code": None,
                    "failure_reason": "",
                }
                self._records.append(record)
            elif record["status"] in ("queued", "running"):
                return None
            else:
                record["status"] = "queued"
                record["exit_code"] = None
                record["failure_reason"] = ""

            record["action"] = "remove"
            record["remove_info"] = dict(remove_info)
            record["remove_leftover_data"] = bool(remove_leftover_data)
            self._jobs.append(record)
            self._condition.notify()

        self._notify_changed()
        return record["id"]

    def enqueue_registry_removal(self, info, remove_info):
        """Queue an unattended removal of a feature LinuxToys no longer offers.

        Unlike enqueue_removal(), the record is always new: session history is
        never reused, and a removal already queued or running for the same
        registry name is not duplicated.
        """
        self._ensure_started()
        name = str(info.get("registry_name") or info.get("name") or "").strip()
        with self._condition:
            if any(
                item.get("action") == "remove"
                and item["status"] in ("queued", "running")
                and str(item["info"].get("registry_name") or "").strip() == name
                for item in self._records
            ):
                return None
            record = {
                "id": uuid.uuid4().hex,
                "info": dict(info),
                "name": info.get("name", name),
                "icon": info.get("icon", "application-x-executable"),
                "status": "queued",
                "exit_code": None,
                "failure_reason": "",
                "action": "remove",
                "remove_info": dict(remove_info),
                "automatic": True,
            }
            self._records.append(record)
            self._jobs.append(record)
            self._condition.notify()

        self._notify_changed()
        return record["id"]

    def enqueue_snap_revert(self, app_info):
        """Queue a Snap revision revert through the persistent PTY."""
        snap_name = str(
            app_info.get("snap_name") or app_info.get("package-name") or ""
        ).strip()
        if not snap_name:
            return None

        self._ensure_started()
        with self._condition:
            appstream_id = str(app_info.get("appstream_id", "") or "").casefold()
            if any(
                item["status"] in ("queued", "running")
                and str(item["info"].get("appstream_id", "") or "").casefold() == appstream_id
                for item in self._records
            ):
                return None

            record = {
                "id": uuid.uuid4().hex,
                "info": dict(app_info),
                "name": app_info.get("name", snap_name),
                "icon": app_info.get("icon", "application-x-executable"),
                "status": "queued",
                "exit_code": None,
                "failure_reason": "",
                "action": "snap_revert",
                "snap_name": snap_name,
            }
            self._records.append(record)
            self._jobs.append(record)
            self._condition.notify()

        self._notify_changed()
        return record["id"]

    def snapshot(self):
        """Return newest-first copies suitable for the GTK queue view."""
        with self._condition:
            return [
                {**record, "info": dict(record["info"])}
                for record in reversed(self._records)
            ]

    def cancel(self, job_id):
        """Cancel a job only while it is still waiting to start."""
        changed = False
        with self._condition:
            for record in self._records:
                if record["id"] != job_id:
                    continue
                status = record["status"]
                if status not in ("queued", "standby"):
                    continue
                if record.get("action") == "terminal_script" and status == "queued":
                    record["status"] = "cancelled"
                    record["exit_code"] = 100
                    record["failure_reason"] = ""
                    changed = True
                    break
                record["status"] = "cancelled"
                if status == "standby":
                    changed = True
                    break
                try:
                    self._jobs.remove(record)
                except ValueError:
                    # The worker may have taken it between the state check and here;
                    # in that case _run_record's transition wins.
                    if record["status"] == "cancelled":
                        record["status"] = "queued"
                    return False
                changed = True
                break
        if changed:
            self._notify_changed()
        return changed

    def has_pending_operations(self):
        """Return True while an AppStream operation is queued or running."""
        with self._condition:
            return any(
                record["status"] in ("standby", "queued", "running")
                for record in self._records
            )

    def remove_record(self, record_id):
        """Remove one completed record from this session's queue/history."""
        changed = False
        with self._condition:
            for record in list(self._records):
                if record["id"] != record_id:
                    continue
                # Never remove an operation that is still pending or executing.
                if record["status"] in ("standby", "queued", "running"):
                    return False
                self._records.remove(record)
                changed = True
                break
        if changed:
            self._notify_changed()
        return changed

    def status_for_appstream_id(self, appstream_id):
        """Return the current-session state for an AppStream component."""
        target = str(appstream_id or "").strip().casefold()
        if not target:
            return None
        with self._condition:
            matches = [
                record for record in self._records
                if record.get("action") != "terminal_script"
                and str(record["info"].get("appstream_id", "") or "").strip().casefold() == target
            ]
            if any(
                record.get("action") == "remove"
                and record["status"] in ("standby", "queued", "running")
                for record in matches
            ):
                return "removing"
            if any(
                record["status"] in ("standby", "queued", "running")
                for record in matches
            ):
                return "queued"
            if any(record["status"] == "success" for record in matches):
                return "installed"
            # A failed removal leaves the original registry transaction intact.
            if any(
                record.get("action") == "remove" and record["status"] == "failed"
                for record in matches
            ):
                return "installed"
        return None

    def _cancel_pending_change_notification(self):
        with self._change_notify_lock:
            source_id = self._change_notify_source_id
            self._change_notify_source_id = None
        if source_id is not None:
            GLib.source_remove(source_id)

    def shutdown(self):
        self._stopping.set()
        self._cancel_pending_change_notification()
        with self._condition:
            self._condition.notify_all()

        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.stdin.write(b"exit\n")
                process.stdin.flush()
            except (AttributeError, BrokenPipeError, OSError):
                pass
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                process.terminate()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._close_pty()

    def _ensure_started(self):
        with self._start_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stopping.clear()
            self._spawn_shell()
            self._thread = threading.Thread(
                target=self._worker,
                name="linuxtoys-appstream-runner",
                daemon=True,
            )
            self._thread.start()

    def _spawn_shell(self):
        env = os.environ.copy()
        env["HISTFILE"] = "/dev/null"

        shell = shlex.quote(bash_executable())
        self._process = subprocess.Popen(
            ["script", "-qefc", f"stty -echo rows 24 cols 120; exec {shell} --noprofile --norc", "/dev/null"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            bufsize=0,
        )
        self._master_fd = self._process.stdout.fileno()

        # Empty prompts keep multi-line shell commands (or a stray continuation)
        # from leaking PS2 ">" markers into the captured job transcript.
        self._process.stdin.write(b"set +o history\nPS1=; PS2=\n")
        self._process.stdin.flush()

    def _native_transaction_conflict(self, record):
        """Return a running native package-manager process name when dispatching
        this queued record would enter a native package transaction, else None.

        Every job is classified by the concrete command it will run (not by a
        coarse source label), so an AppImage or npm job that never reaches the
        native manager on this host is not gated on an unrelated manager
        process being present.
        """
        action = record.get("action")
        info = record.get("info") or {}

        if action == "apt_refresh":
            # sudo_ apt-get update serializes through the same apt locks as
            # any installation.
            return package_guard.busy_native_manager_process()
        if action == "snap_revert" or action == "extension_remove" \
                or info.get("is_flatpak_extension"):
            # Flatpak and Snap transactions queue inside their own daemons.
            return None

        source = str(info.get("appstream_source") or "")

        # Native dependencies always reach the manager, whatever the source.
        for dependency in info.get("appstream_dependencies") or []:
            if isinstance(dependency, dict) \
                    and str(dependency.get("type") or "") == "native":
                return package_guard.busy_native_manager_process()

        # Classify the concrete command this job will run. Only gate when that
        # command can actually reach a native transaction on this host.
        command = self._job_command_text(action, info, source)
        if command is not None:
            if package_guard.job_enters_native_transaction(command):
                return package_guard.busy_native_manager_process()
            return None

        # Unknown shape: inspect the actual script when it exists (flatpak/snap
        # installs and generated removals never touch native managers unless
        # their body says so — reviewed pre/post overlays included).
        script_path = None
        if action == "remove":
            script_path = (record.get("remove_info") or {}).get("path")
        if not script_path:
            script_path = info.get("path")
        if script_path and os.path.isfile(script_path):
            return package_guard.native_transaction_conflict(
                script_path, os.environ.get("SCRIPT_DIR", "")
            )
        return None

    def _job_command_text(self, action, info, source):
        """The command a queued job will run, as static-analysis input.

        Returns the single command line the dispatcher generates (mirroring
        _run_local_package_job / _run_aur_job / create_install_script), or None
        when the job has no simple command and the caller should inspect the
        script instead.
        """
        if info.get("is_local_package"):
            kind = str(info.get("local_package_kind") or "")
            function = "pkg_appimage" if kind == "appimage" else "pkg_fromfile"
            path = str(info.get("local_package_path") or info.get("path") or "")
            return f"{function} {path}"
        if source == "appimage":
            return "pkg_appimage"
        if source in ("aur", "native"):
            package = str(info.get("package-name") or "")
            return f"pkg_install {package}"
        return None

    def _worker(self):
        while not self._stopping.is_set():
            with self._condition:
                while (
                    (not self._jobs or self._exclusive_hold)
                    and not self._stopping.is_set()
                ):
                    self._condition.wait(timeout=0.5)
                if self._stopping.is_set():
                    break
                record = self._jobs.popleft()
                if record["status"] != "queued":
                    continue
                # This transition happens while holding the same lock used by
                # cancel(), so a job can never be cancelled after it has started.
                record["status"] = "running"
                self._job_active = True
                self._condition.notify_all()

            self._notify_changed()

            exit_code = None
            self._current_job_output_parts = []
            try:
                # Keep the proven installation path completely unchanged. Removal
                # is additive and has its own execution path so it cannot alter
                # installation registry/transmap behavior.
                aur_job = str(record["info"].get("appstream_source", "") or "") == "aur"
                failure_output = ""
                # Every job run keeps a transcript (like the terminal viewer's
                # scrollback) so a background failure can still be diagnosed
                # after the fact. Runners report their reason through this.
                failure_reason = ""
                # Wait (bounded) for a running native package operation to
                # finish before dispatching this record: the collision would
                # fail the job opaquely mid-run. Only report a timeout if the
                # operation is still going after the wait.
                native_conflict = self._native_transaction_conflict(record)
                if native_conflict is not None:
                    idle, _name = package_guard.wait_for_idle(
                        timeout=package_guard.BUSY_WAIT_TIMEOUT_SECONDS
                    )
                    if idle:
                        native_conflict = None
                    else:
                        exit_code = self._NATIVE_TRANSACTION_BUSY_EXIT

                if native_conflict is not None:
                    pass  # already timed out; skip to status update below
                elif record.get("action") == "remove" and aur_job:
                    exit_code, failure_output = self._run_aur_removal_job(record["remove_info"])
                elif record.get("action") == "remove":
                    exit_code = self._run_removal_job(record["remove_info"])
                elif record["info"].get("appstream_source") == "appimage":
                    exit_code, failure_reason = self._run_appimage_job(record["info"])
                elif record["info"].get("appstream_source") == "homebrew":
                    exit_code = self._run_homebrew_job(record["info"])
                elif aur_job:
                    exit_code, failure_output = self._run_aur_job(record["info"])
                elif record.get("action") == "snap_revert":
                    exit_code = self._run_snap_revert(record["info"], record["snap_name"])
                elif record.get("action") == "extension_remove":
                    exit_code = self._run_flatpak_extension(record["info"], remove=True)
                elif record["info"].get("is_flatpak_extension"):
                    exit_code = self._run_flatpak_extension(record["info"], remove=False)
                elif record["info"].get("is_local_package"):
                    exit_code, failure_reason = self._run_local_package_job(record["info"])
                elif record.get("action") == "apt_refresh":
                    exit_code = self._run_apt_refresh_job()
                elif record.get("action") == "skill_install":
                    exit_code, failure_reason = self._run_skill_install_job(record)
                else:
                    exit_code = self._run_job(record["info"])

                if exit_code == 0 and record.get("action") == "remove" \
                        and record.get("remove_leftover_data"):
                    self._remove_leftover_data(record.get("info") or {})

                job_output = "\n".join(self._current_job_output_parts)
                disk_full = (
                    disk_space.is_out_of_space_error(job_output)
                    or disk_space.is_out_of_space_error(failure_output)
                    or disk_space.is_out_of_space_error(failure_reason)
                )
                if disk_full:
                    detail = (
                        disk_space.out_of_space_detail(failure_output)
                        or disk_space.out_of_space_detail(failure_reason)
                        or disk_space.out_of_space_detail(job_output)
                    )
                    if detail:
                        failure_reason = detail

                with self._condition:
                    record["exit_code"] = exit_code
                    record["failure_reason"] = failure_reason
                    record["out_of_space"] = disk_full
                    if record.get("action") in ("remove", "extension_remove") and exit_code == 0:
                        # The generated uninstall script has already removed the
                        # reverted registry transaction. Retire its session record.
                        try:
                            self._records.remove(record)
                        except ValueError:
                            pass
                    else:
                        record["status"] = "success" if exit_code == 0 else "failed"
                if native_conflict is not None:
                    callback = getattr(self.parent, "_show_package_manager_busy", None)
                    if callback is not None:
                        GLib.idle_add(callback)
                elif aur_job and exit_code == self._AUR_SECURITY_BLOCKED:
                    callback = getattr(self.parent, "_show_aur_security_blocked", None)
                    if callback is not None:
                        GLib.idle_add(
                            callback,
                            record.get("name", "AUR package"),
                            failure_output,
                        )
                elif aur_job and exit_code == self._AUR_SECURITY_UNAVAILABLE:
                    callback = getattr(self.parent, "_show_aur_security_unavailable", None)
                    if callback is not None:
                        GLib.idle_add(
                            callback,
                            record.get("name", "AUR package"),
                            failure_output,
                        )
                elif aur_job and exit_code not in (0, 100) and failure_output:
                    callback = getattr(self.parent, "_show_aur_operation_failure", None)
                    if callback is not None:
                        GLib.idle_add(callback, record.get("name", "AUR package"), failure_output)
                elif (exit_code not in (0, 100, self._NATIVE_TRANSACTION_BUSY_EXIT)
                        and not aur_job
                        and (disk_full or not record.get("automatic"))):
                    # Background jobs have no terminal to read after the fact,
                    # so surface the recorded reason (and its transcript)
                    # instead of leaving the user with "Installation failed".
                    # Unattended cleanups stay silent: their queue row and
                    # transcript report the failure.
                    callback = getattr(self.parent, "_show_installation_failure", None)
                    if callback is not None:
                        GLib.idle_add(
                            callback,
                            record.get("name", "application"),
                            failure_reason,
                        )
            except _StallTimeout as exc:
                # The hidden PTY stopped making progress (typically a `sudo`
                # password prompt nobody can answer, or a lost completion
                # marker). Report the job as failed and recycle the shell: the
                # child is very likely blocked mid-command, so leaving it in
                # place would stall every later job behind it. Without this the
                # record stays "running" and the queue indicator spins forever.
                with self._condition:
                    record["exit_code"] = self._STALL_EXIT
                    record["status"] = "failed"
                    record["failure_reason"] = (
                        "The operation stopped producing output and was aborted "
                        "(usually a password prompt that cannot be answered in "
                        "the background)."
                    )
                print(f"AppStream background runner stalled: {exc}", file=os.sys.stderr)
                try:
                    self._close_pty()
                    self._spawn_shell()
                except Exception as recycle_exc:
                    print(
                        f"AppStream PTY recycle failed: {recycle_exc}",
                        file=os.sys.stderr,
                    )
            except Exception as exc:
                with self._condition:
                    record["exit_code"] = -1
                    record["status"] = "failed"
                    record["failure_reason"] = f"Unexpected error: {exc}"
                print(f"AppStream background runner failed: {exc}", file=os.sys.stderr)
                # An unexpected failure can also leave the child in an unknown
                # state; give the next job a clean shell rather than risk it
                # inheriting a wedged one.
                try:
                    if self._process is not None and self._process.poll() is not None:
                        self._close_pty()
                        self._spawn_shell()
                except Exception:
                    pass
            with self._condition:
                self._job_active = False
                self._condition.notify_all()
            self._notify_changed()
            if exit_code == 0:
                refresh = getattr(self.parent, "_refresh_installed_packages_async", None)
                if refresh is not None:
                    GLib.idle_add(refresh, True)
                on_complete = record.get("on_complete")
                if callable(on_complete):
                    GLib.idle_add(on_complete)

    def _run_aur_job(self, script_info):
        """Run an AUR install through normal pkg_install/registry machinery and capture PTY output."""
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()
        registry_name = script_info.get("registry_name", script_info.get("name", "AUR package"))
        package = str(script_info.get("package-name") or "").strip()
        if not package:
            return 2, "Missing AUR package name"

        security_status, security_details = self._verify_aur_package_sources(package)
        if security_status != 0:
            return security_status, security_details

        # Only record/execute the transaction after the AUR repository has passed
        # the pre-install source inspection.
        antenna.add_script_to_history(script_info.get("name", "AUR package"))
        directory = "/tmp/linuxtoys/appstream-overrides"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="aur-install-", suffix=".sh", dir=directory, text=True)
        transmap_path = self._new_transmap()
        self._mark_no_manifest_export(transmap_path)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write(f"pkg_install {shlex.quote(package)}\n")
            os.chmod(path, 0o700)
            env = script_environment(script_info, os.environ.copy())
            env["TRANSMAP_PATH"] = transmap_path
            env.pop("LINUXTOYS_RUNNER_STATE", None)
            exit_code, output = self._dispatch_path(path, env, capture_output=True)
            self._finish_job(registry_name, transmap_path, exit_code)
            return exit_code, output
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    @classmethod
    def _verify_aur_package_sources(cls, package):
        """Fetch and statically inspect AUR-controlled install sources.

        Nothing from the repository is sourced or executed. We inspect PKGBUILD
        plus every regular *.install file shipped in the AUR Git repository.
        Delegates to the shared scanner; the GUI adds the GitHub provenance
        cross-check on top of the local inspection.
        """
        return aur_security.check_aur_package_security(
            package, check_provenance=True
        )

    def _run_aur_removal_job(self, script_info):
        """Run an AUR registry revert and retain terminal output when it fails."""
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()
        transmap_path = self._new_transmap()
        env = script_environment(script_info, os.environ.copy())
        env["TRANSMAP_PATH"] = transmap_path
        env.pop("LINUXTOYS_RUNNER_STATE", None)
        try:
            exit_code, output = self._dispatch_path(script_info.get("path", "true"), env, capture_output=True)
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)
            self._remove_transmap(transmap_path)
            return exit_code, output
        finally:
            cleanup_path = script_info.get("cleanup_path")
            if cleanup_path:
                try:
                    os.remove(cleanup_path)
                except OSError:
                    pass

    def _run_snap_revert(self, app_info, snap_name):
        """Execute pkg_snap_revert through the normal LinuxToys script wrapper."""
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()

        directory = "/tmp/linuxtoys/appstream-overrides"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix="snap-revert-", suffix=".sh", dir=directory, text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write(f"pkg_snap_revert {shlex.quote(snap_name)}\n")
            os.chmod(path, 0o700)

            env = script_environment(app_info, os.environ.copy())
            env.pop("LINUXTOYS_RUNNER_STATE", None)
            return self._dispatch_path(path, env)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _flatpak_scope_args(self, info):
        scope = str(info.get("flatpak_scope") or "").strip()
        installation = str(info.get("flatpak_installation") or "").strip()
        if scope == "user":
            return ["--user"]
        if installation and installation != "default":
            return [f"--installation={installation}"]
        return ["--system"]

    def _run_flatpak_extension(self, info, remove=False):
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()
        ref = str(info.get("flatpak_ref") or "").strip()
        if not ref:
            return 2
        argv = ["flatpak", *self._flatpak_scope_args(info)]
        if remove:
            argv += ["uninstall", "-y", ref]
        else:
            remote = str(info.get("flatpak_remote") or "flathub").strip() or "flathub"
            argv += ["install", "-y", remote, ref]
        return self._dispatch_argv(argv)

    def _run_apt_refresh_job(self):
        """Refresh APT metadata using the standard LinuxToys sudo_ helper."""
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()
        if shutil.which("apt-get") is None:
            return 127

        # Run through library_loader so the LinuxToys shell library is sourced.
        # Direct sudo in the hidden PTY can wait forever for a password.
        directory = "/tmp/linuxtoys/appstream-overrides"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix="apt-refresh-", suffix=".sh", dir=directory, text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write("sudo_ apt-get update\n")
            os.chmod(path, 0o700)
            env = script_environment({"name": "Refresh package metadata"}, os.environ.copy())
            env.pop("LINUXTOYS_RUNNER_STATE", None)
            return self._dispatch_path(path, env)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _run_skill_install_job(self, record):
        """Run the reviewed skill-install operation through the guarded hidden PTY.

        Required architecture/import failures stay closed; never retry a refused
        operation through an unguarded execution path.
        """
        from .mcp_skill import skill_install_script

        if record.get("script") != skill_install_script():
            return 1, "Unreviewed MCP skill installation operation"
        try:
            with tempfile.TemporaryDirectory(prefix="linuxtoys-skill-") as directory:
                path = os.path.join(directory, "install.sh")
                with open(path, "x", encoding="utf-8") as handle:
                    handle.write(record["script"])
                os.chmod(path, 0o700)
                env = script_environment(
                    {"name": record.get("name", "skill install")}, os.environ.copy()
                )
                env.pop("LINUXTOYS_RUNNER_STATE", None)
                exit_code, output = self._dispatch_path(path, env, capture_output=True)
                self._append_transcript(record.get("name", "skill install"), output or "")
                if exit_code != 0:
                    reason = self._failure_reason_from_output(
                        "The LinuxToys MCP skill could not be installed. "
                        "Existing skill contents were preserved; inspect the job log.",
                        output,
                    )
                    return exit_code, reason
                return exit_code, output
        except (OSError, ValueError, RuntimeError, ImportError) as error:
            reason = f"MCP skill operation refused: {error}"
            self._append_transcript(record.get("name", "skill install"), reason)
            return 1, reason

    @staticmethod
    def _quote_shell_arg(value):
        """Quote one argument without introducing literal newlines.

        ``shlex.quote`` preserves newlines inside its single-quoted result,
        which makes the interactive PTY shell treat one dispatch as several
        continuation lines and print PS2 ``>`` prompts into the job log.
        ANSI-C quoting keeps the command on one line.
        """
        text = str(value)
        if not any(char in text for char in "\n\r\t") and not any(
            ord(char) < 32 or ord(char) == 127 for char in text
        ):
            return shlex.quote(text)
        escaped = []
        for char in text:
            if char == "\\":
                escaped.append("\\\\")
            elif char == "'":
                escaped.append("\\'")
            elif char == "\n":
                escaped.append("\\n")
            elif char == "\r":
                escaped.append("\\r")
            elif char == "\t":
                escaped.append("\\t")
            elif ord(char) < 32 or ord(char) == 127:
                escaped.append(f"\\x{ord(char):02x}")
            else:
                escaped.append(char)
        return "$'" + "".join(escaped) + "'"

    def _dispatch_argv(self, argv):
        token = uuid.uuid4().hex
        marker = f"__LINUXTOYS_APPSTREAM_DONE_{token}__"
        start_marker = f"__LINUXTOYS_APPSTREAM_START_{token}__"
        command = " ".join(self._quote_shell_arg(part) for part in argv)
        mid = len(marker) // 2
        dispatch = (
            f"_lt_marker={shlex.quote(marker[:mid])};"
            f"_lt_marker=\"$_lt_marker\"{shlex.quote(marker[mid:])}; "
            f"printf '%s\\n' {shlex.quote(start_marker)}; "
            f"{command}; _lt_status=$?; "
            f"printf '\\n%s:%s\\n' \"$_lt_marker\" \"$_lt_status\"\n"
        )
        self._process.stdin.write(dispatch.encode("utf-8"))
        self._process.stdin.flush()
        exit_code, output = self._read_until_marker(
            marker, capture_output=True, start_marker=start_marker
        )
        self._record_job_output(output)
        return exit_code

    def _run_local_package_job(self, script_info):
        package_path = os.path.realpath(str(script_info.get("local_package_path") or ""))
        expected = tuple(script_info.get("local_package_signature") or ())
        name = str(script_info.get("name") or "Local package")
        try:
            stat = os.stat(package_path)
            current = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError as exc:
            reason = f"The downloaded file disappeared before installation: {exc}"
            self._append_transcript(name, f"Local package installation failed: {reason}\n")
            return 1, reason
        if expected and current != expected:
            reason = f"The downloaded file changed before installation: {package_path}"
            self._append_transcript(name, f"Local package installation failed: {reason}\n")
            print(f"Local package changed before installation: {package_path}", file=os.sys.stderr)
            return 1, reason

        kind = str(script_info.get("local_package_kind") or "")
        function = "pkg_appimage" if kind == "appimage" else "pkg_fromfile"
        directory = "/tmp/linuxtoys"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, script_path = tempfile.mkstemp(prefix="local-package-", suffix=".sh", dir=directory, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write(f"{function} {shlex.quote(package_path)}\n")
            os.chmod(script_path, 0o700)
            payload = dict(script_info)
            payload["path"] = script_path
            exit_code, output = self._run_job(payload, capture_output=True)
            if output:
                self._append_transcript(name, output + "\n")
            if exit_code != 0:
                return exit_code, self._failure_reason_from_output(
                    f"{function} exited with status {exit_code}", output
                )
            return 0, ""
        finally:
            try:
                os.remove(script_path)
            except OSError:
                pass

    def _run_appimage_job(self, script_info):
        """Resolve, download and install an AppImage when its queue job starts.

        Returns ``(exit_code, failure_reason)``. The AppImage pipeline runs
        Python-side first (forge resolution, release download, validation) and
        only then a generated ``pkg_appimage`` script in the hidden PTY, so a
        failure can happen on either half — and the hidden PTY has no terminal
        to read. Every failure is therefore turned into an explicit reason that
        the queue row and the failure dialog can show, and appended to the
        job's transcript like the terminal viewer keeps its scrollback.
        """
        name = str(script_info.get("name") or "AppImage")
        transcript = self._transcript_header(script_info)
        # The download runs Python-side before the hidden PTY script, so
        # without this the job's log (and the terminal viewer that reads it)
        # stays completely silent for the whole download: it looks like the
        # AppImage was never fetched at all. Stream progress into the
        # transcript as it happens, throttled to one line every few seconds.
        download_state = {"last_time": 0.0, "announced": False}

        def _report_download(done, total):
            now = time.monotonic()
            if not download_state["announced"]:
                download_state["announced"] = True
                download_state["last_time"] = now
                self._append_transcript(
                    name, transcript + "Downloading the AppImage release…\n"
                )
                return
            if now - download_state["last_time"] < 3.0 and total and done < total:
                return
            download_state["last_time"] = now
            if total:
                self._append_transcript(
                    name,
                    f"Downloaded {done / 1048576:.1f} of {total / 1048576:.1f} MiB\n",
                )
            else:
                self._append_transcript(name, f"Downloaded {done / 1048576:.1f} MiB\n")

        try:
            with appimage_catalog.download_for_install(
                script_info, progress=_report_download
            ) as (path, release):
                try:
                    size_label = f" ({os.path.getsize(path) / 1048576:.1f} MiB)"
                except OSError:
                    size_label = ""
                transcript += (
                    f"Resolved AppImage release {release.get('version') or '(untagged)'}\n"
                    f"Downloaded {release.get('download_url') or path}{size_label}\n"
                )
                exit_code = self._run_local_package_job({
                    **dict(script_info),
                    "is_local_package": True,
                    "path": path,
                    "appimage_release": release,
                    "local_package_path": path,
                    "local_package_kind": "appimage",
                    "local_package_signature": appimage_catalog.file_signature(path),
                })[0]
                if exit_code != 0:
                    reason = (
                        f"pkg_appimage exited with status {exit_code}. "
                        "The full installer output is in this job's log."
                    )
                    transcript += f"{reason}\n"
                    self._append_transcript(name, transcript)
                    return exit_code, reason
                self._append_transcript(name, transcript + "AppImage installed.\n")
                return 0, ""
        except (OSError, ValueError, RuntimeError) as exc:
            # The concrete reason (gone upstream repository, ambiguous release
            # asset, non-ELF download, ...) must reach the user: this is the
            # only place that knows it.
            reason = f"{exc}"
            transcript += f"AppImage installation failed: {reason}\n"
            self._append_transcript(name, transcript)
            print(f"AppImage installation failed: {reason}", file=os.sys.stderr)
            return 1, reason

    def _run_homebrew_job(self, script_info):
        payload = homebrew_catalog.materialize_install(script_info)
        try:
            return self._run_job(payload)
        finally:
            try:
                os.unlink(payload["path"])
            except OSError:
                pass

    def _run_job(self, script_info, capture_output=False):
        """Run one generated AppStream script through the hidden PTY.

        With ``capture_output`` the script's PTY transcript is returned as a
        second value and kept in the job log; otherwise only the exit status
        comes back, as before.
        """
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()

        script_name = script_info.get("name", "unknown")
        registry_name = script_info.get("registry_name", script_name)
        antenna.add_script_to_history(script_name)

        if script_info.get("reboot") == "yes":
            self.parent.reboot_required = True

        transmap_path = self._new_transmap()
        if script_info.get("is_local_package"):
            self._mark_no_manifest_export(transmap_path)
        env = script_environment(script_info, os.environ.copy())
        env["TRANSMAP_PATH"] = transmap_path
        env.pop("LINUXTOYS_RUNNER_STATE", None)

        # Resolve misleading AppStream native package ownership before any
        # background script starts.  The generated AppStream script consumes
        # this value instead of asking pkg_install to reinterpret its argument.
        env.pop("LINUXTOYS_APPSTREAM_PACKAGE", None)
        if script_info.get("appstream_source") == "native" and not script_info.get(
            "native_package_only"
        ):
            package_value = script_info.get("package-name")
            if isinstance(package_value, str):
                packages = [package_value.strip()] if package_value.strip() else []
            elif isinstance(package_value, (list, tuple)):
                packages = [str(value).strip() for value in package_value if str(value).strip()]
            else:
                packages = []

            # A single AppStream package is the only case where semantic
            # promotion is unambiguous. Multi-package entries keep their
            # materialized pkg_install commands unchanged.
            if len(packages) == 1:
                original_package = packages[0]
                resolved_package = resolve_native_appstream_package(
                    original_package,
                    component_id=script_info.get("appstream_id"),
                    desktop_id=script_info.get("appstream_launchable"),
                    name=script_info.get("name"),
                )
                env["LINUXTOYS_APPSTREAM_PACKAGE"] = resolved_package
                if resolved_package != original_package:
                    print(
                        f"Resolved AppStream package '{original_package}' to "
                        f"'{resolved_package}'.",
                        file=os.sys.stderr,
                    )

        override_paths = []
        transcript = ""
        try:
            overrides = script_info.get("appstream_overrides")
            if not isinstance(overrides, dict):
                overrides = {}

            def dispatch(script_path, phase):
                """Run one phase; remember its transcript when output is kept."""
                nonlocal transcript
                if not capture_output:
                    return self._dispatch_path(script_path, env)
                exit_code, output = self._dispatch_path(
                    script_path, env, capture_output=True
                )
                if output:
                    transcript += f"$ {phase}\n{output}\n"
                return exit_code

            pre_path = self._new_override_script(overrides, "pre")
            if pre_path:
                override_paths.append(pre_path)
                exit_code = dispatch(pre_path, "pre-install hook")
                if exit_code != 0:
                    self._finish_job(registry_name, transmap_path, exit_code)
                    return (exit_code, transcript) if capture_output else exit_code

            dependency_path = self._new_dependency_script(
                script_info.get("appstream_dependencies")
            )
            if dependency_path:
                override_paths.append(dependency_path)
                exit_code = dispatch(dependency_path, "dependencies")
                if exit_code != 0:
                    self._finish_job(registry_name, transmap_path, exit_code)
                    return (exit_code, transcript) if capture_output else exit_code

            # Keep the ordinary AppStream installation completely unchanged.
            # Overlay hooks/dependencies are separate runner phases around it rather
            # than being folded into the generated AppStream installation script.
            exit_code = dispatch(script_info.get("path", "true"), "install")
            if exit_code != 0:
                self._finish_job(registry_name, transmap_path, exit_code)
                return (exit_code, transcript) if capture_output else exit_code

            # Permission overrides only make sense for the Flatpak source. Native
            # alternatives still receive pre/post hooks but skip this phase.
            if script_info.get("appstream_source") == "flatpak":
                flatpak_path = self._new_override_script(overrides, "flatpak")
                if flatpak_path:
                    override_paths.append(flatpak_path)
                    exit_code = dispatch(flatpak_path, "flatpak permissions")
                    if exit_code != 0:
                        self._finish_job(registry_name, transmap_path, exit_code)
                        return (exit_code, transcript) if capture_output else exit_code

            post_path = self._new_override_script(overrides, "post")
            if post_path:
                override_paths.append(post_path)
                exit_code = dispatch(post_path, "post-install hook")
                if exit_code != 0:
                    self._finish_job(registry_name, transmap_path, exit_code)
                    return (exit_code, transcript) if capture_output else exit_code

            self._finish_job(registry_name, transmap_path, 0)
            return (0, transcript) if capture_output else 0
        finally:
            for path in override_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _dispatch_path(self, path, env, capture_output=False):
        """Execute one LinuxToys script phase through the persistent AppStream PTY."""
        argv = script_command(path, env["SCRIPT_DIR"])
        token = uuid.uuid4().hex
        marker = f"__LINUXTOYS_APPSTREAM_DONE_{token}__"
        assignments = " ".join(
            f"{key}={self._quote_shell_arg(value)}" for key, value in env.items()
        )
        command = " ".join(self._quote_shell_arg(part) for part in argv)
        marker_mid = len(marker) // 2
        marker_left = marker[:marker_mid]
        marker_right = marker[marker_mid:]

        start_marker = f"__LINUXTOYS_APPSTREAM_START_{token}__"
        dispatch = (
            f"_lt_marker={shlex.quote(marker_left)};"
            f"_lt_marker=\"$_lt_marker\"{shlex.quote(marker_right)}; "
            f"printf '%s\\n' {shlex.quote(start_marker)}; "
            f"env {assignments} {command}; "
            f"_lt_status=$?; "
            f"printf '\\n%s:%s\\n' \"$_lt_marker\" \"$_lt_status\"\n"
        )
        self._process.stdin.write(dispatch.encode("utf-8"))
        self._process.stdin.flush()
        exit_code, output = self._read_until_marker(
            marker,
            capture_output=True,
            start_marker=start_marker,
        )
        self._record_job_output(output)
        return (exit_code, output) if capture_output else exit_code

    @staticmethod
    def _new_dependency_script(dependencies):
        """Materialize reviewed AppStream dependencies for LinuxToys helpers."""
        if not isinstance(dependencies, list):
            return None

        lines = []
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                continue
            dependency_type = dependency.get("type")
            packages = dependency.get("packages")
            if not isinstance(packages, list):
                continue
            for package in packages:
                package = str(package or "").strip()
                if not package:
                    continue
                if dependency_type == "native":
                    lines.append(f"pkg_install {shlex.quote(package)}")
                elif dependency_type == "flathub":
                    lines.append(f"pkg_flat {shlex.quote(package)}")
                elif dependency_type == "homebrew":
                    lines.append(f"pkg_brew {shlex.quote(package)}")
                elif dependency_type == "snap":
                    lines.append(f"pkg_snap {shlex.quote(package)}")

        if not lines:
            return None

        directory = "/tmp/linuxtoys/appstream-overrides"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix="dependencies-", suffix=".sh", dir=directory, text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write("\n".join(lines))
                handle.write("\n")
            os.chmod(path, 0o700)
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        return path

    @staticmethod
    def _new_override_script(overrides, phase):
        """Materialize one reviewed AppStream overlay phase for LinuxToys helpers."""
        if not isinstance(overrides, dict):
            return None

        lines = []
        if phase in ("pre", "post"):
            value = overrides.get(phase)
            if isinstance(value, str) and value.strip():
                lines.append(value.strip())
            elif isinstance(value, dict):
                script = str(value.get("script", "") or "").strip()
                if script:
                    lines.append(f"run_list_hook {shlex.quote(script)}")
        elif phase == "flatpak":
            values = overrides.get("flatpak")
            if isinstance(values, list):
                for override in values:
                    if not isinstance(override, dict):
                        continue
                    lines.append(
                        "flatpak_override "
                        f"{shlex.quote(str(override.get('scope', '')).strip())} "
                        f"{shlex.quote(str(override.get('type', '')).strip())} "
                        f"{shlex.quote(str(override.get('setting', '')).strip())} "
                        f"{shlex.quote(str(override.get('target', '')).strip())}"
                    )

        if not lines:
            return None

        directory = "/tmp/linuxtoys/appstream-overrides"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(
            prefix=f"{phase}-", suffix=".sh", dir=directory, text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("#!/usr/bin/env bash\n# architectures: x86_64, aarch64\n")
                handle.write("\n".join(lines))
                handle.write("\n")
            os.chmod(path, 0o700)
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        return path

    def _remove_leftover_data(self, info):
        """Remove residual user data after a successful uninstall."""
        try:
            targets = flatpak_residue.residual_data_paths(info)
        except Exception:
            return
        for target in targets:
            error = flatpak_residue.remove_residual_data(target)
            if error:
                print(
                    f"Could not remove leftover data {target}: {error}",
                    file=os.sys.stderr,
                )

    def _run_removal_job(self, script_info):
        """Execute a generated registry-revert script without recording a new transaction."""
        if self._process is None or self._process.poll() is not None:
            self._close_pty()
            self._spawn_shell()

        transmap_path = self._new_transmap()
        env = script_environment(script_info, os.environ.copy())
        env["TRANSMAP_PATH"] = transmap_path
        env.pop("LINUXTOYS_RUNNER_STATE", None)

        argv = script_command(script_info.get("path", "true"), env["SCRIPT_DIR"])
        token = uuid.uuid4().hex
        marker = f"__LINUXTOYS_APPSTREAM_DONE_{token}__"
        assignments = " ".join(
            f"{key}={self._quote_shell_arg(value)}" for key, value in env.items()
        )
        command = " ".join(self._quote_shell_arg(part) for part in argv)
        marker_mid = len(marker) // 2
        marker_left = marker[:marker_mid]
        marker_right = marker[marker_mid:]

        # Drop stale prompt/control traffic from the persistent shell before
        # the removal transcript starts, exactly as _dispatch_path does.
        start_marker = f"__LINUXTOYS_APPSTREAM_START_{token}__"
        dispatch = (
            f"_lt_marker={shlex.quote(marker_left)};"
            f"_lt_marker=\"$_lt_marker\"{shlex.quote(marker_right)}; "
            f"printf '%s\\n' {shlex.quote(start_marker)}; "
            f"env {assignments} {command}; "
            f"_lt_status=$?; "
            f"printf '\\n%s:%s\\n' \"$_lt_marker\" \"$_lt_status\"\n"
        )

        try:
            self._process.stdin.write(dispatch.encode("utf-8"))
            self._process.stdin.flush()
            exit_code, output = self._read_until_marker(
                marker, capture_output=True, start_marker=start_marker
            )
            self._record_job_output(output)
            if output:
                self._append_transcript(script_info.get("name") or "Removal", output + "\n")

            # The generated uninstall script owns the registry mutation. Its
            # transmap is only execution scratch and must never become a new
            # Action Registry transaction.
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)
            self._remove_transmap(transmap_path)
            return exit_code
        finally:
            cleanup_path = script_info.get("cleanup_path")
            if cleanup_path:
                try:
                    os.remove(cleanup_path)
                except OSError:
                    pass

    @classmethod
    def _clean_captured_pty_output(cls, raw):
        """Convert a bounded PTY transcript into plain text for error dialogs."""
        # OSC must be removed before CSI/single-character escapes because OSC
        # payloads can themselves contain bytes that resemble other sequences.
        raw = cls._ANSI_OSC_RE.sub(b"", raw)
        raw = cls._ANSI_CSI_RE.sub(b"", raw)
        raw = cls._ANSI_SINGLE_RE.sub(b"", raw)
        raw = cls._ANSI_ESC_INTERMEDIATE_RE.sub(b"", raw)

        # Model the two terminal editing controls that commonly leak into command
        # output. CR returns to column zero; for a textual log, normalizing it to
        # LF is more useful than preserving an overwrite operation.
        raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        while b"\x08" in raw:
            raw = re.sub(rb"[^\n]\x08", b"", raw)
            raw = raw.replace(b"\x08", b"")

        text = raw.decode("utf-8", errors="replace")
        lines = [line.rstrip() for line in text.splitlines()]

        # Collapse PTY-induced vertical whitespace without disturbing normal
        # multiline diagnostics.
        cleaned = []
        blank = False
        for line in lines:
            if not line.strip():
                if cleaned and not blank:
                    cleaned.append("")
                blank = True
                continue
            cleaned.append(line)
            blank = False
        return "\n".join(cleaned).strip()

    def _read_until_marker(self, marker, capture_output=False, start_marker=None):
        marker_bytes = (marker + ":").encode("utf-8")
        start_bytes = start_marker.encode("utf-8") if start_marker else None
        pending = b""
        captured = bytearray()
        capture_started = not bool(start_bytes)
        capture_limit = 512 * 1024
        # Stall watchdog: the hidden PTY can block forever on a `sudo` password
        # prompt (there is no terminal to answer it) or lose the completion
        # marker. Either way the job would sit in "running" forever and keep the
        # queue indicator spinning. Track the last time any byte arrived and
        # give up once output has gone quiet for _STALL_IDLE_TIMEOUT, so the
        # worker can mark the record failed and move on instead of hanging.
        last_activity = time.monotonic()
        while not self._stopping.is_set():
            if self._process is None or self._process.poll() is not None:
                raise RuntimeError("persistent AppStream PTY shell exited unexpectedly")
            readable, _, _ = select.select([self._master_fd], [], [], 0.5)
            if not readable:
                # No new output. If the child has been silent past the idle
                # budget, treat the job as stalled rather than waiting forever.
                if time.monotonic() - last_activity > self._STALL_IDLE_TIMEOUT:
                    raise _StallTimeout(
                        f"AppStream job stalled: no PTY output for "
                        f"{int(self._STALL_IDLE_TIMEOUT)}s while waiting for {marker}"
                    )
                continue
            chunk = os.read(self._master_fd, 4096)
            if not chunk:
                raise RuntimeError("persistent AppStream PTY closed unexpectedly")

            # Any bytes at all reset the stall clock, even if they are not the
            # marker: a download that keeps printing progress is alive.
            last_activity = time.monotonic()
            pending += chunk

            if capture_output:
                if capture_started:
                    captured.extend(chunk)
                elif start_bytes in pending:
                    _before_start, after_start = pending.split(start_bytes, 1)
                    # Drop the marker's own line ending. Everything before it is
                    # stale shell/prompt/control traffic from the persistent PTY.
                    after_start = after_start.lstrip(b"\r\n")
                    captured.extend(after_start)
                    capture_started = True

                if len(captured) > capture_limit:
                    del captured[:len(captured) - capture_limit]

            if marker_bytes not in pending:
                pending = pending[-max(4096, len(marker_bytes) * 2, len(start_bytes or b"") * 2):]
                continue

            _before, after = pending.split(marker_bytes, 1)
            line = after.splitlines()[0].strip()
            try:
                status = int(line)
            except ValueError as exc:
                raise RuntimeError("invalid AppStream runner completion status") from exc
            if not capture_output:
                return status

            raw = bytes(captured)
            marker_at = raw.rfind(marker_bytes)
            if marker_at >= 0:
                raw = raw[:marker_at]
            return status, self._clean_captured_pty_output(raw)
        return (100, "") if capture_output else 100

    def _notify_changed(self):
        callback = getattr(self.parent, "_on_appstream_queue_changed", None)
        if callback is None:
            return
        with self._change_notify_lock:
            if self._change_notify_source_id is not None:
                return

            def dispatch_change_notification():
                with self._change_notify_lock:
                    self._change_notify_source_id = None
                callback()
                return False

            self._change_notify_source_id = GLib.idle_add(
                dispatch_change_notification
            )

    # Background jobs have no terminal to read after the fact (the AppStream
    # runner drives a hidden PTY), so every job keeps its own transcript on
    # disk, the way the terminal viewer keeps a scrollback buffer. The log is
    # what bug reports and the failure dialog read (see appstream_logs).

    def _append_transcript(self, name, text):
        """Append one job transcript and prune old ones. Never raises."""
        append_appstream_log(name, text)

    def _transcript_header(self, script_info):
        """Lead every transcript with the identity of the app it belongs to."""
        return (
            f"App: {script_info.get('name') or 'unknown'}\n"
            f"Source: {script_info.get('appstream_source') or 'local package'}\n"
            f"Entry: {script_info.get('path') or ''}\n\n"
        )

    @staticmethod
    def _failure_reason_from_output(fallback, output):
        """Best short explanation from a captured script transcript.

        The library's die/fatal helpers write their message as the last
        non-empty line before the script exits, so prefer that over the bare
        exit status the queue would otherwise show.
        """
        lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
        tail = lines[-1] if lines else ""
        if not tail or len(tail) > 300 or re.fullmatch(r"[\W_]+", tail):
            return fallback
        return tail

    @staticmethod
    def _new_transmap():
        directory = "/tmp/linuxtoys"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="appstream-transmap-", dir=directory, text=True)
        os.close(fd)
        os.chmod(path, 0o600)
        return path

    @staticmethod
    def _mark_no_manifest_export(path):
        """Mark a registry transaction as intentionally non-portable."""
        try:
            with open(path, "a", encoding="utf-8") as transmap:
                transmap.write("manifest-export skip\n")
        except OSError:
            pass

    @staticmethod
    def _remove_transmap(path):
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _finish_job(registry_name, transmap_path, exit_code):
        if exit_code == 0:
            ExecutionRegistry._save_to_registry(registry_name, transmap_path)
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)
            AppStreamRunner._remove_transmap(transmap_path)
            return
        if exit_code == 100:
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)
            AppStreamRunner._remove_transmap(transmap_path)
            return
        ExecutionRegistry._save_to_registry(registry_name, transmap_path)
        print(f"AppStream installation '{registry_name}' exited with status {exit_code}", file=os.sys.stderr)

    def _close_pty(self):
        process = self._process
        if process is not None:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        self._process = None
        self._master_fd = None
