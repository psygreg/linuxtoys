from . import get_icon_path
from .gtk_dialogs import run_message_dialog
from .gtk_common import Gtk, GLib
import threading
from .antenna import antenna


class BugReportDialog(Gtk.Dialog):

    from .official_app_selector import OfficialAppSelector

    """Dialog for collecting bug report information from the user."""
    
    def __init__(self, parent, translations):
        super().__init__(
            title=translations.get("report_label", "Report Bug"),
            parent=parent,
            flags=Gtk.DialogFlags.MODAL,
            buttons=(
                Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                Gtk.STOCK_OK, Gtk.ResponseType.OK
            )
        )
        self.translations = translations
        self.set_default_size(500, 300)
        
        # Get the OK button and style it
        ok_button = self.get_widget_for_response(Gtk.ResponseType.OK)
        ok_button.get_style_context().add_class("suggested-action")
        
        content_area = self.get_content_area()
        content_area.set_spacing(10)
        content_area.set_margin_start(10)
        content_area.set_margin_end(10)
        content_area.set_margin_top(10)
        content_area.set_margin_bottom(10)

        self.selected_app = None

        app_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
        )

        app_label = Gtk.Label(
            label=translations.get(
                "bug_report_app",
                "Application (optional):",
            ),
        )
        app_label.set_halign(Gtk.Align.START)

        self.app_button = Gtk.Button(
            label=translations.get(
                "bug_report_general",
                "LinuxToys",
            )
        )
        self.app_button.set_hexpand(True)
        self.app_button.set_halign(Gtk.Align.FILL)
        self.app_button.connect(
            "clicked",
            self._on_select_app,
        )

        app_box.pack_start(app_label, False, False, 0)
        app_box.pack_start(self.app_button, True, True, 0)

        content_area.pack_start(app_box, False, False, 0)

        # Description
        desc_label = Gtk.Label(
            label=translations.get(
                "bug_report_desc",
                "Please describe the issue you encountered:"
            ),
            xalign=0,
            wrap=True
        )
        content_area.pack_start(desc_label, False, False, 0)
        
        # Text view with scrolling
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_hexpand(True)
        scrolled.set_vexpand(True)
        
        self.text_view = Gtk.TextView()
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD)
        self.text_buffer = self.text_view.get_buffer()
        
        scrolled.add(self.text_view)
        content_area.pack_start(scrolled, True, True, 0)
        
        # System info label
        system_context = antenna.get_system_context()
        info_label = Gtk.Label(
            label=f"<small>{translations.get('system_info', 'System Info')}: {system_context}</small>",
            use_markup=True,
            xalign=0,
            wrap=True
        )
        info_label.set_selectable(True)
        content_area.pack_start(info_label, False, False, 0)
        
        content_area.show_all()
    
    def get_user_comment(self) -> str:
        """Get the user's bug report text."""
        return self.text_buffer.get_text(
            self.text_buffer.get_start_iter(),
            self.text_buffer.get_end_iter(),
            False
        ).strip()

    def _on_select_app(self, button):
        selector = self.OfficialAppSelector(
            self,
            self.translations,
            current_app=self.selected_app,
        )

        self.selected_app = selector.show()

        if self.selected_app:
            self.app_button.set_label(
                self.translations.get(
                    self.selected_app,
                    self.selected_app,
                )
            )
        else:
            self.app_button.set_label(
                self.translations.get(
                    "bug_report_general",
                    "LinuxToys",
                )
            )

    def get_selected_app(self):
        return self.selected_app

def _support_links(
    translations: dict[str, str] | None,
) -> list[tuple[str, str, str, bool]]:
    """Canonical SupportFooter link table (url, label, icon, is_link).

    Single source shared by construction and language updates so URLs,
    icons and translation keys cannot drift apart."""
    translations = translations or {}
    return [
        ("https://linux.toys/documentation.html", "Wiki", "wiki.svg", True),
        (
            "",
            translations.get("report_label", "Report Bug"),
            "report.svg",
            True,
        ),
        (
            "https://dev.linux.toys",
            translations.get("devportal_label", "Credits"),
            "credits.svg",
            True,
        ),
        (
            "https://ko-fi.com/psygreg",
            translations.get("support_footer", "Support this project"),
            "sponsor.svg",
            True,
        ),
    ]

