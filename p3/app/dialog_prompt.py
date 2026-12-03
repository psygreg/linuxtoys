#!/usr/bin/env python3
"""LinuxToys internal GTK dialogs.

The Bash core renders every interactive dialog through this helper, the same
process model as the fallback password prompt.  It replaces the external
``zenity`` binary while keeping the command-line contract the shell layer
depends on:

* exit ``0`` means the dialog was accepted,
* exit ``1`` means it was cancelled or closed,
* any other status means the helper could not display a dialog, so the shell
  falls back to its terminal implementation.

User-facing text goes to stdout only where the caller expects an answer
(entry text, selected rows, a password); messages and questions print nothing.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Iterable, Sequence

DEFAULT_TITLE = "LinuxToys"
PASSWORD_FALLBACK_TEXT = "Enter your administrator password to continue."

_MESSAGE_ICONS = {
    "info": "dialog-information",
    "warning": "dialog-warning",
    "error": "dialog-error",
    "question": "dialog-question",
}


def _load_gtk():
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    return Gtk


def _icon_candidates() -> Iterable[str]:
    app_icon = os.environ.get("LINUXTOYS_APP_ICON", "").strip()
    if app_icon:
        yield app_icon
    yield os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "icons", "linuxtoys.svg"
    )


def _set_default_icon(Gtk) -> None:
    for icon in _icon_candidates():
        if not icon or not os.path.isfile(icon):
            continue
        try:
            Gtk.Window.set_default_icon_from_file(icon)
        except Exception:
            continue
        return


def _init_gtk(Gtk) -> bool:
    initialized = Gtk.init_check(None)
    if isinstance(initialized, tuple):
        initialized = initialized[0]
    if not initialized:
        return False
    _set_default_icon(Gtk)
    return True


def _base_dialog(Gtk, title: str, *, resizable: bool = False):
    dialog = Gtk.Dialog(title=title or DEFAULT_TITLE)
    dialog.set_modal(True)
    dialog.set_resizable(resizable)
    dialog.set_keep_above(True)
    dialog.set_urgency_hint(True)
    dialog.set_position(Gtk.WindowPosition.CENTER)

    content = dialog.get_content_area()
    content.set_spacing(12)
    content.set_border_width(18)
    return dialog


def _apply_size(dialog, width: int | None, height: int | None) -> None:
    if width and height:
        dialog.set_default_size(max(width, 260), max(height, 120))
    elif width:
        dialog.set_default_size(max(width, 260), -1)
    elif height:
        dialog.set_default_size(-1, max(height, 120))


def _text_label(Gtk, text: str):
    label = Gtk.Label(label=text)
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_max_width_chars(72)
    label.set_selectable(True)
    return label


def _text_body(Gtk, text: str, icon_name: str | None = None):
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    if icon_name:
        image = Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.DIALOG)
        image.set_valign(Gtk.Align.START)
        box.pack_start(image, False, False, 0)
    box.pack_start(_scrolled(Gtk, _text_label(Gtk, text)), True, True, 0)
    return box


def _scrolled(Gtk, child):
    window = Gtk.ScrolledWindow()
    window.set_shadow_type(Gtk.ShadowType.NONE)
    window.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    window.set_propagate_natural_height(True)
    window.set_max_content_height(420)
    window.add(child)
    return window


def _add_button(
    Gtk,
    dialog,
    *,
    label: str = "",
    stock: str = "",
    response: int,
    suggested: bool = False,
):
    button = dialog.add_button(label or stock, response)
    if suggested:
        button.get_style_context().add_class("suggested-action")
    return button


def _run(dialog) -> int:
    dialog.show_all()
    dialog.present()
    return dialog.run()


def run_message(
    kind: str,
    title: str,
    text: str,
    *,
    width: int | None = None,
    height: int | None = None,
) -> int:
    """Show an informational, warning or error message."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    dialog = _base_dialog(Gtk, title)
    _apply_size(dialog, width, height)
    dialog.get_content_area().pack_start(
        _text_body(Gtk, text, _MESSAGE_ICONS.get(kind, "dialog-information")),
        True,
        True,
        0,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    try:
        _run(dialog)
    finally:
        dialog.destroy()
    return 0


def run_question(
    title: str,
    text: str,
    *,
    width: int | None = None,
    height: int | None = None,
    ok_label: str = "",
    cancel_label: str = "",
) -> int:
    """Ask a yes/no question; returns 0 for the accept button and 1 otherwise."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    dialog = _base_dialog(Gtk, title)
    _apply_size(dialog, width, height)
    dialog.get_content_area().pack_start(
        _text_body(Gtk, text, _MESSAGE_ICONS["question"]), True, True, 0
    )
    _add_button(
        Gtk,
        dialog,
        label=cancel_label,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        label=ok_label,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    try:
        response = _run(dialog)
    finally:
        dialog.destroy()
    return 0 if response == Gtk.ResponseType.OK else 1


def _choice_dialog(
    Gtk,
    title: str,
    text: str,
    *,
    width: int | None,
    height: int | None,
):
    dialog = _base_dialog(Gtk, title, resizable=True)
    _apply_size(dialog, width, height)

    content = dialog.get_content_area()
    if text:
        content.pack_start(_text_label(Gtk, text), False, False, 0)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_margin_start(4)
    box.set_margin_end(4)
    box.set_margin_top(4)
    box.set_margin_bottom(4)
    content.pack_start(_scrolled(Gtk, box), True, True, 0)
    return dialog, box


def run_radio(
    title: str,
    text: str,
    choices: Sequence[str],
    *,
    no_default: bool = False,
    selected_index: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> int:
    """Show a single-choice list and print the selected option."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    dialog, box = _choice_dialog(Gtk, title, text, width=width, height=height)
    active_index = selected_index
    if active_index is None and not no_default:
        active_index = 0

    widgets: list[tuple[object, str]] = []
    group = None
    for index, choice in enumerate(choices):
        if group is None:
            button = Gtk.RadioButton.new_with_label(None, choice)
            group = button
        else:
            button = Gtk.RadioButton.new_with_label_from_widget(group, choice)
        button.set_active(index == active_index)
        box.pack_start(button, False, False, 0)
        widgets.append((button, choice))

    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    try:
        response = _run(dialog)
        selected = next(
            (label for widget, label in widgets if widget.get_active()), None
        )
    finally:
        dialog.destroy()
    if response != Gtk.ResponseType.OK or selected is None:
        return 1
    print(selected)
    return 0


def run_checklist(
    title: str,
    text: str,
    choices: Sequence[str],
    *,
    select_all: bool = False,
    initial: Sequence[bool] | None = None,
    separator: str = "\n",
    width: int | None = None,
    height: int | None = None,
) -> int:
    """Show a multi-choice list and print the selected options."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    dialog, box = _choice_dialog(Gtk, title, text, width=width, height=height)
    widgets: list[tuple[object, str]] = []
    for index, choice in enumerate(choices):
        button = Gtk.CheckButton.new_with_label(choice)
        if initial is not None and index < len(initial):
            button.set_active(bool(initial[index]))
        else:
            button.set_active(select_all)
        box.pack_start(button, False, False, 0)
        widgets.append((button, choice))

    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    try:
        response = _run(dialog)
        selected = [label for widget, label in widgets if widget.get_active()]
    finally:
        dialog.destroy()
    if response != Gtk.ResponseType.OK or not selected:
        return 1
    print(separator.join(selected))
    return 0


def run_entry(
    title: str,
    text: str,
    *,
    default: str = "",
    width: int | None = None,
    height: int | None = None,
) -> int:
    """Ask for one line of text and print it."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    dialog = _base_dialog(Gtk, title)
    _apply_size(dialog, width, height)
    content = dialog.get_content_area()
    if text:
        content.pack_start(_text_label(Gtk, text), False, False, 0)

    entry = Gtk.Entry()
    entry.set_text(default)
    entry.set_activates_default(True)
    entry.set_width_chars(40)
    content.pack_start(entry, False, False, 0)

    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    dialog.show_all()
    entry.grab_focus()
    entry.select_region(0, -1)
    try:
        response = _run(dialog)
        value = entry.get_text()
    finally:
        dialog.destroy()
    if response != Gtk.ResponseType.OK:
        return 1
    print(value)
    return 0


def run_textinfo(
    title: str,
    *,
    text: str = "",
    filename: str = "",
    checkbox: str = "",
    width: int | None = None,
    height: int | None = None,
) -> int:
    """Show scrollable read-only text with an optional acknowledgement box."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return 2

    if filename:
        try:
            with open(filename, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError as exc:
            print(f"linuxtoys-dialog: {exc}", file=sys.stderr, flush=True)
            return 2
    elif not text and not sys.stdin.isatty():
        # zenity's text-info reads standard input when no file is given.
        text = sys.stdin.read()

    dialog = _base_dialog(Gtk, title, resizable=True)
    _apply_size(dialog, width, height)
    content = dialog.get_content_area()

    view = Gtk.TextView()
    view.set_editable(False)
    view.set_cursor_visible(False)
    view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    view.get_buffer().set_text(text)
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_shadow_type(Gtk.ShadowType.IN)
    scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_min_content_width(480)
    scrolled.set_min_content_height(320)
    scrolled.add(view)
    content.pack_start(scrolled, True, True, 0)

    acknowledge = None
    if checkbox:
        acknowledge = Gtk.CheckButton.new_with_label(checkbox)
        content.pack_start(acknowledge, False, False, 0)

    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    try:
        response = _run(dialog)
        acknowledged = bool(
            acknowledge is not None and acknowledge.get_active()
        )
    finally:
        dialog.destroy()
    if response != Gtk.ResponseType.OK:
        return 1
    if acknowledged:
        print(checkbox)
    return 0


def prompt_password(title: str, text: str = "") -> str | None:
    """Show the fallback password dialog and return the entered secret."""
    Gtk = _load_gtk()
    if not _init_gtk(Gtk):
        return None

    dialog = _base_dialog(Gtk, title)
    dialog.set_resizable(False)
    content = dialog.get_content_area()

    label = _text_label(Gtk, text or PASSWORD_FALLBACK_TEXT)
    content.pack_start(label, False, False, 0)

    entry = Gtk.Entry()
    entry.set_visibility(False)
    entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
    entry.set_activates_default(True)
    entry.set_width_chars(32)
    content.pack_start(entry, False, False, 0)

    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_CANCEL,
        response=Gtk.ResponseType.CANCEL,
    )
    _add_button(
        Gtk,
        dialog,
        stock=Gtk.STOCK_OK,
        response=Gtk.ResponseType.OK,
        suggested=True,
    )
    dialog.set_default_response(Gtk.ResponseType.OK)
    dialog.show_all()
    entry.grab_focus()
    try:
        response = _run(dialog)
        password = entry.get_text()
    finally:
        dialog.destroy()
    if response != Gtk.ResponseType.OK:
        return None
    return password or None


# --- zenity compatibility ---------------------------------------------------
# Catalog scripts synced independently of the client may still call zenity.
# The Bash wrapper keeps that name working by translating the supported
# dialogs here; no external zenity binary is involved.

_ZENITY_NO_VALUE = {
    "question",
    "info",
    "warning",
    "error",
    "entry",
    "list",
    "text-info",
    "password",
    "radiolist",
    "checklist",
    "imagelist",
    "editable",
    "multiple",
    "hide-header",
    "hide-text",
    "no-wrap",
    "no-markup",
    "modal",
    "auto-scroll",
    "urgency",
    "mid-search",
    "ellipsize",
}

_ZENITY_VALUES = {
    "title",
    "text",
    "width",
    "height",
    "ok-label",
    "cancel-label",
    "entry-text",
    "filename",
    "checkbox",
    "separator",
    "column",
    "icon-name",
    "window-icon",
    "font",
    "default",
    "print-column",
    "hide-column",
    "timeout",
    "time-remaining",
    "percentage",
    "pulsate",
    "scale",
    "value",
    "date-format",
    "forms",
    "add-entry",
    "add-password",
    "add-calendar",
    "add-list",
    "display-column",
    "data",
    "field",
}

_ZENITY_MODES = {
    "question",
    "info",
    "warning",
    "error",
    "entry",
    "list",
    "text-info",
    "password",
}


def _parse_zenity(argv: Sequence[str]) -> tuple[str, dict, list[str]]:
    values: dict[str, str] = {}
    columns: list[str] = []
    positional: list[str] = []
    mode = ""

    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            positional.extend(argv[index + 1 :])
            break

        if argument.startswith("--"):
            name, separator, value = argument[2:].partition("=")
            if name in _ZENITY_MODES:
                mode = name
            elif name in ("radiolist", "checklist", "imagelist"):
                values[name] = "1"
            elif name == "column":
                if separator:
                    columns.append(value)
                elif index + 1 < len(argv):
                    columns.append(argv[index + 1])
                    index += 1
            elif name in _ZENITY_NO_VALUE:
                values[name] = "1"
            elif name in _ZENITY_VALUES:
                if separator:
                    values[name] = value
                elif index + 1 < len(argv):
                    values[name] = argv[index + 1]
                    index += 1
            # Unknown zenity options are ignored for forward compatibility.
        else:
            positional.append(argument)
        index += 1

    values["_columns"] = columns
    return mode, values, positional


def _zenity_int(values: dict, key: str) -> int | None:
    try:
        return int(values.get(key, ""))
    except (TypeError, ValueError):
        return None


def _zenity_list_rows(
    positional: Sequence[str], columns: Sequence[str], *, boolean_first: bool
) -> list[tuple[bool, str]]:
    width = len(columns) or (2 if boolean_first else 1)
    if boolean_first and width < 2:
        width = 2
    rows: list[tuple[bool, str]] = []
    for start in range(0, len(positional), width):
        row = positional[start : start + width]
        if not row:
            continue
        if boolean_first:
            state = row[0].strip().lower() == "true"
            label = " ".join(row[1:]) if len(row) > 1 else ""
        else:
            state = False
            label = " ".join(row) if len(row) > 1 else row[0]
        rows.append((state, label))
    return rows


def _zenity_message(mode: str, values: dict) -> int:
    title = values.get("title", DEFAULT_TITLE)
    text = values.get("text", "")
    width = _zenity_int(values, "width")
    height = _zenity_int(values, "height")
    if mode == "question":
        return run_question(
            title,
            text,
            width=width,
            height=height,
            ok_label=values.get("ok-label", ""),
            cancel_label=values.get("cancel-label", ""),
        )
    return run_message(mode, title, text, width=width, height=height)


def _zenity_entry(values: dict) -> int:
    if values.get("hide-text"):
        password = prompt_password(
            values.get("title", DEFAULT_TITLE), values.get("text", "")
        )
        if password is None:
            return 1
        print(password)
        return 0
    return run_entry(
        values.get("title", DEFAULT_TITLE),
        values.get("text", ""),
        default=values.get("entry-text", ""),
        width=_zenity_int(values, "width"),
        height=_zenity_int(values, "height"),
    )


def _zenity_textinfo(values: dict) -> int:
    return run_textinfo(
        values.get("title", DEFAULT_TITLE),
        text=values.get("text", ""),
        filename=values.get("filename", ""),
        checkbox=values.get("checkbox", ""),
        width=_zenity_int(values, "width"),
        height=_zenity_int(values, "height"),
    )


def _zenity_password(values: dict) -> int:
    password = prompt_password(
        values.get("title", DEFAULT_TITLE), values.get("text", "")
    )
    if password is None:
        return 1
    sys.stdout.write(password)
    sys.stdout.flush()
    return 0


def _zenity_list(values: dict, positional: Sequence[str]) -> int:
    columns = values.get("_columns", [])
    boolean_first = bool(values.get("radiolist") or values.get("checklist"))
    rows = _zenity_list_rows(positional, columns, boolean_first=boolean_first)
    choices = [label for _state, label in rows]
    title = values.get("title", DEFAULT_TITLE)
    text = values.get("text", "")
    width = _zenity_int(values, "width")
    height = _zenity_int(values, "height")

    selected_index = next(
        (index for index, (state, _label) in enumerate(rows) if state), None
    )
    if values.get("radiolist") or (
        not values.get("checklist") and not values.get("multiple")
    ):
        return run_radio(
            title,
            text,
            choices,
            no_default=selected_index is None,
            selected_index=selected_index,
            width=width,
            height=height,
        )

    separator = values.get("separator", "|")
    return run_checklist(
        title,
        text,
        choices,
        initial=[state for state, _label in rows],
        separator=separator,
        width=width,
        height=height,
    )


def _zenity(args: argparse.Namespace) -> int:
    mode, values, positional = _parse_zenity(args.zenity_args)
    if mode in ("info", "warning", "error", "question"):
        return _zenity_message(mode, values)
    if mode == "entry":
        return _zenity_entry(values)
    if mode == "text-info":
        return _zenity_textinfo(values)
    if mode == "password":
        return _zenity_password(values)
    if mode == "list":
        return _zenity_list(values, positional)
    print(
        "linuxtoys-dialog: unsupported zenity dialog request",
        file=sys.stderr,
        flush=True,
    )
    return 2


# --- command line -----------------------------------------------------------


def _add_message_parser(subparsers, name: str) -> None:
    parser = subparsers.add_parser(name)
    parser.add_argument("--title", default=DEFAULT_TITLE)
    parser.add_argument("--text", default="")
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)


def _add_choice_options(parser) -> None:
    parser.add_argument("--title", default=DEFAULT_TITLE)
    parser.add_argument("--text", default="")
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("options", nargs="*")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LinuxToys internal GTK dialogs",
        allow_abbrev=False,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    for name in ("info", "warning", "error"):
        _add_message_parser(subparsers, name)

    message = subparsers.add_parser("message")
    message.add_argument(
        "--type", dest="message_type", choices=("info", "warning", "error"), default="info"
    )
    message.add_argument("--title", default=DEFAULT_TITLE)
    message.add_argument("--text", default="")
    message.add_argument("--width", type=int)
    message.add_argument("--height", type=int)
    message.set_defaults(handler=lambda args: run_message(
        args.message_type,
        args.title,
        args.text,
        width=args.width,
        height=args.height,
    ))

    question = subparsers.add_parser("question")
    question.add_argument("--title", default=DEFAULT_TITLE)
    question.add_argument("--text", default="")
    question.add_argument("--width", type=int)
    question.add_argument("--height", type=int)
    question.add_argument("--ok-label", default="")
    question.add_argument("--cancel-label", default="")
    question.set_defaults(handler=lambda args: run_question(
        args.title,
        args.text,
        width=args.width,
        height=args.height,
        ok_label=args.ok_label,
        cancel_label=args.cancel_label,
    ))

    radio = subparsers.add_parser("radio")
    _add_choice_options(radio)
    radio.add_argument("--no-default", action="store_true")
    radio.set_defaults(handler=lambda args: run_radio(
        args.title,
        args.text,
        args.options,
        no_default=args.no_default,
        width=args.width,
        height=args.height,
    ))

    checklist = subparsers.add_parser("checklist")
    _add_choice_options(checklist)
    checklist.add_argument("--all", action="store_true")
    checklist.set_defaults(handler=lambda args: run_checklist(
        args.title,
        args.text,
        args.options,
        select_all=args.all,
        width=args.width,
        height=args.height,
    ))

    entry = subparsers.add_parser("entry")
    entry.add_argument("--title", default=DEFAULT_TITLE)
    entry.add_argument("--text", default="")
    entry.add_argument("--default", default="")
    entry.add_argument("--width", type=int)
    entry.add_argument("--height", type=int)
    entry.set_defaults(handler=lambda args: run_entry(
        args.title,
        args.text,
        default=args.default,
        width=args.width,
        height=args.height,
    ))

    textinfo = subparsers.add_parser("textinfo")
    textinfo.add_argument("--title", default=DEFAULT_TITLE)
    textinfo.add_argument("--text", default="")
    textinfo.add_argument("--file", default="")
    textinfo.add_argument("--checkbox", default="")
    textinfo.add_argument("--width", type=int)
    textinfo.add_argument("--height", type=int)
    textinfo.set_defaults(handler=lambda args: run_textinfo(
        args.title,
        text=args.text,
        filename=args.file,
        checkbox=args.checkbox,
        width=args.width,
        height=args.height,
    ))

    password = subparsers.add_parser("password")
    password.add_argument("--title", default=DEFAULT_TITLE)
    password.add_argument("--text", default="")
    password.set_defaults(handler=lambda args: _zenity_password(args.__dict__))

    zenity = subparsers.add_parser("zenity")
    zenity.add_argument("zenity_args", nargs=argparse.REMAINDER)
    zenity.set_defaults(handler=_zenity)

    for name in ("info", "warning", "error"):
        subparsers.choices[name].set_defaults(
            handler=lambda args, kind=name: run_message(
                kind,
                args.title,
                args.text,
                width=args.width,
                height=args.height,
            )
        )

    return parser


def main(argv: list[str] | None = None) -> int:
    arguments_list = list(sys.argv[1:] if argv is None else argv)
    if arguments_list[:1] == ["zenity"]:
        # zenity's own options are not this parser's options; hand the rest
        # over untouched so --question/--info/... keep working.
        try:
            return _zenity(argparse.Namespace(zenity_args=arguments_list[1:]))
        except Exception as exc:
            print(f"linuxtoys-dialog: {exc}", file=sys.stderr, flush=True)
            return 2

    parser = build_parser()
    arguments = parser.parse_args(arguments_list)
    handler = getattr(arguments, "handler", None)
    if handler is None:
        return 2
    try:
        return int(handler(arguments))
    except Exception as exc:
        print(f"linuxtoys-dialog: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
