#!/usr/bin/env python3
"""Small CLI bridge between the Bash Nix helpers and ``nix_hardware``.

The hardware selection and rendering live in Python, while ``nixsys.bash``
owns module publication (root-owned system files) and rebuilds. This script
keeps the shell free of JSON/Nix rendering and imports the application package
once per invocation.

Commands (stdout is machine-readable; diagnostics go to stderr):

``hardware <module>``
    Print one installed hardware attribute per line.

``installed``
    Print the current hardware state as JSON.

``apply <module> <queue> <output>``
    Apply queued hardware operations, then render the module to ``output``.
    Nothing is published by this script; the shell does that.

``empty``
    Print an empty hardware module (used before the first selection).

``remove <module> <output> <hardware>...``
    Drop entire hardware entries (used by ``nix_remove_packages``).

``merge <source-module> <target-module> <output>``
    Merge hardware selections exported in a manifest bundle into the target
    module, keeping target-only selections.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
P3_DIR = APP_DIR.parent
if str(P3_DIR) not in sys.path:
    sys.path.insert(0, str(P3_DIR))

from app import nix_hardware  # noqa: E402


def command_hardware(arguments):
    if len(arguments) != 1:
        print("hardware requires exactly one module path.", file=sys.stderr)
        return 2
    for hardware in sorted(nix_hardware.read_state(arguments[0])):
        print(hardware)
    return 0


def command_installed(_arguments):
    print(
        json.dumps(
            {"system": sorted(nix_hardware.installed_hardware())},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    return 0


def command_apply(arguments):
    if len(arguments) != 3:
        print(
            "apply requires <module> <queue> <output>.",
            file=sys.stderr,
        )
        return 2
    try:
        _state, _changed, warnings = nix_hardware.apply_queue(*arguments)
    except (OSError, ValueError) as error:
        print(f"Nix hardware: {error}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"Nix hardware: {warning}", file=sys.stderr)
    return 0


def command_empty(arguments):
    if arguments:
        print("empty takes no arguments.", file=sys.stderr)
        return 2
    sys.stdout.write(nix_hardware.empty_module())
    return 0


def command_remove(arguments):
    if len(arguments) < 3:
        print(
            "remove requires <module> <output> <hardware>...",
            file=sys.stderr,
        )
        return 2
    module, output, *hardware = arguments
    try:
        changed = nix_hardware.remove_hardware(module, hardware, output)
    except (OSError, ValueError) as error:
        print(f"Nix hardware: {error}", file=sys.stderr)
        return 1
    print("1" if changed else "0")
    return 0


def command_merge(arguments):
    if len(arguments) != 3:
        print(
            "merge requires <source-module> <target-module> <output>.",
            file=sys.stderr,
        )
        return 2
    source, target, output = arguments
    try:
        state = nix_hardware.merge_states(
            nix_hardware.read_state(target),
            nix_hardware.read_state(source),
        )
        Path(output).write_text(
            nix_hardware.render_module(state), encoding="utf-8"
        )
    except (OSError, ValueError) as error:
        print(f"Nix hardware: {error}", file=sys.stderr)
        return 1
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    command = argv[1]
    arguments = argv[2:]
    try:
        if command == "hardware":
            return command_hardware(arguments)
        if command == "installed":
            return command_installed(arguments)
        if command == "apply":
            return command_apply(arguments)
        if command == "empty":
            return command_empty(arguments)
        if command == "remove":
            return command_remove(arguments)
        if command == "merge":
            return command_merge(arguments)
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    except Exception as error:  # Never leave the shell without a reason.
        print(f"Could not update Nix hardware state: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
