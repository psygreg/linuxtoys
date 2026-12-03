#!/usr/bin/env python3
"""LinuxToys fallback password dialog.

This is the app's own GTK password prompt.  It is only used when polkit could
not open a privileged session and sudo needs a password (the legacy fallback).
Keeping it in-process with GTK avoids the extra zenity process, its focus and
Wayland quirks, and lets the prompt follow the app's icon and styling.

The password is written to stdout and nowhere else; cancellation writes
nothing and exits 1.
"""

from __future__ import annotations

import argparse
import os
import sys


def _load_gtk():
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    return Gtk


def _set_default_icon(Gtk) -> None:
    icon = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "app",
        "icons",
        "linuxtoys.svg",
    )
    if not os.path.isfile(icon):
        return
    try:
        Gtk.Window.set_default_icon_from_file(icon)
    except Exception:
        pass


def prompt(title: str, text: str) -> str | None:
    Gtk = _load_gtk()
    initialized = Gtk.init_check(None)
    if isinstance(initialized, tuple):
        initialized = initialized[0]
    if not initialized:
        return None

    _set_default_icon(Gtk)
    dialog = Gtk.Dialog(title=title)
    dialog.set_modal(True)
    dialog.set_resizable(False)
    dialog.set_keep_above(True)
    dialog.set_urgency_hint(True)
    dialog.set_position(Gtk.WindowPosition.CENTER)
    dialog.set_default_response(Gtk.ResponseType.OK)
    dialog.add_button(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL)
    accept = dialog.add_button(Gtk.STOCK_OK, Gtk.ResponseType.OK)
    accept.get_style_context().add_class("suggested-action")

    content = dialog.get_content_area()
    content.set_spacing(12)
    content.set_border_width(18)

    label = Gtk.Label(
        label=text
        or "Enter your administrator password to continue."
    )
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_max_width_chars(60)
    content.pack_start(label, False, False, 0)

    entry = Gtk.Entry()
    entry.set_visibility(False)
    entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
    entry.set_activates_default(True)
    entry.set_width_chars(32)
    content.pack_start(entry, False, False, 0)

    dialog.show_all()
    dialog.present()
    entry.grab_focus()
    try:
        if dialog.run() != Gtk.ResponseType.OK:
            return None
        password = entry.get_text()
        return password or None
    finally:
        dialog.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="LinuxToys administrator password prompt"
    )
    parser.add_argument("--title", default="LinuxToys")
    parser.add_argument("--text", default="")
    arguments = parser.parse_args(argv)

    try:
        password = prompt(arguments.title, arguments.text)
    except Exception as exc:
        print(f"linuxtoys-password: {exc}", file=sys.stderr, flush=True)
        return 1
    if not password:
        return 1
    sys.stdout.write(password)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
