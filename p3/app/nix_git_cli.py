#!/usr/bin/env python3
"""Small Bash bridge for the Git-backed Nix file history.

Commands (stdout is JSON; diagnostics go to stderr):

``prepare --path PATH [--label LABEL]``
    Commit live user modifications before LinuxToys writes *PATH*.

``record --path PATH [--label LABEL]``
    Commit the app-written version of *PATH* as its own history entry.

``revert --repo REPO --sha SHA [--label LABEL]``
    Revert one app commit with a user-preserving three-way merge and print the
    files the shell must publish back to their live locations.

``log --path PATH [--limit N]``
    Print history entries for the repository that owns *PATH*.

``status --path PATH``
    Print whether the tracked worktree has uncommitted changes.

Exit status 2 means Git history is unavailable and the caller may fall back to
the legacy one-shot backup behavior.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
P3_DIR = APP_DIR.parent
if str(P3_DIR) not in sys.path:
    sys.path.insert(0, str(P3_DIR))

from app import nix_git  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("command", nargs="?")
    parser.add_argument("--path", default="")
    parser.add_argument("--repo", default="")
    parser.add_argument("--sha", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--transaction", default="")
    parser.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str]) -> int:
    arguments = _parser().parse_args(argv[1:])
    command = str(arguments.command or "").strip()
    try:
        if command == "prepare":
            if not arguments.path:
                raise nix_git.GitHistoryError("prepare requires --path")
            print(
                json.dumps(
                    nix_git.prepare(arguments.path, arguments.label),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        if command == "record":
            if not arguments.path:
                raise nix_git.GitHistoryError("record requires --path")
            print(
                json.dumps(
                    nix_git.record(
                        arguments.path,
                        arguments.label,
                        arguments.transaction,
                    ),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        if command == "transaction-commits":
            if not arguments.repo:
                raise nix_git.GitHistoryError(
                    "transaction-commits requires --repo"
                )
            if not arguments.transaction:
                raise nix_git.GitHistoryError(
                    "transaction-commits requires --transaction"
                )
            print(
                json.dumps(
                    nix_git.transaction_commits(
                        arguments.repo, arguments.transaction
                    ),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        if command == "revert":
            if not arguments.repo:
                raise nix_git.GitHistoryError("revert requires --repo")
            if not arguments.sha:
                raise nix_git.GitHistoryError("revert requires --sha")
            print(
                json.dumps(
                    nix_git.revert(
                        arguments.repo, arguments.sha, arguments.label
                    ),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        if command == "log":
            if not arguments.path:
                raise nix_git.GitHistoryError("log requires --path")
            print(
                json.dumps(
                    nix_git.log(arguments.path, arguments.limit),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        if command == "status":
            if not arguments.path:
                raise nix_git.GitHistoryError("status requires --path")
            print(
                json.dumps(
                    nix_git.status(arguments.path),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            return 0
        print("Unknown command.", file=sys.stderr)
        return 1
    except nix_git.GitUnavailable as error:
        print(f"Nix history unavailable: {error}", file=sys.stderr)
        return 2
    except nix_git.GitHistoryError as error:
        print(f"Nix history: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Nix history I/O error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
