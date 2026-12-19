import sys
import os
import shlex
import subprocess
import threading
import traceback

from . import dev_mode, disk_space, package_guard, reboot_helper, repo_parser
from .gtk_common import GLib, Gtk, Vte, resolve_symbolic_icon
from .gtk_dialogs import run_message_dialog
from .term_registry import ExecutionRegistry
from .antenna import antenna
from .library_loader import bash_executable, script_command, script_environment

class TerminalRunner:
    def _update_terminal_queue_status(
        self, script_info, status, exit_code=None, failure_reason=""
    ):
        """Report an AppStream terminal-stage record transition, if any."""
        if not isinstance(script_info, dict):
            return True
        record_id = script_info.get("_terminal_queue_record_id")
        if not record_id:
            return True
        runner = getattr(self.parent, "_appstream_runner", None)
        updater = getattr(runner, "set_terminal_script_status", None)
        if not callable(updater):
            return True
        try:
            return bool(
                updater(
                    record_id,
                    status,
                    exit_code=exit_code,
                    failure_reason=failure_reason,
                )
            )
        except Exception as exc:
            print(f"Warning: could not update queued script status: {exc}")
            return True

    @staticmethod
    def _has_flatpak_apps():
        """Return whether at least one Flatpak application is currently installed."""
        try:
            result = subprocess.run(
                ["flatpak", "list", "--app"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False

        return result.returncode == 0 and bool(result.stdout.strip())

    def _run_next_script(self):
        # Serialize against the AppStream runner queue: queued package
        # transactions share the package managers with this terminal session,
        # so a script must never start while a runner job runs or is pending.
        if not getattr(self, "_exclusive_hold", False):
            runner = getattr(self.parent, "_appstream_runner", None)
            if (
                runner is not None
                and not getattr(self, "_exclusive_wait_started", False)
                and not getattr(self, "_exclusive_serialization_disabled", False)
                and runner.has_active_or_queued_jobs()
            ):
                self._exclusive_wait_started = True
                self.parent._script_running = True
                self._set_runner_locked(True)
                if self.terminal is not None:
                    waiting = self.translations.get(
                        "term_view_queue_wait",
                        "Waiting for background operations to finish…",
                    )
                    self.terminal.feed(f"\r\n{waiting}\r\n".encode())
                threading.Thread(
                    target=self._wait_for_exclusive_window,
                    daemon=True,
                    name="linuxtoys-term-exclusive",
                ).start()
                return
        self._release_exclusive_hold_if_done()

        if self.script_queue and not hasattr(self, "_flatpak_apps_present_before_run"):
            self._flatpak_apps_present_before_run = self._has_flatpak_apps()

        if not self.script_queue:
            # Use translatable done text
            done_label = self.translations.get("term_view_done", " Done ")
            done_text = self.translations.get("term_view_done_text", "Done")
            try:
                self.vbox_main.button_run.set_label(done_label)
                self.vbox_main.button_run.set_image(
                    Gtk.Image.new_from_icon_name(resolve_symbolic_icon("emblem-ok-symbolic"), Gtk.IconSize.BUTTON)
                )
                self.vbox_main.progress_bar.set_text(done_text)
                handler_id = getattr(self, "_run_button_handler_id", None)
                if handler_id is not None:
                    try:
                        self.vbox_main.button_run.disconnect(handler_id)
                    except (TypeError, ValueError):
                        pass
                self._run_button_handler_id = self.vbox_main.button_run.connect(
                    "clicked", self.on_done_clicked
                )
            except Exception:
                # A crash while refreshing the completion widgets must never
                # leave the session marked as running: the Run button would
                # stay disabled forever, later runs would be refused, and Back
                # would keep warning about a running script. GTK swallows
                # signal-handler exceptions silently, so surface the traceback
                # in the terminal (the reportable surface) and reset the run
                # state below regardless.
                self._report_completion_crash()
            self.parent._script_running = False
            self._clear_runner_lock()
            self.vbox_main.button_run.set_sensitive(True)
            self.terminal.set_can_focus(True)
            self.vbox_main.button_run.grab_focus()

            # Show the Flatpak session-path notice when Flatpak itself was installed
            # during this run, or when this run installed the system's first Flatpak app.
            flatpak_was_installed = getattr(self, "_flatpak_installed_detected", False)
            had_flatpak_apps = getattr(self, "_flatpak_apps_present_before_run", True)
            first_flatpak_app_installed = (
                not had_flatpak_apps and self._has_flatpak_apps()
            )

            if flatpak_was_installed or first_flatpak_app_installed:
                reboot_helper.show_flatpak_installed_info_dialog(
                    self.parent, self.translations
                )

            self._flatpak_installed_detected = False
            if hasattr(self, "_flatpak_apps_present_before_run"):
                del self._flatpak_apps_present_before_run

            auto_reports_enabled = getattr(
                self.parent, "auto_error_reports_enabled", False
            )
            self.vbox_main.button_copy.set_sensitive(not auto_reports_enabled)
            self._notify_finished()

            return

        self.parent._script_running = True
        current_script = self.script_queue.pop(0)
        self._current_terminal_queue_info = current_script
        if not self._update_terminal_queue_status(current_script, "running"):
            # The queue view cancelled this record before it could be launched.
            self._current_terminal_queue_info = None
            self.scripts_executed += 1
            self._run_next_script()
            return
        self.vbox_main._update_header_labels(current_script)

        # A run that can reach a native package transaction must not start
        # while another package-manager process is already running: the helpers
        # share filesystem locks with it and would fail opaquely mid-run (see
        # package_guard). Only wait when a manager is actually present — a
        # script that is merely *capable* of a transaction on an idle system
        # runs immediately, with no "waiting" flash or terminal lock. Self-update
        # entries count as native transactions outright: their package
        # operations live in the remotely-fetched install.sh, which the static
        # scan cannot see through.
        if not dev_mode.is_dev_mode_enabled():
            if package_guard.dispatch_enters_native_transaction(
                current_script,
                current_script.get("path", "true"),
                os.environ.get("SCRIPT_DIR", ""),
            ) and package_guard.busy_native_manager_process() is not None:
                self._begin_busy_wait(current_script)
                return

        # Add script to execution history
        script_name = current_script.get("name", "unknown")
        registry_name = current_script.get("registry_name", script_name)
        self._current_script_name = registry_name  # Stable identity used by the registry
        self._current_script_display_name = script_name
        # Scripts with `# registry: no` never track their own transaction
        # (e.g. sysup.sh only updates the system); call_script children keep
        # registering independently.
        self._current_script_registry_disabled = (
            str(current_script.get("registry", "") or "").strip().lower() == "no"
        )
        self.executed_scripts.append(current_script)
        antenna.add_script_to_history(script_name)

        # Clear transmap file for new script execution
        try:
            self._transmap_path = self._select_transmap_path()
        except RuntimeError as error:
            print(f"Failed to initialize transaction map: {error}", file=sys.stderr)
            self._transmap_path = ""

        script_path = current_script.get("path", "true")
        if current_script.get("reboot") == "yes":
            self.parent.reboot_required = True

        # Queues built outside the open_term_view funnel may still carry a
        # repository entry's repo:// virtual path; script_command() would
        # resolve it against the process cwd and fail. Materialize here, in
        # place, so queue and execution-history references stay consistent.
        if str(script_path).startswith("repo://"):
            try:
                current_script.update(
                    repo_parser.materialize_repo_script(current_script)
                )
                script_path = current_script["path"]
            except (ValueError, NotImplementedError, OSError):
                # Surface the failure on the terminal instead of crashing the
                # runner; child-exit accounting treats it as a failed script.
                self._spawn_error_notice(
                    "Could not prepare repository entry: "
                    f"{current_script.get('name') or current_script.get('path')}"
                )
                return

        self._self_update = current_script.get("self_update", False)
        self._cleanup_script_path = current_script.get("cleanup_path")
        self._current_action_is_removal = bool(self._cleanup_script_path)

        child_env = script_environment(current_script, os.environ.copy())
        self._prepare_runner_state()
        if self._runner_state_path:
            child_env["LINUXTOYS_RUNNER_STATE"] = self._runner_state_path
        else:
            child_env.pop("LINUXTOYS_RUNNER_STATE", None)
        if self._transmap_path:
            child_env["TRANSMAP_PATH"] = self._transmap_path
        else:
            child_env.pop("TRANSMAP_PATH", None)
        # Export CHECKLIST_RUN when running multiple scripts in sequence
        if self.total_scripts > 1:
            child_env['CHECKLIST_RUN'] = '1'
        # SCRIPT_DIR is set by linuxtoys.py at startup relative to the entry point
        # This ensures all scripts can find their libs at the same location
        child_env_list = [f"{key}={value}" for key, value in child_env.items()]

        if dev_mode.is_dev_mode_enabled():
            lib_path = os.path.dirname(__file__)
            shell_exec = [
                sys.executable,
                "-c",
                f'import sys; sys.path.append("{lib_path}"); import dev_mode; dev_mode.dry_run_script("{script_path}")',
            ]

        else:
            shell_exec = script_command(script_path, child_env["SCRIPT_DIR"])

        self.terminal.spawn_async(
            Vte.PtyFlags.DEFAULT,
            None,
            shell_exec,
            child_env_list,
            GLib.SpawnFlags.DEFAULT,
            None,
            None,
            -1,
            None,
            None,
        )

        # Shift focus to terminal to capture user keyboard input
        # This prevents accidental cancellation when search bar or other widgets have focus
        self.terminal.grab_focus()

        self.vbox_main.button_run.set_sensitive(False)
        self.vbox_main.button_remove.set_sensitive(False)

    def _spawn_error_notice(self, message):
        """Fail the current scripted run inside the terminal without a crash.

        A queued entry that cannot execute at all (for example a repository
        entry whose install script could not be materialized) must still go
        through the standard child-exit accounting: the Run button, progress
        bar and completion widgets are reset there. Raising instead would
        leave the run marked active forever.
        """
        try:
            self.terminal.spawn_async(
                Vte.PtyFlags.DEFAULT,
                None,
                [bash_executable(), "-c", "echo " + shlex.quote(message) + "; exit 1"],
                [f"SCRIPT_DIR={os.environ.get('SCRIPT_DIR', '')}"],
                GLib.SpawnFlags.DEFAULT,
                None,
                None,
                -1,
                None,
                None,
            )
        except Exception as exc:
            # Spawn failures are start-up environment problems; keep the same
            # outcome (a failed run) but surface the reason outside VTE.
            traceback.print_exc()
            queue_info = getattr(self, "_current_terminal_queue_info", None)
            self._update_terminal_queue_status(
                queue_info, "failed", failure_reason=f"Could not launch script: {exc}"
            )
            self._current_terminal_queue_info = None
            self.parent._script_running = False
            self._clear_runner_lock()
            self.vbox_main.button_run.set_sensitive(True)

    def _begin_busy_wait(self, script_info):
        """Wait for a running native package operation before dispatching.

        Reuses the same serialization thread as the background-queue wait
        (_wait_for_exclusive_window) so both cases behave identically: poll
        until the manager is idle, then dispatch; after the timeout, report
        that the ongoing operation is taking too long and skip the script.
        """
        if getattr(self, "_busy_wait_started", False):
            return

        self._busy_wait_started = True
        self._busy_wait_script = script_info
        self.parent._script_running = True
        self._set_runner_locked(True)
        if self.terminal is not None:
            waiting = self.translations.get(
                "term_view_queue_wait",
                "Waiting for background operations to finish…",
            )
            self.terminal.feed(f"\r\n{waiting}\r\n".encode())
        threading.Thread(
            target=self._wait_for_busy_manager,
            daemon=True,
            name="linuxtoys-term-busy-wait",
        ).start()

    def _wait_for_busy_manager(self):
        """Poll (off the GTK thread) for the native package manager to go idle."""
        idle, _name = package_guard.wait_for_idle(
            timeout=package_guard.BUSY_WAIT_TIMEOUT_SECONDS
        )
        GLib.idle_add(self._busy_wait_finished, idle)

    def _busy_wait_finished(self, idle):
        """Dispatch after a successful wait, or report a timeout."""
        script_info = getattr(self, "_busy_wait_script", None)
        self._busy_wait_started = False
        self._busy_wait_script = None

        if getattr(self, "_destroyed", False):
            self._set_runner_locked(False)
            return False

        if idle and script_info is not None:
            # Re-enqueue at the front so _run_next_script re-evaluates and
            # dispatches it now that the manager is idle.
            self.script_queue.insert(0, script_info)
            self._set_runner_locked(False)
            self._run_next_script()
            return False

        # Timed out: the ongoing operation is taking too long. The script is
        # finished as cancelled (exit 100), which continues the queue itself.
        self._set_runner_locked(False)
        self._skip_script_for_slow_manager(script_info or {})
        return False

    def _skip_script_for_slow_manager(self, script_info):
        """Report a wait that timed out and finish the script as cancelled.

        The (translated) dialog explains the timeout once per run; afterwards
        the terminal viewer notes the skipped script. The script is then
        finished exactly as if it had exited with code 100 (cancelled) via
        on_child_exit, so the normal completion path runs: transmap cleanup,
        no registry save, and the queue continues (unlocking the terminal once
        it drains).
        """
        title, message = package_guard.timeout_texts(self.translations)

        if not getattr(self, "_busy_manager_dialog_shown", False):
            self._busy_manager_dialog_shown = True
            run_message_dialog(
                self,
                title=title,
                secondary_text=message,
                message_type=Gtk.MessageType.ERROR,
                buttons=[("OK", Gtk.ResponseType.OK)],
                default_response=Gtk.ResponseType.OK,
            )

        if self.terminal is not None:
            name = script_info.get("name", "unknown")
            self.terminal.feed(f"\r\n✗ {name}: {message}\r\n".encode())

        # A script whose wait timed out is counted as cancelled (exit code 100)
        # so the terminal view can be left like any other cancelled run. No
        # child process was spawned, so drive the completion path directly with
        # a synthetic "exited 100" wait status.
        self.on_child_exit(self.terminal, self._synthetic_exit_status(100))

    @staticmethod
    def _synthetic_exit_status(exit_code):
        """Build a wait status byte-pattern as if a child exited with exit_code.

        Mirrors the layout os.WIFEXITED/os.WEXITSTATUS decode: the exit code
        occupies the high byte of a 16-bit status.
        """
        return (int(exit_code) & 0xFF) << 8

    def _report_completion_crash(self):
        """Surface a completion-path exception to the user and bug reports.

        GTK prints signal-handler exceptions to stderr, which no GUI user ever
        sees. Print the traceback there (for terminal launches) and feed it
        into the VTE buffer, so the copy/bug-report button picks it up and the
        next report contains the actual cause.
        """
        details = traceback.format_exc()
        print(details, file=sys.stderr)
        terminal = getattr(self, "terminal", None)
        if terminal is not None:
            try:
                terminal.feed(f"\r\n{details}\r\n".encode())
            except Exception:
                pass

    def on_child_exit(self, term, status):
        self._last_exit_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else None
        if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
            self._run_had_error = True
        # A dying child must never leave navigation locked, including fatal/exit 100 paths.
        self._clear_runner_lock()

        try:
            self._on_child_exit_body(term, status)
        except Exception:
            # Nothing in the completion path may strand the session in
            # "running" mode: an exception here would keep _script_running
            # set, leave the Run button disabled, refuse every later run and
            # block Back with the cancel-script warning. Report the crash and
            # force the queue to continue through the fail-safe done branch.
            self._report_completion_crash()
            self.scripts_executed += 1
            self._run_next_script()

    def _on_child_exit_body(self, term, status):
        # Report the staged record before cleanup or auto-revert branches that
        # return early or replace the script queue.
        queue_info = getattr(self, "_current_terminal_queue_info", None)
        if queue_info is not None:
            self._current_terminal_queue_info = None
            if os.WIFSIGNALED(status):
                self._update_terminal_queue_status(queue_info, "cancelled")
            else:
                code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else None
                if code == 0:
                    self._update_terminal_queue_status(
                        queue_info, "success", exit_code=0
                    )
                elif code in (None, 100):
                    self._update_terminal_queue_status(
                        queue_info, "cancelled", exit_code=100
                    )
                else:
                    self._update_terminal_queue_status(
                        queue_info,
                        "failed",
                        exit_code=code,
                        failure_reason=f"Exited with status {code}",
                    )
        if getattr(self, "_cleanup_script_path", None):
            try:
                if os.path.exists(self._cleanup_script_path):
                    os.remove(self._cleanup_script_path)
            except Exception:
                pass
            self._cleanup_script_path = None

        # Handle transmap file based on exit status
        transmap_path = getattr(self, "_transmap_path", "")

        if os.WIFEXITED(status):
            exit_code = os.WEXITSTATUS(status)

            if exit_code == 0:
                # Success - save to registry and wipe transmap
                script_name = getattr(self, "_current_script_name", "unknown")
                if not getattr(self, "_current_script_registry_disabled", False):
                    ExecutionRegistry._save_to_registry(script_name, transmap_path)

                # Check if flatpak was installed during this script before transmap is deleted
                if not getattr(self, "_flatpak_installed_detected", False):
                    if os.path.exists(transmap_path):
                        try:
                            with open(transmap_path, "r") as f:
                                content = f.read()
                                if "pkg flatpak" in content or "pkg file flatpak" in content:
                                    self._flatpak_installed_detected = True
                        except Exception:
                            pass

                # Clean up any temp directories created by prep_tmp_noram before removing transmap
                ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)

                self._remove_transmap(transmap_path)

            elif exit_code == 100:
                # User cancelled - clean up and wipe transmap but don't save to registry
                ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)

                self._remove_transmap(transmap_path)

        else:
            # Signal termination (e.g., Ctrl+C) - clean up and wipe transmap
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)

            self._remove_transmap(transmap_path)

        # Check for error exit codes and handle auto-reversion or bug report
        if self._is_error_exit_code(status) and not self._current_action_is_removal:
            # Only auto-handle for regular scripts, not removal operations
            # Save the error to registry before attempting auto-revert
            script_name = getattr(self, "_current_script_name", "unknown")
            if not getattr(self, "_current_script_registry_disabled", False):
                ExecutionRegistry._save_to_registry(script_name, transmap_path)

            # Check for out-of-space error and show dialog
            # Read VTE buffer text using existing helper, with fallback to empty string
            terminal_text = getattr(self, "_get_vte_buffer_text", lambda: "")()
            if disk_space.is_out_of_space_error(terminal_text):
                name = getattr(self, "_current_script_display_name", script_name)
                details = disk_space.out_of_space_detail(terminal_text)
                title, message = disk_space.disk_full_dialog_text(
                    self.translations, name, details
                )
                run_message_dialog(
                    self,
                    title=title,
                    secondary_text=message,
                    message_type=Gtk.MessageType.ERROR,
                    buttons=[
                        (
                            self.translations.get("ok_btn_label", "OK"),
                            Gtk.ResponseType.OK,
                        )
                    ],
                    default_response=Gtk.ResponseType.OK,
                )

            auto_reports_enabled = getattr(self.parent, 'auto_error_reports_enabled', False)

            # Submit bug report first if enabled (before auto-revert consumes transmap)
            if auto_reports_enabled:
                self._auto_submit_bug_report_on_error()

            # Temporary non-RAM directories must never survive script termination.
            # Keep the transmap itself for reporting/auto-revert, but remove the
            # directories recorded by prep_tmp_noram.
            ExecutionRegistry._cleanup_tmp_noram_dirs(transmap_path)

            # Try to auto-revert if there are operations in the transmap
            auto_revert_entry = ExecutionRegistry._try_auto_revert(
                transmap_path,
                getattr(self, "_current_script_display_name", script_name),
                self.translations,
            )

            if auto_revert_entry:
                # Auto-revert was successful, execute the reversion script
                self.script_queue = [auto_revert_entry]
                self.total_scripts = 1
                self.scripts_executed = 0
                self.vbox_main.progress_bar.set_fraction(0.0)
                self.vbox_main._update_header_labels(auto_revert_entry)
                waiting_text = self.translations.get(
                    "term_view_waiting", "Waiting {current}/{total}"
                )
                self.vbox_main.progress_bar.set_text(waiting_text.format(current=0, total=1))
                self.vbox_main.button_remove.set_sensitive(False)
                self._run_next_script()
                return  # Skip further processing
            else:
                # No auto-revert possible, wipe transmap only if auto-reporting was enabled
                if auto_reports_enabled:
                    self._remove_transmap(transmap_path)
                # If auto-reporting is disabled, preserve transmap for user to potentially report manually

        self.scripts_executed += 1
        progress = self.scripts_executed / self.total_scripts
        self.vbox_main.progress_bar.set_fraction(progress)
        # Use translatable running/removing text
        running_text = self.translations.get(
            "term_view_running", "Running {current}/{total}"
        )
        if getattr(self, "_current_action_is_removal", False):
            running_text = self.translations.get(
                "term_view_removing", "Removing {current}/{total}"
            )
        self.vbox_main.progress_bar.set_text(
            running_text.format(current=self.scripts_executed, total=self.total_scripts)
        )
        self._run_next_script()

    def _prepare_runner_state(self):
        """Create/reset the shell-to-runner state channel and start watching it."""
        if not getattr(self, "_runner_state_path", ""):
            try:
                directory = "/tmp/linuxtoys"
                os.makedirs(directory, mode=0o700, exist_ok=True)
                self._runner_state_path = os.path.join(
                    directory, f"runner-state-{os.getpid()}-{id(self)}"
                )
            except OSError:
                self._runner_state_path = ""

        if not self._runner_state_path:
            return

        try:
            with open(self._runner_state_path, "w", encoding="utf-8"):
                pass
            os.chmod(self._runner_state_path, 0o600)
        except OSError:
            self._runner_state_path = ""
            return

        self._set_runner_locked(False)
        if not getattr(self, "_runner_state_watch_id", None):
            self._runner_state_watch_id = GLib.timeout_add(
                100, self._poll_runner_state
            )

    def _poll_runner_state(self):
        path = getattr(self, "_runner_state_path", "")
        if not path:
            self._runner_state_watch_id = None
            return False

        try:
            with open(path, "r", encoding="utf-8") as state_file:
                locked = bool(state_file.read().strip())
        except OSError:
            locked = False

        self._set_runner_locked(locked)
        return True

    def _set_runner_locked(self, locked):
        locked = bool(locked)
        self._runner_navigation_locked = locked
        self.parent._runner_navigation_locked = locked

        # A package transaction is intentionally non-interruptible from the UI.
        # Keep terminal output visible, but prevent keyboard input (including
        # Ctrl+C) from reaching the foreground process while the lock is active.
        terminal = getattr(self, "terminal", None)
        if terminal is not None:
            terminal.set_input_enabled(not locked)

        back_button = getattr(self.parent, "back_button", None)
        if back_button is not None:
            back_button.set_sensitive(not locked)

    def _clear_runner_lock(self):
        self._set_runner_locked(False)
        path = getattr(self, "_runner_state_path", "")
        if path:
            try:
                with open(path, "w", encoding="utf-8"):
                    pass
            except OSError:
                pass

    def _release_exclusive_hold_if_done(self):
        """Hand the package managers back to the runner when the session ends.

        Runs on every dispatch decision: while scripts remain the hold is kept
        (an empty runner queue would otherwise interleave jobs between this
        session's scripts), and once the queue is exhausted the hold is
        released so pending runner records can proceed.
        """
        if getattr(self, "_exclusive_hold", False) and not self.script_queue:
            self._release_exclusive_hold()

    def _wait_for_exclusive_window(self):
        """Wait (off the GTK thread) for the runner to pause with no active job."""
        runner = getattr(self.parent, "_appstream_runner", None)
        if runner is None:
            GLib.idle_add(self._exclusive_window_acquired, None)
            return
        # A unique per-wait owner. If the view is torn down before the hold is
        # granted, the runner's owner tracking plus the wait timeout release the
        # wait so the background queue is never parked for a caller that is gone.
        # A fresh object (not id(self)) is used so a recycled interpreter id can
        # never be confused with a different view's hold.
        owner = object()
        self._exclusive_wait_owner = owner
        token = runner.request_exclusive_hold(owner=owner)
        GLib.idle_add(self._exclusive_window_acquired, token)

    def _exclusive_window_acquired(self, token):
        """Resume the queued terminal scripts once the runner window is ours."""
        self._exclusive_wait_started = False
        if getattr(self, "_destroyed", False):
            # The view died while we were waiting. Give the hold straight back
            # so the background queue is never parked for a view that is gone.
            if token is not None:
                runner = getattr(self.parent, "_appstream_runner", None)
                if runner is not None:
                    runner.release_exclusive_hold(token)
            self._exclusive_serialization_disabled = True
            return False
        if token is not None:
            self._exclusive_hold = True
            self._exclusive_hold_token = token
        else:
            # Runner shutting down or the wait timed out: proceed unserialized
            # rather than looping forever behind a queue that never drains.
            self._exclusive_serialization_disabled = True
        if self.script_queue:
            self._run_next_script()
        return False

    def _release_exclusive_hold(self):
        """Hand the package managers back to the runner queue."""
        # Release a hold that was already granted.
        if getattr(self, "_exclusive_hold", False):
            self._exclusive_hold = False
            token = getattr(self, "_exclusive_hold_token", None)
            self._exclusive_hold_token = None
            runner = getattr(self.parent, "_appstream_runner", None)
            if runner is not None:
                runner.release_exclusive_hold(token)
            return
        # The view may be torn down while still waiting to be granted the hold.
        # Drop that pending owner immediately so the runner wait ends now instead
        # of after its backstop timeout.
        owner = getattr(self, "_exclusive_wait_owner", None)
        if owner is not None:
            self._exclusive_wait_owner = None
            runner = getattr(self.parent, "_appstream_runner", None)
            if runner is not None:
                runner.release_exclusive_hold(owner)

    def _is_error_exit_code(self, status):
        """Check if the exit status indicates an error (not success, not cancelled, not normal signal)."""
        # Extract the actual exit code from status
        if os.WIFEXITED(status):
            exit_code = os.WEXITSTATUS(status)
            # 0 = success, 100 = user cancelled
            return exit_code not in (0, 100)
        # If terminated by signal (e.g., keyboard interrupt), it's not an error to report
        # Signals are expected user interactions (Ctrl+C = SIGINT)
        return False

    @staticmethod
    def _select_transmap_path() -> str:
        """Select and prepare a writable transaction-map location."""
        candidates = (
            "/tmp/linuxtoys",
            os.path.expanduser("~/.cache/linuxtoys/tmp"),
        )

        for directory in candidates:
            try:
                os.makedirs(directory, mode=0o700, exist_ok=True)

                if not os.path.isdir(directory):
                    continue

                transmap_path = os.path.join(directory, "transmap")

                # Opening it verifies that the directory and file are writable.
                with open(transmap_path, "w", encoding="utf-8"):
                    pass

                try:
                    os.chmod(transmap_path, 0o600)
                except OSError:
                    pass

                return transmap_path
            except OSError:
                continue

        raise RuntimeError("Could not create a writable transaction map")

    @staticmethod
    def _remove_transmap(transmap_path: str) -> None:
        if not transmap_path:
            return

        try:
            os.remove(transmap_path)
        except FileNotFoundError:
            pass
        except OSError:
            pass
