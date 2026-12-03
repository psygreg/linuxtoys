#!/usr/bin/env python3
"""LinuxToys fallback password dialog entry point.

The dialog implementation lives in ``dialog_prompt.py`` so passwords and every
other app dialog share the same GTK styling, icon and process model.  This
module keeps the historical ``password_prompt.py`` command available for the
Bash privilege layer and for older synced scripts.

The password is written to stdout and nowhere else; cancellation writes
nothing and exits 1.
"""

from __future__ import annotations

import argparse
import sys

try:
    from .dialog_prompt import prompt_password
except ImportError:
    try:
        from dialog_prompt import prompt_password
    except ImportError:
        from app.dialog_prompt import prompt_password


def prompt(title: str, text: str = "") -> str | None:
    return prompt_password(title, text)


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
        return 2
    if not password:
        return 1
    sys.stdout.write(password)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
