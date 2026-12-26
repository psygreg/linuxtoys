from __future__ import annotations
from html import escape as _html_escape
from typing import Iterable, Optional, Tuple, Union
from .gtk_common import Gtk, GLib, get_toplevel_window
from .lang_utils import create_translator

# (label, response) or (label, response, css_class) button rows.
DialogButton = Tuple[str, Gtk.ResponseType]
DialogButtonSpec = Union[DialogButton, Tuple[str, Gtk.ResponseType, str]]


def pango_bold(text: str) -> str:
    """Render one plain-text value in Pango bold markup."""
    return f"<b>{_html_escape(str(text), quote=False)}</b>"


def run_message_dialog(
    parent: Optional[Gtk.Widget],
    *,
    title: str,
    secondary_text: str = "",
    secondary_markup: bool = False,
    message_type: Gtk.MessageType = Gtk.MessageType.INFO,
    buttons: Optional[Iterable[DialogButtonSpec]] = None,
    buttons_type: Gtk.ButtonsType = Gtk.ButtonsType.NONE,
    default_response: Optional[Gtk.ResponseType] = None,
) -> Gtk.ResponseType:
    """Create, run, and destroy a standard application message dialog.

    ``buttons`` adds custom button rows (optionally with a style class such
    as ``destructive-action``); ``buttons_type`` selects one of GTK's
    built-in localized button sets instead. They are mutually exclusive.
    Set ``secondary_markup`` when ``secondary_text`` carries Pango markup.
    """
    parent_window = get_toplevel_window(parent) if parent else None

    # Dialogs triggered from non-widget helpers (such as Antenna) may not
    # receive a parent explicitly. Tie them to the application's active
    # window instead of creating an unowned top-level window.
    if parent_window is None:
        application = Gtk.Application.get_default()
        if application is not None:
            parent_window = application.get_active_window()

    kwargs = {
        "flags": 0,
        "message_type": message_type,
        "buttons": buttons_type,
        "text": title,
        "modal": True,
    }

    if parent_window is not None:
        kwargs["transient_for"] = parent_window

    dialog = Gtk.MessageDialog(**kwargs)

    if secondary_text:
        if secondary_markup:
            dialog.format_secondary_markup(secondary_text)
        else:
            dialog.format_secondary_text(secondary_text)

    for button in buttons or []:
        label, response = button[0], button[1]
        added = dialog.add_button(label, response)
        if len(button) > 2 and button[2]:
            added.get_style_context().add_class(button[2])

    if default_response is not None:
        dialog.set_default_response(default_response)

    try:
        return dialog.run()
    finally:
        dialog.destroy()

def run_removal_confirmation_dialog(
    parent: Optional[Gtk.Widget],
    *,
    title: str,
    message: str,
    translations: Optional[dict] = None,
    confirm_label: Optional[str] = None,
    leftover_paths: Optional[Iterable] = None,
    default_response: Optional[Gtk.ResponseType] = None,
):
    """Confirm a removal and optionally include the app's leftover user data.

    Returns ``(confirmed, remove_leftover)``. The leftover checkbox only
    appears when ``leftover_paths`` has entries.
    """
    t = translations or {}
    parent_window = get_toplevel_window(parent) if parent else None
    if parent_window is None:
        application = Gtk.Application.get_default()
        if application is not None:
            parent_window = application.get_active_window()

    kwargs = {
        "flags": 0,
        "message_type": Gtk.MessageType.WARNING,
        "buttons": Gtk.ButtonsType.NONE,
        "text": title,
        "modal": True,
    }
    if parent_window is not None:
        kwargs["transient_for"] = parent_window
    dialog = Gtk.MessageDialog(**kwargs)
    dialog.format_secondary_text(message)
    dialog.add_button(t.get("cancel_btn_label", "Cancel"), Gtk.ResponseType.CANCEL)
    dialog.add_button(
        confirm_label or t.get("yes", "Yes"), Gtk.ResponseType.YES
    )
    dialog.set_default_response(
        default_response if default_response is not None else Gtk.ResponseType.CANCEL
    )

    checkbox = None
    paths = [str(path) for path in (leftover_paths or ())]
    if paths:
        checkbox = Gtk.CheckButton.new_with_label(
            t.get(
                "remove_leftover_data_checkbox",
                "Also remove leftover user data for this app",
            )
        )
        checkbox.set_tooltip_text("\n".join(paths))
        checkbox.set_margin_start(12)
        checkbox.set_margin_end(12)
        checkbox.set_margin_bottom(8)
        checkbox.show_all()
        dialog.get_content_area().pack_start(checkbox, False, False, 0)

    try:
        response = dialog.run()
        return (
            response == Gtk.ResponseType.YES,
            bool(checkbox is not None and checkbox.get_active()),
        )
    finally:
        dialog.destroy()


