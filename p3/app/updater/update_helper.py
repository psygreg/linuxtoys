import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import shlex

from . import __version__
from . import version_gate
from ..dev_mode import is_dev_mode_enabled


def installed_appimage_paths() -> list[str]:
    """Return executable LinuxToys AppImages referenced by desktop entries.

    Gear Lever (the AppImage route's integrator) rewrites TryExec/Exec to the
    integrated file's absolute path, optionally wrapped in an ``env`` command.
    The self-updater removes the previous AppImage only after the replacement
    launcher is verified, so the running process's APPIMAGE path is stale on
    success: this discovers the new launcher to restart into. Newest first.
    """
    applications = os.path.join(
        os.path.expanduser("~"), ".local", "share", "applications"
    )
    try:
        names = os.listdir(applications)
    except OSError:
        return []

    paths: list[str] = []
    seen: set[str] = set()
    for name in names:
        if not name.endswith(".desktop"):
            continue
        try:
            with open(
                os.path.join(applications, name), encoding="utf-8", errors="replace"
            ) as handle:
                lines = handle.readlines()
        except OSError:
            continue
        if not any("linuxtoys" in line.lower() for line in lines):
            continue
        for line in lines:
            if not line.startswith(("TryExec=", "Exec=")):
                continue
            try:
                tokens = shlex.split(line.split("=", 1)[1], posix=True)
            except ValueError:
                continue
            for token in tokens:
                # `env VAR=/path/appimage /path/appimage` carries the token in
                # the assignment first; the executable itself follows.
                candidate = (
                    token.split("=", 1)[-1]
                    if "=" in token and not token.startswith("/")
                    else token
                )
                if not candidate.lower().endswith(".appimage"):
                    continue
                if not os.path.isabs(candidate):
                    continue
                if candidate in seen:
                    continue
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    seen.add(candidate)
                    paths.append(candidate)

    paths.sort(key=lambda path: os.path.getmtime(path), reverse=True)
    return paths


