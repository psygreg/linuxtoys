#!/usr/bin/env python3

"""
Version Update Helper Script

Generates the next LinuxToys version with the X.YYYY.MMDD.Y scheme and writes
it to:
1. src/ver (single source of truth read by the build tooling)
2. p3/app/updater/__init__.py (updater's __version__)
3. p3/app/release_base.py (master commit this release was built on)

X is the major version, taken from the version currently stored in src/ver
(7 at the time of writing). YYYY.MMDD is the current date in UTC, so
maintainers in different time zones always generate the same version. Y is
the build number: 0 for the first release of the day, incremented for each
additional release made on the same UTC day.

The release baseline is HEAD *before* the generated version is committed. The
running application uses it to compare its bundled Bash libraries with the
current master tree whenever the live script catalog updates, hiding entries
that require library functions the installed release does not ship yet.

All paths are resolved relative to this script, so it can be run from any
working directory. The updater reads __version__ from __init__.py, so
updating that file keeps the application and the version file in sync.

Usage: python3 update_version.py
Example generated version: 7.2026.1205.0
"""

import os
import re
import subprocess
import sys
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

VERSION_FILE_PATH = os.path.join(REPO_ROOT, "src", "ver")
UPDATER_INIT_PATH = os.path.join(REPO_ROOT, "p3", "app", "updater", "__init__.py")
RELEASE_BASE_PATH = os.path.join(REPO_ROOT, "p3", "app", "release_base.py")

DEFAULT_MAJOR_VERSION = 7
VERSION_PATTERN = re.compile(
    r"^(?P<major>\d+)\.(?P<year>\d{4})\.(?P<month>\d{2})(?P<day>\d{2})\.(?P<build>\d+)$"
)


def read_version_file(version_file_path: str = VERSION_FILE_PATH) -> str | None:
    """Return the version stored in *version_file_path*, or None if unreadable."""
    try:
        with open(version_file_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def extract_major_version(version: str | None) -> int:
    """Return the major component of *version* (falling back to 7)."""
    match = re.match(r"^(\d+)", (version or "").strip())
    return int(match.group(1)) if match else DEFAULT_MAJOR_VERSION


def next_build_number(version: str | None, release_day: str) -> int:
    """Return the build number to use for *release_day* (YYYY.MMDD)."""
    match = VERSION_PATTERN.fullmatch((version or "").strip())
    if not match:
        return 0
    current_day = f"{match.group('year')}.{match.group('month')}{match.group('day')}"
    if current_day != release_day:
        return 0
    return int(match.group("build")) + 1


def generate_version(
    now: datetime | None = None,
    current_version: str | None = None,
) -> str:
    """Generate the next version, using *now* (defaults to the current UTC time)."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)

    release_day = f"{moment.year:04d}.{moment.month:02d}{moment.day:02d}"
    major_version = extract_major_version(current_version)
    build_number = next_build_number(current_version, release_day)

    return f"{major_version}.{release_day}.{build_number}"


def update_version_file(
    new_version: str,
    version_file_path: str = VERSION_FILE_PATH,
) -> bool:
    """
    Update the version in the src/ver file.
    """
    if not os.path.isfile(version_file_path):
        print(f"Error: version file {version_file_path} not found!")
        return False

    try:
        with open(version_file_path, 'w', encoding='utf-8') as f:
            f.write(new_version + '\n')

        print(f"Successfully updated version file {version_file_path}")
        return True

    except Exception as e:
        print(f"Error updating version file: {e}")
        return False


def update_updater_version(
    new_version: str,
    file_path: str = UPDATER_INIT_PATH,
) -> bool:
    """
    Update the version in the updater's __init__.py file.
    """
    if not os.path.isfile(file_path):
        print(f"Warning: File {file_path} not found!")
        return False

    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        pattern = r'__version__\s*=\s*"[^"]*"'
        replacement = f'__version__ = "{new_version}"'

        new_content = re.sub(pattern, replacement, content)

        if new_content == content:
            if f'__version__ = "{new_version}"' in content:
                print("updater/__init__.py already at requested version")
                return True
            print("Warning: __version__ string not found or not changed in updater!")
            return False

        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(new_content)

        print("Successfully updated version in updater/__init__.py")
        return True

    except Exception as e:
        print(f"Error updating updater version: {e}")
        return False


def current_head_commit() -> str | None:
    """Return the repository HEAD commit, or None outside a git checkout."""
    try:
        result = subprocess.run(
            ["git", "-C", REPO_ROOT, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    commit = result.stdout.strip()
    return commit if re.fullmatch(r"[0-9a-f]{40}", commit) else None


def read_release_base_commit(file_path: str = RELEASE_BASE_PATH) -> str | None:
    """Return the baseline commit stored in *file_path*, or None if unreadable."""
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return None
    match = re.search(
        r'(?m)^RELEASE_BASE_COMMIT\s*=\s*"([0-9a-f]{0,40})"\s*$', content
    )
    return match.group(1) if match else None


def update_release_base_commit(
    commit: str,
    file_path: str = RELEASE_BASE_PATH,
) -> bool:
    """Record *commit* as the release baseline in the compatibility module."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        print(f"Error: invalid release baseline commit: {commit!r}")
        return False

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError as e:
        print(f"Error reading release baseline file: {e}")
        return False

    pattern = r'(?m)^RELEASE_BASE_COMMIT\s*=\s*"[0-9a-f]*"\s*$'
    replacement = f'RELEASE_BASE_COMMIT = "{commit}"'
    new_content, replacements = re.subn(pattern, replacement, content)

    if replacements != 1:
        print("Warning: RELEASE_BASE_COMMIT declaration not found or ambiguous")
        return False

    try:
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)
    except OSError as e:
        print(f"Error updating release baseline: {e}")
        return False

    print(f"Successfully recorded release baseline {commit}")
    return True


def main() -> int:
    if len(sys.argv) != 1:
        print("Usage: python3 update_version.py")
        print("The version is generated automatically from the current UTC date.")
        return 1

    # Capture HEAD before the version bump is written: that commit is the code
    # tree this release actually ships.
    base_commit = current_head_commit()
    if base_commit is None:
        print("Warning: could not resolve git HEAD; keeping the previous release baseline")

    current_version = read_version_file()
    new_version = generate_version(current_version=current_version)
    print(f"Generated version {new_version} from the current UTC date")

    success = True

    if not update_version_file(new_version):
        success = False

    if not update_updater_version(new_version):
        success = False

    if base_commit is not None and not update_release_base_commit(base_commit):
        success = False

    if success:
        print(f"Version successfully updated to {new_version}")
        print("Remember to commit this change and create a new release tag!")
        return 0

    print("Failed to update version")
    return 1


if __name__ == "__main__":
    sys.exit(main())