def run_version_gate_dialog(
    parent: Optional[Gtk.Widget],
    *,
    translations: Optional[dict] = None,
    current: str = "",
    latest: str = "",
    behind: int = 0,
) -> bool:
    """Explain a refused script run on an outdated LinuxToys installation.

    The caller has already decided the run must not happen; this dialog only
    explains why and offers the update. Returns True when the user chose
    "Update now" so the caller can open the update flow.
    """
    t = translations or {}
    message = t.get(
        "version_block_message",
        "This LinuxToys version (${current}) is ${count} releases behind the "
        "latest published version (${latest}). Running scripts is disabled "
        "until LinuxToys is updated.",
    ).replace(
        "${current}", current or "unknown"
    ).replace(
        "${count}", str(behind or 0)
    ).replace(
        "${latest}", latest or "unknown"
    )

    return run_message_dialog(
        parent,
        title=t.get("version_block_title", "Scripts Disabled"),
        secondary_text=message,
        message_type=Gtk.MessageType.WARNING,
        buttons=[
            (t.get("version_block_update_now_btn", "Update Now"), Gtk.ResponseType.OK),
            (t.get("script_runner_close", "Close"), Gtk.ResponseType.CLOSE),
        ],
        default_response=Gtk.ResponseType.OK,
    ) == Gtk.ResponseType.OK


def run_privilege_required_dialog(
    parent: Optional[Gtk.Widget],
    *,
    translations: Optional[dict] = None,
) -> None:
    """Explain that this user cannot use sudo or polkit, which LinuxToys needs to install software.

    The caller closes the application afterwards; this dialog only explains why.
    """
    t = translations or {}
    run_message_dialog(
        parent,
        title=t.get("privilege_required_title", "Administrator Access Required"),
        secondary_text=t.get(
            "privilege_required_message",
            "This user cannot use sudo, so LinuxToys cannot install, update or remove software. "
            "Make sure sudo is installed, add the user to the sudo group (Debian, Ubuntu) or the wheel group "
            "(Fedora, Arch, openSUSE), "
            "then open LinuxToys again.",
        ),
        message_type=Gtk.MessageType.ERROR,
        buttons=[(t.get("script_runner_close", "Close"), Gtk.ResponseType.CLOSE)],
        default_response=Gtk.ResponseType.CLOSE,
    )


class WaitDialog(Gtk.Dialog):
	def __init__(self, parent, message="Waiting..."):
		_ = create_translator()
		super().__init__(title=_("waiting_title"), transient_for=parent, modal=True)
		self.set_default_size(128, 48)
		self.set_resizable(False)

		box = self.get_content_area()
		h = Gtk.Box(spacing=12)
		h.set_border_width(12)
		box.add(h)

		self.spinner = Gtk.Spinner()
		self.spinner.set_size_request(32, 32)
		h.pack_start(self.spinner, False, False, 0)

		# Use translated message if default, otherwise use provided message
		if message == "Waiting...":
			message = _("waiting_message")
		label = Gtk.Label(label=message)
		label.set_xalign(0)
		h.pack_start(label, True, True, 0)

		self.show_all()

	def start(self):
		self.spinner.start()
		self.show_all()

	def stop(self):
		self.destroy()

def run_startup_recommendations_dialog(parent, translations, recommendations):
    """Ask whether to install recommended host integration features.

    Returns ``(accepted, dont_remind)``. ``recommendations`` contains stable
    internal IDs (flathub, rpmfusion, multilib), while all visible text comes
    from translation keys.
    """
    parent_window = get_toplevel_window(parent) if parent else None
    dialog = Gtk.Dialog(
        title=translations.get(
            "startup_recommendations_title", "Recommended system setup"
        ),
        transient_for=parent_window,
        modal=True,
    )
    dialog.add_button(
        translations.get("startup_recommendations_not_now", "Not now"),
        Gtk.ResponseType.CANCEL,
    )
    install_button = dialog.add_button(
        translations.get("startup_recommendations_install", "Install recommended"),
        Gtk.ResponseType.OK,
    )
    install_button.get_style_context().add_class("suggested-action")
    dialog.set_default_response(Gtk.ResponseType.OK)
    dialog.set_resizable(False)

    content = dialog.get_content_area()
    content.set_spacing(12)
    content.set_border_width(18)

    intro = Gtk.Label(
        label=translations.get(
            "startup_recommendations_message",
            "LinuxToys recommends enabling the following features for better software availability on this system:",
        )
    )
    intro.set_xalign(0)
    intro.set_line_wrap(True)
    intro.set_max_width_chars(64)
    content.pack_start(intro, False, False, 0)

    names = {
        "brew": translations.get("startup_recommendation_homebrew", "Homebrew"),
        "flathub": translations.get("startup_recommendation_flathub", "Flathub"),
        "rpmfusion": translations.get("startup_recommendation_rpmfusion", "RPM Fusion"),
        "multilib": translations.get("startup_recommendation_multilib", "Multilib"),
    }

    features = Gtk.Label()
    features.set_markup(
        "\n".join(
            f"• <b>{GLib.markup_escape_text(names[item])}</b>"
            for item in recommendations
            if item in names
        )
    )
    features.set_xalign(0)
    features.set_selectable(False)
    content.pack_start(features, False, False, 0)

    dont_remind = Gtk.CheckButton.new_with_label(
        translations.get(
            "startup_recommendations_dont_remind", "Don't remind me again"
        )
    )
    content.pack_start(dont_remind, False, False, 0)

    dialog.show_all()
    try:
        response = dialog.run()
        return response == Gtk.ResponseType.OK, dont_remind.get_active()
    finally:
        dialog.destroy()