def get_current_version():
    """Read the installed version from the LinuxToys CLI when available."""
    try:
        result = subprocess.run(
            ["linuxtoys", "--version"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        version = result.stdout.strip()
        if re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
            return version
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    return __version__

class UpdateHelper:
    def __init__(self):
        self._current_ver = get_current_version()
        self._latest_ver = {}

    def _update_available(self) -> bool:
        # GregOS ships LinuxToys inside its image, so it only updates with the
        # system image. Never report an update (and never trigger the update
        # dialog or background update) there. Every other host is unchanged.
        from ..compat import self_updates_disabled

        if self_updates_disabled():
            return False

        if not is_dev_mode_enabled():
            if not is_from_repository():
                return self._check_for_updates()

        return False

    def _check_for_updates(self) -> bool:
        self._latest_ver = self._get_latest_version()

        return self._compare_versions(
            self._current_ver, self._latest_ver.get("tag_name", "")
        ) == 1

    def _compare_versions(self, current, latest) -> int:
        """
        Compare two version strings.

        Delegates to the shared implementation in ``version_gate``.
        Returns:
        - 1 if latest > current (update available)
        - 0 if latest == current (up to date)
        - -1 if latest < current (current is newer)
        """
        return version_gate.compare_versions(current, latest)

    def _get_latest_version(self, repo_owner="psygreg", repo_name="linuxtoys") -> dict:
        """
        Fetch the latest release info from the GitHub API first, with fallback
        to the public release page. Returns dict with tag_name and body if
        successful, empty dict otherwise.
        """
        # Try GitHub first
        github_url = (
            f"https://api.github.com/repos/{repo_owner}/{repo_name}/releases/latest"
        )
        result = self._fetch_from_api(github_url, "GitHub")

        if result and result.get("tag_name"):
            return result

        # The unauthenticated API is rate-limited (and some networks block it
        # while github.com itself stays reachable). The public release page
        # redirects to the stable tag, so it is enough for the update check.
        result = self._fetch_latest_from_web(repo_owner, repo_name)

        if result and result.get("tag_name"):
            return result

        # If both fail, return empty dict
        return {"tag_name": "", "body": ""}

    def _fetch_latest_from_web(self, repo_owner: str, repo_name: str) -> dict:
        """Resolve the latest stable tag from GitHub's release page redirect."""
        url = f"https://github.com/{repo_owner}/{repo_name}/releases/latest"
        try:
            request = urllib.request.Request(url)
            request.add_header("User-Agent", "LinuxToys-UpdateChecker/1.0")
            request.add_header("Accept", "text/html")
            with urllib.request.urlopen(request, timeout=10) as response:
                final_url = response.geturl()
        except (urllib.error.HTTPError, urllib.error.URLError, OSError) as exc:
            print(f"Release page fetch failed: {exc}")
            return {}

        marker = "/releases/tag/"
        path = urllib.parse.urlsplit(final_url).path
        if marker not in path:
            print(f"Release page did not redirect to a tag: {final_url}")
            return {}
        tag = urllib.parse.unquote(path.split(marker, 1)[1]).strip("/")
        return {"tag_name": tag.lstrip("v"), "body": ""}

    def _fetch_from_api(self, api_url: str, source_name: str) -> dict:
        """
        Fetch release information from the given API URL.
        Returns dict with tag_name and body if successful, None otherwise.
        """
        try:
            request = urllib.request.Request(api_url)
            request.add_header("User-Agent", "LinuxToys-UpdateChecker/1.0")

            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode("utf-8"))
                    return {
                        "tag_name": data.get("tag_name", "").lstrip("v"),
                        "body": data.get("body", ""),
                    }
        except urllib.error.HTTPError as e:
            if e.code == 404:
                print(f"Release not found on {source_name} (404)")
            else:
                print(f"HTTP error from {source_name}: {e.code}")
            return None
        except urllib.error.URLError as e:
            print(f"Connection error to {source_name}: {e.reason}")
            return None
        except json.JSONDecodeError:
            print(f"Invalid JSON response from {source_name}")
            return None
        except Exception as e:
            print(f"Error fetching from {source_name}: {e}")
            return None


def _is_from_ppa() -> bool:
    try:
        return any(
            list(
                filter(
                    lambda f: "linuxtoys" in f,
                    os.listdir("/etc/apt/sources.list.d/"),
                )
            )
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def _is_from_copr() -> bool:
    try:
        return any(
            list(
                filter(
                    lambda f: "linuxtoys" in f,
                    os.listdir("/etc/yum.repos.d/"),
                )
            )
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def _is_from_git(path=".") -> bool:
    try:
        return (
            subprocess.call(
                ["git", "-C", path, "status"],
                stderr=subprocess.STDOUT,
                stdout=open(os.devnull, "w"),
            )
            == 0
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


def _is_from_nix_store(path=".") -> bool:
    """Return whether *path* belongs to a Nix-built installation.

    A flake/profile install lives under ``/nix/store`` and is updated by
    ``nix profile upgrade`` (or a NixOS rebuild), never by install.sh.
    """
    try:
        return os.path.realpath(path).startswith("/nix/store/")
    except OSError:
        return False


def is_from_repository(path=None) -> bool:
    """Return whether the installation is owned by something other than
    LinuxToys' self-updater (PPA, Copr, a git checkout or a Nix install).

    The update dialog and the outdated-version script gate both stay
    inactive on such hosts, because their updates arrive from the system
    package manager, the checkout itself or Nix instead of install.sh.
    """
    if not path:
        path = os.path.dirname(__file__)
    return (
        _is_from_ppa()
        or _is_from_copr()
        or _is_from_nix_store(path)
        or _is_from_git(path)
    )


def get_latest_release_version() -> str | None:
    """Return the latest published LinuxToys release version, or None on failure."""
    helper = UpdateHelper()
    latest = helper._get_latest_version().get("tag_name", "").strip()
    return latest or None


def is_current_version(version: str | None = None) -> tuple[bool, str | None]:
    """Return whether *version* matches the latest published LinuxToys release.

    DEV_MODE bypasses the release guard. If the release lookup fails, fail open so
    bug reporting remains available during network/update-service outages.
    """
    if is_dev_mode_enabled():
        return True, None

    current = (version or __version__).strip()
    latest = get_latest_release_version()
    if not latest:
        return True, None

    helper = UpdateHelper()
    return helper._compare_versions(current, latest) != 1, latest


def recheck_update_available() -> tuple[bool, str]:
    """Re-verify a pending self-update right before the installer runs.

    An update dialog can stay open, and an update prompt can sit in a terminal,
    long enough for another update path — a native package manager, the
    automatic-update service or another app instance — to install the release.
    Running install.sh afterwards targets an already-current installation and
    can collide with the package manager that just finished (the apt/dpkg lock
    guard then waits and fails).

    Returns ``(proceed, latest_tag)``. ``proceed`` is False only when this host
    must not self-update or the release service confirms the running version is
    already the newest published release. A failed release lookup returns True
    so install.sh's own installed-state gate stays the authority instead of a
    network hiccup blocking a legitimate update.
    """
    from ..compat import self_updates_disabled

    if self_updates_disabled() or is_dev_mode_enabled() or is_from_repository():
        return False, ""

    # A release installed since this process cached the running version must
    # also unblock later gate decisions.
    version_gate.invalidate_current_version()
    helper = UpdateHelper()
    latest = helper._get_latest_version().get("tag_name", "").strip()
    if not latest:
        return True, ""

    return helper._compare_versions(helper._current_ver, latest) == 1, latest


INSTALLER_URL = "https://linux.toys/install.sh"


def is_steamos() -> bool:
    """Whether this host is SteamOS (its installer takes the AppImage path)."""
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as os_release:
            for line in os_release:
                if line.startswith("ID="):
                    return line.split("=", 1)[1].strip().strip('"\'') == "steamos"
    except OSError:
        pass
    return False


def build_update_script(mode, library_path=None, marker=None):
    """Build the shell text that installs the latest LinuxToys release.

    Single source shared by the GUI update dialog, the background updater
    and the TUI. ``mode`` selects the run context:

    - ``"terminal"``: interactive VTE run — on non-SteamOS hosts the core
      library is sourced and privileges are pre-authenticated with
      ``sudo_rq`` before the installer runs; SteamOS skips both because
      install.sh uses the user-level AppImage/Gear Lever path there.
      ``marker`` optionally appends a completion-marker touch.
    - ``"background"``: headless run — the same library pre-auth via
      ``askpass``, but the installer is downloaded and sourced in the same
      shell so sudo's cached authorization stays available without a
      controlling TTY (a piped ``bash`` would lose it). Requires
      ``library_path``.
    - ``"tui"``: minimal pipe; the TUI terminal owns user interaction.

    Every generated script carries the shared ``# architectures:`` header so
    the ISA policy accepts it as trusted local code on both supported ISAs,
    and ``set -o pipefail`` so a failed installer download never reports
    success through the pipe.
    """
    curl_pipe = f"curl -fsSL {INSTALLER_URL} | bash"

    if mode == "tui":
        return (
            "#!/usr/bin/env bash\n"
            "# architectures: x86_64, aarch64\n"
            "set -o pipefail\n"
            f"{curl_pipe}\n"
        )

    if is_steamos():
        # install.sh takes the user-level AppImage/Gear Lever update path on
        # SteamOS: no library pre-auth, no native package operations.
        script = (
            "#!/usr/bin/env bash\n"
            "# architectures: x86_64, aarch64\n"
            "set -o pipefail\n"
            f"{curl_pipe}"
        )
        if mode == "terminal" and marker:
            script += f" && touch {marker!r}"
        return script + "\n"

    if mode == "terminal":
        script = (
            "#!/usr/bin/env bash\n"
            "# architectures: x86_64, aarch64\n"
            "set -o pipefail\n"
            'source "$SCRIPT_DIR/libs/linuxtoys.bash"\n'
            "sudo_rq\n"
            "\n"
            f"{curl_pipe}"
        )
        if marker:
            script += f" && touch {marker!r}"
        return script + "\n"

    if mode == "background":
        if not library_path:
            raise ValueError("background update requires library_path")
        library_path = shlex.quote(library_path)
        return (
            "#!/usr/bin/env bash\n"
            "# architectures: x86_64, aarch64\n"
            "set -o pipefail\n"
            f"source {library_path}\n"
            "askpass\n"
            "\n"
            # Keep install.sh in the same shell that ran askpass. In the
            # background updater there is no controlling TTY, so spawning a
            # separate `bash` via a pipe can make sudo's cached authorization
            # unavailable to the installer.
            "_lt_installer=$(mktemp \"${TMPDIR:-/tmp}/linuxtoys-installer.XXXXXX\") || exit 1\n"
            "trap 'rm -f -- \"$_lt_installer\"' EXIT\n"
            f"curl -fsSL {INSTALLER_URL} -o \"$_lt_installer\" || exit 1\n"
            "source \"$_lt_installer\"\n"
        )

    raise ValueError(f"unknown update script mode: {mode!r}")


def run_background_update():
    """Install the latest LinuxToys release without opening the VTE viewer.

    Keep LinuxToys' normal askpass pre-authentication on systems that may need
    native package operations, but bypass it on SteamOS where install.sh uses
    the user-level AppImage/Gear Lever update path. Returns
    (success, error_message).
    """
    env = os.environ.copy()
    env["LINUXTOYS_NONINTERACTIVE"] = "1"

    library_path = None
    if not is_steamos():
        script_dir = os.environ.get("SCRIPT_DIR")
        if not script_dir:
            return False, "SCRIPT_DIR environment variable is not set."

        library_path = os.path.join(script_dir, "libs", "linuxtoys.bash")
        if not os.path.isfile(library_path):
            return False, f"LinuxToys shell library was not found: {library_path}"

    script = build_update_script("background", library_path=library_path)

    script_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix="linuxtoys-background-update-",
            suffix=".sh",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            tmp.write(script)
            script_path = tmp.name

        os.chmod(script_path, 0o700)

        result = subprocess.run(
            [
                "script",
                "-qefc",
                f"bash {shlex.quote(script_path)}",
                "/dev/null",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        if result.returncode == 0:
            return True, ""

        if result.returncode == 100:
            return False, "Update authentication was cancelled."

        error = (result.stderr or result.stdout or "").strip()
        if not error:
            error = f"Background updater exited with status {result.returncode}."
        return False, error

    except Exception as exc:
        return False, str(exc)
    finally:
        if script_path:
            try:
                os.remove(script_path)
            except OSError:
                pass