class SupportFooter(Gtk.Box):
    def __init__(self, translations, parent_window=None):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        self.set_margin_top(10)
        self.translations = translations or {}
        self.parent_window = parent_window
        self.set_margin_bottom(10)
        self.set_halign(Gtk.Align.CENTER)

        self.urls_labels = _support_links(self.translations)
        
        # Store button references for later updates
        self.buttons = []

        for i, (url, label, icon, is_link) in enumerate(self.urls_labels):
            if is_link:
                button = Gtk.LinkButton(uri=url if url else "#", label=label)
                # Bug report button - use activate-link signal to prevent navigation
                if url == "":
                    button.connect("activate-link", self._on_bug_report_activated)
            else:
                button = Gtk.Button(label=label)
                button.connect("clicked", self._on_bug_report_clicked)
            
            if icon_path := get_icon_path(icon):
                icon_img = Gtk.Image.new_from_file(icon_path)
                button.set_image(icon_img)
            self.pack_start(button, False, False, 0)
            self.buttons.append((button, i))

            if i < len(self.urls_labels) - 1:
                separator = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
                self.pack_start(separator, False, False, 0)
    
    def update_translations(self, new_translations):
        """Update footer with new translations when language changes"""
        self.translations = new_translations or {}

        # URLs and icons are constant; only labels follow the translations.
        self.urls_labels = _support_links(self.translations)
        
        # Update button labels
        for button, index in self.buttons:
            if index < len(self.urls_labels):
                url, label, icon, is_link = self.urls_labels[index]
                button.set_label(label)
    

    def _on_bug_report_clicked(self, button):
        """Handle bug report button click."""
        # Find the parent window
        parent = self.parent_window
        if not parent:
            parent = self.get_toplevel()
        
        dialog = BugReportDialog(parent, self.translations)
        response = dialog.run()
        
        if response == Gtk.ResponseType.OK:
            comment = dialog.get_user_comment()
            selected_app = dialog.get_selected_app()
            dialog.destroy()

            if comment:
                self._submit_bug_report(
                    comment,
                    parent,
                    selected_app,
                )
            else:
                # Show error if no comment provided
                run_message_dialog(
                    parent,
                    title=self.translations.get("error_label", "Error"),
                    secondary_text=self.translations.get(
                        "bug_report_empty",
                        "Please provide a description of the issue."
                    ),
                    message_type=Gtk.MessageType.ERROR,
                    buttons_type=Gtk.ButtonsType.OK,
                )
        else:
            dialog.destroy()
    
    def _on_bug_report_activated(self, button):
        """Handle bug report link activation (for LinkButton activate-link signal)."""
        self._on_bug_report_clicked(button)
        return True  # Prevent default link navigation
    
    def _submit_bug_report(self, comment: str, parent_window, selected_app=None):
        """Submit bug report in background thread."""
        def submit():
            try:
                system_context = antenna.get_system_context()
                result = antenna.submit_issue(
                    title="User Report: Bug from GUI",
                    logs=comment,
                    context=system_context,
                    is_footer_triggered=True,
                    related_app=selected_app,
                    infer_related_app=False,
                    feature=selected_app,
                )

                if result is None:
                    # Antenna already explained why the report was not filed
                    # (for example, an outdated release).
                    return

                if result.get("duplicate"):
                    GLib.idle_add(
                        self._show_duplicate, parent_window, result
                    )
                    return

                # Show success message on main thread
                GLib.idle_add(self._show_success, parent_window)
            except Exception as e:
                # Show error message on main thread
                GLib.idle_add(self._show_error, parent_window, str(e))
        
        # Run submission in background thread
        thread = threading.Thread(target=submit, daemon=True)
        thread.start()
    
    def _show_success(self, parent_window):
        """Show success dialog."""
        run_message_dialog(
            parent_window,
            title=self.translations.get("success_label", "Success"),
            secondary_text=self.translations.get(
                "bug_report_submitted",
                "Thank you! Your bug report has been submitted."
            ),
            message_type=Gtk.MessageType.INFO,
            buttons_type=Gtk.ButtonsType.OK,
        )

    def _show_duplicate(self, parent_window, issue_data):
        """Show that an identical report already exists for this feature."""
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
        run_message_dialog(
            parent_window,
            title=self.translations.get(
                "bug_report_duplicate_title", "Already Reported"
            ),
            secondary_text=message,
            message_type=Gtk.MessageType.INFO,
            buttons_type=Gtk.ButtonsType.OK,
        )
    
    def _show_error(self, parent_window, error_msg: str):
        """Show error dialog."""
        run_message_dialog(
            parent_window,
            title=self.translations.get("error_label", "Error"),
            secondary_text=self.translations.get(
                "bug_report_failed",
                "Failed to submit bug report: "
            ) + error_msg,
            message_type=Gtk.MessageType.ERROR,
            buttons_type=Gtk.ButtonsType.OK,
        )

