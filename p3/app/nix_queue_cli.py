#!/usr/bin/env python3
"""Small Bash bridge between ``nixsys.bash`` and the persistent Nix queue.

Commands (stdout is machine-readable; diagnostics go to stderr):

``path``
    Print the queue file the application reads and writes. A queue left at the
    historical cache location is moved to the durable state location first.

``repair``
    Salvage operations from a damaged queue and print how many were recovered.
    The unreadable original is kept as ``queue.json.corrupt`` beside the queue.

``repair-needed``
    Print ``1`` when the raw queue contains records the app would drop or
    dedupe, else ``0``. The shell uses this to repair before applying.

``snapshot``
    Print the pending operations as JSON (diagnostics only).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
P3_DIR = APP_DIR.parent
if str(P3_DIR) not in sys.path:
    sys.path.insert(0, str(P3_DIR))

from app import nix_queue  # noqa: E402


def main(argv):
    if len(argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    command = argv[1]
    try:
        if command == "path":
            print(nix_queue.effective_queue_path())
            return 0
        if command == "repair":
            print(nix_queue.repair())
            return 0
        if command == "repair-needed":
            print("1" if nix_queue.repair_needed() else "0")
            return 0
        if command == "snapshot":
            print(
                json.dumps(
                    nix_queue.snapshot(),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"Could not access the Nix queue: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # Never leave the shell without a reason.
        print(f"Could not read the Nix queue: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
