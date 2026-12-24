from .gtk_common import Gtk, Gdk, GdkPixbuf, GLib
import os
import threading
import random
from . import get_app_resource_path, get_icon_path, compat, adult_content
from .updater import __version__
from .lang_utils import escape_for_markup

class AboutDialog:
    def __init__(self, parent_window, translations):
        self.parent_window = parent_window
        self.translations = translations
        self.contributors = []
        self.app_version = __version__

    def _get_compat_display_string(self):
        """Get a formatted string of relevant compat keys to display"""
        compat_keys = compat.get_system_compat_keys()
        
        # Order of priority for display
        os_keys = [
            "tuxedo", "debian", "ubuntu", "zorin", "cachy", "arch", "fedora", 
            "rhel", "suse", "solus", "manjaro", "ostree", "ublue", "gregos"
        ]
        desktop_keys = ["desktop-gnome", "desktop-plasma", "desktop-other"]
        
        # Get the primary OS key
        primary_os = None
        for key in os_keys:
            if key in compat_keys:
                primary_os = key
                break
        
        # Get the desktop environment key
        desktop_env = None
        for key in desktop_keys:
            if key in compat_keys:
                desktop_env = key.replace("desktop-", "").capitalize()
                break
        
        # Format the display string
        display_parts = []
        if primary_os:
            display_parts.append(primary_os.capitalize())
        if desktop_env:
            display_parts.append(desktop_env)
        
        return " | ".join(display_parts) if display_parts else "Unknown"

    def _get_random_icon(self):
        """Returns path to a random icon (easter egg)"""
        icon_options = ["linuxtoys.svg"]
        
        # Try to add icons from the old folder
        try:
            old_icons_path = get_app_resource_path("../app/icons/old")
            if os.path.isdir(old_icons_path):
                old_icons = [f for f in os.listdir(old_icons_path) if f.endswith(('.svg', '.png'))]
                icon_options.extend(old_icons)
        except Exception:
            pass
        
        # Randomly select an icon filename
        selected_icon = random.choice(icon_options)
        
        # If it's from the old folder, adjust the path
        if selected_icon in ["linuxtoys_256x256.png", "linuxtoys_legacy.png", "linuxtoys_toolbox.svg"]:
            return get_icon_path(f"old/{selected_icon}")
        else:
            return get_icon_path(selected_icon)

    def show_about_dialog(self):
        """Creates and shows the About dialog"""
        dialog = Gtk.Dialog(
            title=self.translations.get('about_title', 'About LinuxToys'),
            parent=self.parent_window,
            flags=Gtk.DialogFlags.MODAL | Gtk.DialogFlags.DESTROY_WITH_PARENT
        )
        dialog.set_default_size(512, 310)
        dialog.set_resizable(False)

        notebook = Gtk.Notebook()
        notebook.set_size_request(-1, 310)
        content_area = dialog.get_content_area()
        main_stack = Gtk.Stack()
        content_area.add(main_stack)
        main_stack.add_named(notebook, "about")

        # ---------------------------
        # ---------------------------
        aba_sobre = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        aba_sobre.set_border_width(16)
        
        # App header section
        app_header = self._create_app_header()
        aba_sobre.pack_start(app_header, False, False, 0)
        
        # Separator
        separator1 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        aba_sobre.pack_start(separator1, False, False, 0)
        
        # Author section
        author_section = self._create_author_section()
        aba_sobre.pack_start(author_section, False, False, 0)
        
        # Separator
        separator2 = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        aba_sobre.pack_start(separator2, False, False, 0)
        
        # Contributors section
        contributors_section = self._create_contributors_section()
        aba_sobre.pack_start(contributors_section, False, False, 0)
        
        notebook.append_page(aba_sobre, Gtk.Label(label=self.translations.get('about_tab', 'About')))


        # ---------------------------
        # ---------------------------
        aba_licenca = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        aba_licenca.set_border_width(10)
        license_path = get_app_resource_path("../LICENSE")
        
        # Add the version number to the license header
        license_header_text = f"LinuxToys {self.app_version}"
        licenca_header = Gtk.Label(label=license_header_text)
        licenca_header.set_justify(Gtk.Justification.CENTER)
        aba_licenca.pack_start(licenca_header, False, False, 0)
        
        # Load license text from file
        licenca_label = Gtk.Label(label="License file not found.")
        try:
            with open(license_path, "r", encoding="utf-8") as f:
                license_text = f.read()
                licenca_label = Gtk.Label(label=license_text)
        except Exception as e:
            print(f"Error loading license. {e}")
        licenca_label.set_justify(Gtk.Justification.LEFT)
        licenca_label.set_line_wrap(True)
        licenca_label.set_selectable(True)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(licenca_label)
        aba_licenca.pack_start(scroll, True, True, 0)
        notebook.append_page(aba_licenca, Gtk.Label(label=self.translations.get('license_tab', 'License')))
        
        # ---------------------------
        # Options tab (adult content preference)
        aba_opcoes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        aba_opcoes.set_border_width(16)
        aba_opcoes.set_margin_top(12)
        aba_opcoes.set_margin_bottom(12)

        adult_check = Gtk.CheckButton(
            label=self.translations.get(
                "adult_content_toggle", "Enable adult content (18+)"
            )
        )
        adult_check.set_active(bool(adult_content.is_adult_content_enabled()))

        # Keep the checkbox and a re-entrancy guard on the dialog so the
        # programmatic revert below does not reopen the confirmation dialog.
        dialog.adult_content_check = adult_check
        dialog.adult_content_guard = False

        def notify_adult_content_preference():
            callback = getattr(
                self.parent_window, "on_adult_content_preference_changed", None
            )
            if callable(callback):
                callback()

        def show_adult_content_warning():
            dialog.set_title(
                self.translations.get(
                    "adult_content_confirm_title", "Enable Adult Content?"
                )
            )
            main_stack.set_visible_child_name("adult_warning")
            cancel_button.grab_focus()

        def hide_adult_content_warning():
            main_stack.set_visible_child_name("about")
            dialog.set_title(
                self.translations.get("about_title", "About LinuxToys")
            )
            notebook.set_current_page(options_page_number)
            adult_check.grab_focus()

        def cancel_adult_content():
            hide_adult_content_warning()

        def on_dialog_key_press(widget, event):
            if (
                main_stack.get_visible_child_name() == "adult_warning"
                and event.keyval == Gdk.KEY_Escape
            ):
                cancel_adult_content()
                return True
            return False

        def enable_adult_content():
            adult_content.set_adult_content_enabled(True)
            dialog.adult_content_guard = True
            try:
                adult_check.set_active(True)
            finally:
                dialog.adult_content_guard = False
            hide_adult_content_warning()
            notify_adult_content_preference()

        def on_adult_content_toggled(check_button):
            if dialog.adult_content_guard:
                return
            if check_button.get_active():
                dialog.adult_content_guard = True
                try:
                    check_button.set_active(False)
                finally:
                    dialog.adult_content_guard = False
                show_adult_content_warning()
                return
            adult_content.set_adult_content_enabled(False)
            notify_adult_content_preference()

        adult_check.connect("toggled", on_adult_content_toggled)
        aba_opcoes.pack_start(adult_check, False, False, 0)
        options_page_number = notebook.append_page(
            aba_opcoes, Gtk.Label(label=self.translations.get("options_tab", "Options"))
        )

        warning_page, cancel_button = self._create_adult_content_warning(
            cancel_adult_content, enable_adult_content
        )
        main_stack.add_named(warning_page, "adult_warning")

        dialog.connect("key-press-event", on_dialog_key_press)

        main_stack.set_visible_child_name("about")
        dialog.show_all()
        
        # Load contributors in background
        threading.Thread(target=self._load_contributors, daemon=True).start()
        
        # Run dialog
        response = dialog.run()
        dialog.destroy()


    def _create_adult_content_warning(self, on_cancel, on_enable):
        """Create the in-dialog adult-content confirmation page."""
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        page.set_border_width(24)
        page.set_valign(Gtk.Align.CENTER)

        warning_icon = Gtk.Image.new_from_icon_name(
            "dialog-warning-symbolic", Gtk.IconSize.DIALOG
        )
        warning_icon.set_pixel_size(48)
        warning_icon.set_halign(Gtk.Align.CENTER)
        page.pack_start(warning_icon, False, False, 0)

        title_text = self.translations.get(
            "adult_content_confirm_title", "Enable Adult Content?"
        )
        title_label = Gtk.Label()
        title_label.set_markup(f"<b><big>{escape_for_markup(title_text)}</big></b>")
        title_label.set_line_wrap(True)
        title_label.set_halign(Gtk.Align.CENTER)
        title_label.set_justify(Gtk.Justification.CENTER)
        page.pack_start(title_label, False, False, 0)

        message_label = Gtk.Label(
            label=self.translations.get(
                "adult_content_confirm_message",
                "Adult content includes applications intended for adults only, which may contain sexually explicit material or other mature themes. Only continue if you are 18 or older and wish to see this content.",
            )
        )
        message_label.set_line_wrap(True)
        message_label.set_halign(Gtk.Align.CENTER)
        message_label.set_justify(Gtk.Justification.CENTER)
        message_label.set_max_width_chars(60)
        page.pack_start(message_label, False, False, 0)

        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        button_box.set_halign(Gtk.Align.CENTER)

        cancel_button = Gtk.Button(
            label=self.translations.get("adult_content_confirm_cancel", "Cancel")
        )
        cancel_button.connect("clicked", lambda *_: on_cancel())
        button_box.pack_start(cancel_button, False, False, 0)

        enable_button = Gtk.Button(
            label=self.translations.get(
                "adult_content_confirm_enable", "Enable Adult Content"
            )
        )
        enable_button.get_style_context().add_class("suggested-action")
        enable_button.connect("clicked", lambda *_: on_enable())
        button_box.pack_start(enable_button, False, False, 0)

        page.pack_start(button_box, False, False, 0)

        return page, cancel_button


    def _create_app_header(self):
        """Creates the app header with icon, name and description"""
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header_box.set_halign(Gtk.Align.CENTER)
        
        # App icon (randomly selected - easter egg!)
        try:
            icon_path = self._get_random_icon()
            if icon_path and os.path.exists(icon_path):
                # For SVG files, load as pixbuf with specific size
                try:
                    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        icon_path, 72, 72, True
                    )
                    app_icon = Gtk.Image.new_from_pixbuf(pixbuf)
                except Exception:
                    # Fallback if icon loading fails
                    app_icon = Gtk.Image.new_from_icon_name("applications-utilities", Gtk.IconSize.DIALOG)
                    app_icon.set_pixel_size(64)
            else:
                raise FileNotFoundError("Icon not found")
        except Exception:
            app_icon = Gtk.Image.new_from_icon_name("applications-utilities", Gtk.IconSize.DIALOG)
            app_icon.set_pixel_size(64)
        
        # Text box
        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        text_box.set_margin_top(10) # top margin
        
        # App name
        name_label = Gtk.Label()
        name_label.set_markup(f"<big><big><b>LinuxToys</b></big></big>")
        name_label.set_halign(Gtk.Align.START)

        # App version
        version_label = Gtk.Label()
        version_text = self.translations.get('version_label', 'Versão:')
        compat_display = self._get_compat_display_string()
        version_label.set_markup(f"<small>{escape_for_markup(version_text)} {self.app_version} | {escape_for_markup(compat_display)}</small>")
        version_label.set_halign(Gtk.Align.START)
        
        # App description
        description = self.translations.get("subtitle", "A collection of tools for Linux in a user-friendly way.")
        desc_label = Gtk.Label(label=description)
        desc_label.set_line_wrap(True)
        desc_label.set_halign(Gtk.Align.START)
        desc_label.set_max_width_chars(52)
        
        text_box.pack_start(name_label, False, False, 0)
        text_box.pack_start(version_label, False, False, 0) # Adds the version below the name
        text_box.pack_start(desc_label, False, False, 0)
        
        header_box.pack_start(app_icon, False, False, 0)
        header_box.pack_start(text_box, True, True, 0)
        
        return header_box
        
    def _create_author_section(self):
        """Creates the author section with photo and info"""
        author_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        author_box.set_halign(Gtk.Align.CENTER)
        
        # Author photo
        try:
            # Load the author photo in its original resolution (36x36)
            icon_path = get_icon_path("psyicon.png")
            if icon_path:
                author_photo = Gtk.Image.new_from_file(icon_path)
            else:
                raise FileNotFoundError("psyicon.png not found")
        except Exception:
            author_photo = Gtk.Image.new_from_icon_name("avatar-default", Gtk.IconSize.DIALOG)
            author_photo.set_pixel_size(36)
        
        # Author info
        author_info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        
        # Author name
        author_name = Gtk.Label()
        author_name.set_markup("<b>Victor 'psygreg' Gregory</b>")
        author_name.set_halign(Gtk.Align.START)
        
        # Author role
        role_text = self.translations.get('project_lead', 'Project Lead')
        author_role = Gtk.Label()
        author_role.set_markup(f"<small>{escape_for_markup(role_text)}</small>")
        author_role.set_halign(Gtk.Align.START)
        
        author_info_box.pack_start(author_name, False, False, 0)
        author_info_box.pack_start(author_role, False, False, 0)
        
        author_box.pack_start(author_photo, False, False, 0)
        author_box.pack_start(author_info_box, True, True, 0)
        
        return author_box
        
    def _create_contributors_section(self):
        """Creates the contributors section"""
        contributors_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        
        # Contributors title
        contributors_title = Gtk.Label()
        contributors_text = self.translations.get('contributors', 'Contributors')
        contributors_title.set_markup(f"<b>{escape_for_markup(contributors_text)}</b>")
        contributors_title.set_halign(Gtk.Align.CENTER)
        
        # Contributors grid (will be populated when data loads)
        self.contributors_grid = Gtk.Grid()
        self.contributors_grid.set_column_spacing(48)
        self.contributors_grid.set_row_spacing(8)
        self.contributors_grid.set_halign(Gtk.Align.CENTER)
        
        # Loading label
        self.loading_label = Gtk.Label(label="Loading contributors...")
        self.loading_label.set_halign(Gtk.Align.CENTER)
        
        contributors_box.pack_start(contributors_title, False, False, 0)
        contributors_box.pack_start(self.loading_label, False, False, 0)
        contributors_box.pack_start(self.contributors_grid, True, True, 0)
        
        return contributors_box
        
    def _load_contributors(self):
        """Loads contributors from GitHub API in background thread"""
        import requests

        try:
            response = requests.get(
                "https://api.github.com/repos/psygreg/linuxtoys/contributors",
                timeout=10
            )
            if response.status_code == 200:
                contributors_data = response.json()
                # Filter out 'psygreg' (project lead), 'Script Update Bot', and 'Gitea Actions'
                excluded_users = {'psygreg', 'script update bot', 'gitea actions'}
                filtered_contributors = [
                    c for c in contributors_data 
                    if c.get('login', '').lower() not in excluded_users
                ]
                # Get top 9 contributors (after filtering)
                self.contributors = filtered_contributors[:9]
                # Update UI in main thread
                GLib.idle_add(self._update_contributors_ui)
            else:
                GLib.idle_add(self._show_contributors_error)
        except Exception as e:
            print(f"Error loading contributors: {e}")
            GLib.idle_add(self._show_contributors_error)
            
    def _update_contributors_ui(self):
        """Updates the contributors UI with loaded data"""
        # Hide loading label
        self.loading_label.hide()
        
        # Clear existing grid content
        for child in self.contributors_grid.get_children():
            self.contributors_grid.remove(child)
        
        # Add contributors in a 3-column layout
        for i, contributor in enumerate(self.contributors):
            row = i // 3
            col = i % 3
            
            # Create contributor label
            contributor_label = Gtk.Label(label=contributor.get('login', ''))
            contributor_label.set_halign(Gtk.Align.START)
            
            self.contributors_grid.attach(contributor_label, col, row, 1, 1)
        
        # Only show the grid if there are contributors
        if self.contributors:
            self.contributors_grid.show_all()
        
    def _show_contributors_error(self):
        """Shows error message when contributors can't be loaded"""
        self.loading_label.set_text("Unable to load contributors")

def show_about_dialog(parent_window, translations):
    """Convenience function to show the about dialog"""
    about_dialog = AboutDialog(parent_window, translations)
    about_dialog.show_about_dialog()