class RevealerFooter(Gtk.Revealer):
    def __init__(self, parent):
        super().__init__()

        self.parent = parent
        self.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self.set_transition_duration(300)

        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self.button_box = Gtk.ButtonBox(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=10
        )
        self.button_box.set_layout(Gtk.ButtonBoxStyle.CENTER)
        self.button_box.set_margin_top(5)
        self.button_box.set_margin_bottom(5)

        self.button_next = Gtk.Button(
            label=self.parent.translations.get("next_label", "Next")
        )
        self.button_next.set_image(
            Gtk.Image.new_from_icon_name("go-next", Gtk.IconSize.BUTTON)
        )
        self.button_next.set_always_show_image(True)
        self.button_next.set_tooltip_text(
            self.parent.translations.get("install_btn_label", "Install")
        )
        self.button_next.set_size_request(125, 35)
        self.button_next.connect("clicked", self._on_next_clicked)

        self.button_cancel = Gtk.Button(
            label=self.parent.translations.get("cancel_label", "Cancel")
        )
        self.button_cancel.set_image(
            Gtk.Image.new_from_icon_name("window-close", Gtk.IconSize.BUTTON)
        )
        self.button_cancel.set_always_show_image(True)
        self.button_cancel.set_tooltip_text(
            self.parent.translations.get("cancel_label", "Cancel")
        )
        self.button_cancel.set_size_request(125, 35)
        self.button_cancel.connect("clicked", self._on_cancel_clicked)

        self.button_box.add(self.button_cancel)
        self.button_box.add(self.button_next)

        self.support = SupportFooter(
            self.parent.translations,
            parent_window=self.parent.get_toplevel()
        )

        container.pack_start(self.support, False, False, 0)
        container.pack_start(self.button_box, False, False, 0)
        self.add(container)

    def _on_next_clicked(self, button):
        self.parent.on_install_checklist(button)

    def _on_cancel_clicked(self, button):
        self.parent.on_cancel_checklist(button)
    
    def update_translations(self, new_translations):
        """Update footer buttons with new translations when language changes"""
        # Update own button labels
        self.button_next.set_label(new_translations.get("next_label", "Next"))
        self.button_next.set_tooltip_text(
            new_translations.get("next_label", "Next")
        )
        
        self.button_cancel.set_label(new_translations.get("cancel_label", "Cancel"))
        self.button_cancel.set_tooltip_text(
            new_translations.get("cancel_label", "Cancel")
        )
        
        # Update support footer translations
        self.support.update_translations(new_translations)
