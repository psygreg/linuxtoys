import sys
import os
import threading

# Only import GTK-related modules if not in CLI mode
if os.environ.get('EASY_CLI') != '1':
    from gi.repository import Gio
    from .gtk_common import Gtk, Gdk, GdkPixbuf, GLib
    from .window import AppWindow

from .lang_utils import load_translations, create_translator
from .manifest_helper import find_script_by_name
from . import uri_parser
from .easy_cli import easy_cli_handler, easy_cli_run_script
from .compat import can_escalate_privileges, is_supported_system
from . import get_app_resource_path, get_icon_path

# Only define GUI classes if not in CLI mode
if os.environ.get('EASY_CLI') != '1':
    class Application(Gtk.Application):
        APPLICATION_ID = "toys.linux.LinuxToys"

        def __init__(self, translations, *args, **kwargs):
            kwargs.setdefault("flags", Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
            super().__init__(
                *args,
                application_id=self.APPLICATION_ID,
                **kwargs,
            )
            self.window = None
            self.translations = translations

        def do_activate(self):
            if not self.window:
                self.window = AppWindow(self, self.translations)
                self.load_css()
            self.window.present()

        def do_command_line(self, command_line):
            """Handle normal launches and browser-triggered LinuxToys URIs."""
            arguments = [str(arg) for arg in command_line.get_arguments()]
            extra_args = arguments[1:]

            self.activate()

            if not extra_args:
                return 0

            if len(extra_args) != 1:
                print("Error: LinuxToys accepts only one URI request at a time.")
                if self.window:
                    self.window.show_external_install_error(
                        self.translations.get(
                            "uri_single_request_message",
                            "LinuxToys accepts only one URI request at a time.",
                        )
                    )
                return 2

            request = extra_args[0]
            if request.startswith("linuxtoys:"):
                target = uri_parser.parse_install_uri(request)
                if target is None:
                    print(f"Error: Unsupported LinuxToys URI: {request}")
                    if self.window:
                        self.window.show_external_install_error(
                            self.translations.get(
                                "uri_invalid_message",
                                "The requested LinuxToys link is invalid or unsupported.",
                            )
                        )
                    return 2
                if self.window:
                    self.window.handle_external_install_request(target)
                return 0

            local_file = Gio.File.new_for_commandline_arg(request)
            package_path = local_file.get_path()
            if package_path and os.path.isfile(package_path) and self.window:
                if self.window.handle_package_open_request(package_path):
                    return 0

            print(f"Error: Unsupported LinuxToys file request: {request}")
            if self.window:
                self.window.show_external_install_error(
                    self.translations.get(
                        "package_view_unsupported",
                        "This file is not a supported package for this system.",
                    )
                )
            return 2

        def load_css(self):
            try:
                css_provider = Gtk.CssProvider()
                # Use the app resource path resolver
                css_path = get_app_resource_path('style.css')
                css_provider.load_from_path(css_path)
                screen = Gdk.Screen.get_default()
                Gtk.StyleContext.add_provider_for_screen(
                    screen, css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
            except Exception as e:
                print(f"Error loading CSS: {e}")

translations = load_translations()  # Auto-detect language from lang_utils
_ = create_translator()  # Create translator function from lang_utils

def run():

    # CLI/UPD_SERVICE modes prune expired removal registry entries just like
    # the GUI does at startup (removal/auto-revert entries older than a week).
    if os.environ.get('UPD_SERVICE') == '1' or os.environ.get('EASY_CLI') == '1':
        try:
            from .term_registry import ExecutionRegistry
            pruned = ExecutionRegistry.prune_expired_removal_entries(
                max_age_days=7,
                extra_prefixes=ExecutionRegistry.localized_removal_prefixes(translations),
            )
            if pruned:
                print(f"Pruned {pruned} expired removal registry entries")
        except Exception as e:
            print(f"Registry prune failed: {e}")

    if os.environ.get('UPD_SERVICE') == '1':
        # Set EASY_CLI mode for the script execution
        os.environ['EASY_CLI'] = '1'
        print("\n" + "=" * 60)
        print("Now running system update...")
        print("=" * 60 + "\n")

        try:
            # Find and run sysup.sh script
            script_info = find_script_by_name('sysup', translations)
            if script_info:
                exit_code = easy_cli_run_script(script_info)
                sys.exit(exit_code)
            else:
                print("Error: sysup.sh script not found")
                sys.exit(1)
        except Exception as e:
            print(f"Error running sysup.sh in UPD_SERVICE mode: {e}")
            sys.exit(1)

    if os.environ.get('EASY_CLI') == '1':
        sys.exit(easy_cli_handler(translations))

    # Check if the system is supported before starting GUI
    if not is_supported_system():
        # Show error dialog and exit
        dialog = Gtk.MessageDialog(
            transient_for=None,
            flags=0,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.OK,
            text=translations.get('unsupported_os_title', 'Unsupported System')
        )
        dialog.format_secondary_text(
            translations.get('unsupported_os_message', 'Unsupported operating system.')
        )
        dialog.run()
        dialog.destroy()
        sys.exit(1)

    # LinuxToys installs and updates software through polkit or sudo. A user
    # who can use neither would fail every run partway through, so say so now
    # and stop.
    if not can_escalate_privileges():
        from .gtk_dialogs import run_privilege_required_dialog
        run_privilege_required_dialog(None, translations=translations)
        sys.exit(1)

    # Run kernel update check for psycachy kernels (debian/ubuntu only)
    try:
        import threading
        def async_kernel_check():
            try:
                # Lazy import to keep EASY_CLI mode independent from GTK dependencies.
                from .kernel_update_helper import run_kernel_update_check
                run_kernel_update_check(show_dialog=True, verbose=False, translations=translations)
            except Exception as e:
                print(f"Kernel update check failed: {e}")

        # Run kernel check in background thread to prevent blocking
        kernel_thread = threading.Thread(target=async_kernel_check, daemon=True)
        kernel_thread.start()
    except Exception as e:
        print(f"Kernel update check thread failed: {e}")

    try:
        icon_path = get_icon_path("linuxtoys.svg")
        if icon_path:
            # The first SVG rasterization initializes librsvg (~30 ms). Decode
            # it on a worker and only hand the finished pixbuf back to GTK, so
            # window construction does not pay that cost synchronously.
            def load_default_icon(path=icon_path):
                try:
                    icon_pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                        path, 128, 128, True
                    )
                except Exception:
                    def fallback():
                        try:
                            Gtk.Window.set_default_icon_from_file(path)
                        except Exception:
                            pass
                    GLib.idle_add(fallback)
                    return
                GLib.idle_add(Gtk.Window.set_default_icon, icon_pixbuf)

            threading.Thread(
                target=load_default_icon,
                daemon=True,
                name="linuxtoys-default-icon",
            ).start()
        else:
            print("Warning: App icon not found (linuxtoys.svg)")
    except Exception as e:
        print(f"Warning: Could not set app icon: {e}")

    app = Application(translations)
    app.run(sys.argv)
