import sys
from requests.exceptions import ConnectionError, Timeout

from .gtk_common import Gtk, Vte
from .gtk_dialogs import run_message_dialog
from .term_registry import ExecutionRegistry
from .antenna import antenna

BUG_REPORT_MAX_LINES = 200

def _report_tail(text: str) -> str:
    """Keep the most recent terminal lines, without blank lines at either edge."""
    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines[-BUG_REPORT_MAX_LINES:])

class BugReporting:
    def _get_vte_buffer_text(self) -> str:
        """Read the terminal's whole buffer, scrollback included, from VTE.

        The script output is rendered into the VTE widget through a PTY and never
        passes through the Python process's stdout/stderr, so antenna's log_capture
        buffer is empty for real script runs.

        get_text_format() exports only the rows on screen, so output scrolled out of
        view was lost, and an unmapped or squeezed terminal exported nothing although
        the output was in the buffer. A range from the first retained row down to a
        screen below the cursor does not depend on the viewport; rows past the end
        of the buffer come back blank and are trimmed.
        """
        terminal = getattr(self, "terminal", None)
        if terminal is None:
            return ""

        try:
            if hasattr(terminal, "get_text_range_format"):
                _column, cursor_row = terminal.get_cursor_position()
                result = terminal.get_text_range_format(
                    Vte.Format.TEXT, 0, 0, cursor_row + terminal.get_row_count(), 0
                )
            else:
                result = terminal.get_text_format(Vte.Format.TEXT)
        except Exception:
            return ""

        text = result[0] if isinstance(result, tuple) else result
        return _report_tail(text) if isinstance(text, str) else ""

    def _get_terminal_text(self) -> str:
        """Extract the terminal output for bug reporting.

        Order of preference:
        1. The VTE text buffer, scrollback included.
        2. antenna's in-memory log_capture buffer (only has Python-side output).
        """
        text = self._get_vte_buffer_text()
        if text.strip():
            return text

        # Last resort: Python-side captured stdout/stderr.
        try:
            logs = antenna.log_capture.get_logs()
            return logs if isinstance(logs, str) else ""
        except Exception:
            return ""
 
    def _show_bug_report_confirmation_dialog(self):
        response = run_message_dialog(
            self,
            title=self.translations.get(
                "bug_report_confirm_title",
                "Send Bug Report?",
            ),
            secondary_text=self.translations.get(
                "bug_report_confirm_message",
                "Your terminal output will be sent to the remote server to help us fix issues. Do you want to continue?"
            ),
            message_type=Gtk.MessageType.QUESTION,
            buttons=[
                (
                    self.translations.get("cancel_btn_label", "Cancel"),
                    Gtk.ResponseType.CANCEL,
                ),
                (
                    self.translations.get("send_btn_label", "Send"),
                    Gtk.ResponseType.YES,
                ),
            ],
            default_response=Gtk.ResponseType.CANCEL,
        )
        return response == Gtk.ResponseType.YES
 
    def _show_bug_report_result_dialog(self, success: bool, issue_data: dict = None):
        if success and issue_data:
            issue_url = issue_data.get("issue_url", "")
            issue_number = issue_data.get("issue_number", "")
            response = run_message_dialog(
                self,
                title=self.translations.get(
                    "bug_report_success_title",
                    "Bug Report Submitted",
                ),
                secondary_text=self.translations.get(
                    "bug_report_success_message",
                    "Thank you! Your bug report has been submitted.\n"
                    "Issue #{issue_number}: {issue_url}",
                ).format(issue_number=issue_number, issue_url=issue_url),
                message_type=Gtk.MessageType.INFO,
                buttons=[("OK", Gtk.ResponseType.OK)],
                default_response=Gtk.ResponseType.OK,
            )
            return response == Gtk.ResponseType.OK
        else:
            response = run_message_dialog(
                self,
                title=self.translations.get(
                    "bug_report_failed_title",
                    "Bug Report Failed",
                ),
                secondary_text=self.translations.get(
                    "bug_report_failed_message",
                    "Could not submit the bug report. Please try again later."
                ),
                message_type=Gtk.MessageType.ERROR,
                buttons=[("OK", Gtk.ResponseType.OK)],
                default_response=Gtk.ResponseType.OK,
            )
            return response == Gtk.ResponseType.OK
 
    def _show_bug_report_empty_dialog(self):
        """Tell the user there is no terminal output to report, and do not submit."""
        return run_message_dialog(
            self,
            title=self.translations.get(
                "bug_report_empty_title",
                "Nothing to Report",
            ),
            secondary_text=self.translations.get(
                "bug_report_empty_logs",
                "There is no terminal output to send. Run a script first, then try again.",
            ),
            message_type=Gtk.MessageType.WARNING,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )

    def _last_terminal_line(self) -> str:
        """The last non-blank line of the terminal output, which says why a run ended."""
        lines = [line.strip() for line in self._get_vte_buffer_text().split("\n")]
        return next((line for line in reversed(lines) if line), "")

    def _show_bug_report_cancelled_dialog(self):
        """Explain a cancelled or skipped run instead of filing a report for it."""
        return run_message_dialog(
            self,
            title=self.translations.get("bug_report_cancelled_title", "Nothing to Report"),
            secondary_text=self.translations.get(
                "bug_report_cancelled_message",
                "The last run was cancelled or skipped, so there is nothing to report.\n\nLast message: {reason}",
            ).format(reason=self._last_terminal_line() or "-"),
            message_type=Gtk.MessageType.INFO,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )

    def _show_bug_report_rejected_dialog(self):
        """The server found no text it could file from the terminal output."""
        return run_message_dialog(
            self,
            title=self.translations.get("bug_report_rejected_title", "Nothing to Report"),
            secondary_text=self.translations.get(
                "bug_report_rejected_message",
                "The terminal output had no text that could be sent, so the report was not submitted.",
            ),
            message_type=Gtk.MessageType.WARNING,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )

    def _show_bug_report_duplicate_dialog(self, issue_data: dict = None):
        """An identical log was already filed for this feature; do not resubmit."""
        issue_data = issue_data or {}
        message = self.translations.get(
            "bug_report_duplicate_message",
            "A report with the same log was already submitted for this feature, "
            "so no new issue was created.",
        )
        issue_number = issue_data.get("issue_number")
        issue_url = issue_data.get("issue_url")
        if issue_number or issue_url:
            message = f"{message}\n\n" + self.translations.get(
                "bug_report_duplicate_issue",
                "Previous issue: #{issue_number}: {issue_url}",
            ).format(
                issue_number=issue_number or "-",
                issue_url=issue_url or "-",
            )
        return run_message_dialog(
            self,
            title=self.translations.get(
                "bug_report_duplicate_title",
                "Already Reported",
            ),
            secondary_text=message,
            message_type=Gtk.MessageType.INFO,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )

    def _show_bug_report_network_error_dialog(self, title: str, message: str):
        response = run_message_dialog(
            self,
            title=(title),
            secondary_text=(message),
            message_type=Gtk.MessageType.ERROR,
            buttons=[
                ("OK", Gtk.ResponseType.OK),
            ],
        )
        return response == Gtk.ResponseType.OK
 
    def _copy_terminal_text(self, copy_all=False):
        """Copy terminal text to clipboard."""
        if copy_all and hasattr(self.terminal, "select_all"):
            self.terminal.select_all()
 
        if hasattr(self.terminal, "copy_clipboard_format"):
            self.terminal.copy_clipboard_format(Vte.Format.TEXT)
        else:
            self.terminal.copy_clipboard()
 
        if copy_all and hasattr(self.terminal, "unselect_all"):
            self.terminal.unselect_all()
 
    def on_copy_clicked(self, button):
        """Handle bug report button click."""
        # Exit 100 is LinuxToys' cancellation status (authentication refused, a
        # skipped script): nothing to report, so explain that instead.
        if getattr(self, "_last_exit_code", None) == 100:
            self._show_bug_report_cancelled_dialog()
            return
        if not self._show_bug_report_confirmation_dialog():
            return
        
        try:
            script_name = getattr(self, "_current_script_name", None)
            if not script_name and self.script_queue:
                script_name = self.script_queue[0].get("name")

            # Get terminal logs
            logs = self._get_terminal_text()
            
            # If terminal logs are empty, try to get registry data for this script
            if not logs or logs.strip() == "":
                registry_logs = ExecutionRegistry._get_last_registry_execution(script_name)
                if registry_logs:
                    logs = f"[Using registry data from last execution]\n{registry_logs}"

            # Never send an empty report. If there is no real terminal output and no
            # registry fallback, stop here and tell the user, instead of letting the
            # downstream padding in antenna.submit_issue (transmap / registry footer)
            # fabricate a non-empty body from operations metadata.
            if not logs or logs.strip() == "":
                self._show_bug_report_empty_dialog()
                return

            # Gather system information
            context_parts = []
            
            # Add script execution info
            if self.script_queue or self.scripts_executed > 0:
                context_parts.append(f"Scripts executed: {self.scripts_executed}/{self.total_scripts}")
            
            # Add system info (OS, GPU)
            system_context = antenna.get_system_context()
            if system_context:
                context_parts.append(system_context)
            
            # Add script execution history
            history_context = antenna.get_history_context()
            if history_context:
                context_parts.append(history_context)
            
            context = " | ".join(context_parts)
            
            # Submit the issue using antenna
            title = self.translations.get(
                "bug_report_title", "Bug Report from LinuxToys"
            )
            result = antenna.submit_issue(
                title=title, logs=logs, context=context, feature=script_name
            )

            # A None result means submission was intentionally blocked/cancelled
            # by Antenna (for example, because this LinuxToys version is outdated).
            # Antenna has already shown the appropriate explanation, so do not
            # follow it with the generic submission-failed dialog.
            if result is None:
                return

            if result.get("duplicate"):
                self._show_bug_report_duplicate_dialog(result)
                return

            # Show result dialog
            self._show_bug_report_result_dialog(True, result)
        except antenna.EmptyReportError:
            self._show_bug_report_rejected_dialog()
        except ConnectionError:
            self._show_bug_report_network_error_dialog(
                self.translations.get(
                    "bug_report_no_connection",
                    "No Internet Connection",
                ),
                self.translations.get(
                    "bug_report_no_connection_message",
                    "Unable to send bug report: No internet connection detected. Please check your network and try again.",
                )
            )
        except Timeout:
            self._show_bug_report_network_error_dialog(
                self.translations.get(
                    "bug_report_timeout",
                    "Connection Timeout",
                ),
                self.translations.get(
                    "bug_report_timeout_message",
                    "Unable to send bug report: Server connection timed out. Please try again later.",
                )
            )
        except Exception as e:
            if "500" in str(e) or "502" in str(e) or "503" in str(e):
                self._show_bug_report_network_error_dialog(
                    self.translations.get(
                        "bug_report_server_error",
                        "Server Error",
                    ),
                    self.translations.get(
                        "bug_report_server_error_message",
                        "Unable to send bug report: The server encountered an error. Please try again later.",
                    )
                )
            else:
                print(f"Error submitting bug report: {e}", file=sys.stderr)
                self._show_bug_report_result_dialog(False)

    def _auto_submit_bug_report_on_error(self):
        """Automatically submit a bug report when a script exits with an error code."""
        # Check if auto error reports are enabled
        auto_reports_enabled = getattr(self.parent, 'auto_error_reports_enabled', False)
        if not auto_reports_enabled:
            return
        
        try:
            script_name = getattr(self, "_current_script_name", None)
            if not script_name and self.script_queue:
                script_name = self.script_queue[0].get("name")

            # Get terminal logs
            logs = self._get_terminal_text()

            # Do not auto-file a report with no real output.
            if not logs or logs.strip() == "":
                return

            # Gather system information
            context_parts = []
            
            # Add script execution info
            if self.script_queue or self.scripts_executed > 0:
                context_parts.append(f"Scripts executed: {self.scripts_executed}/{self.total_scripts}")
            
            # Add system info (OS, GPU)
            system_context = antenna.get_system_context()
            if system_context:
                context_parts.append(system_context)
            
            # Add script execution history
            history_context = antenna.get_history_context()
            if history_context:
                context_parts.append(history_context)
            
            context = " | ".join(context_parts)
            
            # Submit the issue using antenna (silently, without showing confirmation dialog)
            title = self.translations.get(
                "bug_report_title", "Bug Report from LinuxToys"
            )
            result = antenna.submit_issue(
                title=title, logs=logs, context=context, feature=script_name
            )
            
            # Optionally show result, but don't block the user
            if result:
                # Silent submission - just log it
                pass
        except (ConnectionError, Timeout):
            # Network errors - silently skip, user can report manually
            pass
        except Exception:
            # Any other errors - silently skip
            pass