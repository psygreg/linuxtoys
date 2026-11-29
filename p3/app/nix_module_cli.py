#!/usr/bin/env python3
"""Small Bash bridge for the self-healing Nix module parser.

Commands (stdout is machine-readable; diagnostics go to stderr):

``packages <module>``
    Print the package attributes recovered from the module, one per line.
    Markers are not required: a damaged generated module still yields the
    packages it contains.

``imports <module>``
    Print the top-level imports, one per line.

``merge <existing> <rendered> <output>``
    Merge a fresh LinuxToys render with the previous module, preserving
    hand-written imports, non-package list entries and unrelated options.

``repair <module> <output>``
    Rewrite the module with canonical managed markers and package placement,
    without adding or dropping packages.
"""

from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
P3_DIR = APP_DIR.parent
for entry in (str(APP_DIR), str(P3_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

if __package__:
    from . import nix_module
else:  # Executed directly by nixsys.bash.
    import nix_module  # type: ignore[no-redef]


def _read(path: str) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def _write(path: str, text: str) -> None:
    target = Path(path)
    target.write_text(text, encoding="utf-8")


def command_packages(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("packages requires exactly one module path.", file=sys.stderr)
        return 2
    for attr in nix_module.read_packages(arguments[0]):
        print(attr)
    return 0


def command_imports(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("imports requires exactly one module path.", file=sys.stderr)
        return 2
    parsed = nix_module.parse(_read(arguments[0]))
    for item in parsed.imports:
        print(item)
    return 0


def command_merge(arguments: list[str]) -> int:
    if len(arguments) != 3:
        print(
            "merge requires <existing> <rendered> <output>.",
            file=sys.stderr,
        )
        return 2
    existing_path, rendered_path, output_path = arguments
    rendered = _read(rendered_path)
    try:
        existing = _read(existing_path)
    except FileNotFoundError:
        existing = ""
    merged = nix_module.merge_module(rendered, existing)
    _write(output_path, merged)
    return 0


def command_repair(arguments: list[str]) -> int:
    if len(arguments) != 2:
        print("repair requires <module> <output>.", file=sys.stderr)
        return 2
    module_path, output_path = arguments
    text = _read(module_path)
    repaired = nix_module.repair_module(text)
    _write(output_path, repaired)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    command = argv[1]
    arguments = argv[2:]
    try:
        if command == "packages":
            return command_packages(arguments)
        if command == "imports":
            return command_imports(arguments)
        if command == "merge":
            return command_merge(arguments)
        if command == "repair":
            return command_repair(arguments)
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"Could not read or write a Nix module: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # Never leave the shell without a reason.
        print(f"Could not parse the Nix module: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
