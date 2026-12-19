import sys
import time
import traceback
import json
from io import StringIO
from pathlib import Path
import ipaddress
import os
import re
import socket
import unicodedata
from ..updater.update_helper import get_current_version
from ..lang_utils import _
from ..compat import TRANSMAP_PATH
from ..atomic_io import atomic_write_json
from . import reported_logs
 
_REPORT_URL = "https://bug.linux.toys"

# Keep the issue payload inside the antenna server's limits. Every report
# context ends with the recent-script history, which can exceed the server's
# original context budget on hosts with long CPU/GPU names or many runs; the
# server then rejected the whole report with a 422 before this was normalized.
# The current server accepts complete contexts above the old 500 character cap
# (its 2,000-character limit leaves headroom over this client budget), so keep
# one that fits the system details plus a full ten-script history.
MAX_TITLE_LENGTH = 200
MAX_CONTEXT_LENGTH = 1000


class EmptyReportError(Exception):
    """The server found no log text it could file, so nothing was submitted."""


_CACHE_DIR = Path.home() / ".cache" / "linuxtoys" / "antenna"
_SECRET_CACHE = _CACHE_DIR / "bootstrap.json"
_HISTORY_FILE = _CACHE_DIR / "history.json"
 
# --- System Info Helpers ---
def _get_os_info() -> dict:
    """Extract OS identifier and version from /etc/os-release."""
    os_info = {"id": "unknown", "version": ""}
    try:
        with open("/etc/os-release", "r") as f:
            for line in f:
                if line.startswith("ID="):
                    os_info["id"] = line.split("=", 1)[1].strip().strip('"')
                elif line.startswith("VERSION="):
                    os_info["version"] = line.split("=", 1)[1].strip().strip('"')
    except Exception:
        pass
    return os_info

def _get_wsl_info() -> str | None:
    """Return the WSL version when running under Windows Subsystem for Linux."""
    try:
        osrelease = Path("/proc/sys/kernel/osrelease").read_text(
            encoding="utf-8"
        ).strip().lower()

        if "microsoft" not in osrelease:
            return None

        # WSL2 uses Microsoft's Linux kernel.
        if "microsoft-standard" in osrelease or "wsl2" in osrelease:
            return "WSL2"

        return "WSL1"
    except OSError:
        return None

def _get_cpu_model() -> str:
    """Return the host CPU model name."""
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()

                # Useful fallback for some ARM systems.
                if line.startswith("Processor"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass

    return "unknown"

def _get_ram_info() -> str:
    """Return the total system RAM, e.g. '15.7 GiB'."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    # Kernel reports KiB; one decimal keeps the measured
                    # value exact without rounding games.
                    fields = line.split()
                    return f"{int(fields[1]) / 1024 / 1024:.1f} GiB"
    except (OSError, ValueError, IndexError):
        pass

    return "unknown"

def _get_gpu_info() -> dict:
    """Detect PCI display devices and return their human-readable names."""
    import subprocess

    devices = []
    has_nvidia = False

    for device in Path("/sys/bus/pci/devices").glob("*"):
        try:
            device_class = int(
                (device / "class").read_text(encoding="utf-8").strip(),
                16,
            )
        except (OSError, ValueError):
            continue

        # VGA, 3D and other display controllers.
        if device_class >> 16 != 0x03:
            continue

        try:
            vendor = int(
                (device / "vendor").read_text(encoding="utf-8").strip(),
                16,
            )
        except (OSError, ValueError):
            vendor = None

        if vendor == 0x10DE:
            has_nvidia = True

        gpu_name = ""

        # Prefer lspci because it resolves PCI IDs to useful product names.
        try:
            result = subprocess.run(
                ["lspci", "-s", device.name],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )

            output = result.stdout.strip()

            if output:
                # Example:
                # 03:00.0 VGA compatible controller: Intel Corporation ...
                if ": " in output:
                    gpu_name = output.split(": ", 1)[1]

                    # Remove the controller class prefix.
                    if ": " in gpu_name:
                        gpu_name = gpu_name.split(": ", 1)[1]

        except (OSError, subprocess.SubprocessError):
            pass

        # Fall back to raw PCI IDs if lspci is unavailable.
        if not gpu_name:
            try:
                device_id = int(
                    (device / "device").read_text(encoding="utf-8").strip(),
                    16,
                )
            except (OSError, ValueError):
                device_id = None

            if vendor is not None and device_id is not None:
                gpu_name = f"PCI {vendor:04x}:{device_id:04x}"
            else:
                gpu_name = device.name

        devices.append(gpu_name)

    return {
        "has_nvidia": has_nvidia,
        "has_multiple_gpus": len(devices) >= 2,
        "gpu_count": len(devices),
        "devices": devices,
    }


def _get_init_system_info() -> str:
    """Detect and return the init system being used.
    
    Detection order:
    1. Check if systemd (via is_systemd())
    2. Check ps 1 for runit or openrc
    3. Check if /sbin/init is a symlink (readlink succeeds) vs regular file
    4. If /sbin/init is not a symlink or readlink fails, assume sysvinit
    
    Returns:
        str: Init system name ('systemd', 'sysvinit', 'runit', 'openrc', or 'unknown')
    """
    import os
    import subprocess
    
    # Check for systemd using existing compat detection
    try:
        from .. import compat
        if compat.is_systemd():
            return "systemd"
    except Exception:
        pass
    
    # Check ps 1 for other init systems
    try:
        result = subprocess.run(
            ["ps", "-p", "1", "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=5
        )
        init_process = result.stdout.strip().lower()
        
        if "runit" in init_process:
            return "runit"
        if "openrc" in init_process:
            return "openrc"
    except Exception:
        pass
    
    # Check /sbin/init symlink to determine init system
    try:
        if os.path.islink("/sbin/init"):
            # It's a symlink, check where it points
            target = os.readlink("/sbin/init").lower()
            if "openrc" in target:
                return "openrc"
            if "runit" in target:
                return "runit"
        # If /sbin/init exists and is NOT a symlink, it's likely sysvinit
        if os.path.exists("/sbin/init"):
            return "sysvinit"
    except Exception:
        pass
    
    return "unknown"


def _get_desktop_info() -> dict:
    """Detect the current desktop environment and window manager/compositor."""
    import os
    import subprocess

    desktop = ""
    wm = ""

    # Standard desktop/session variables.
    desktop = (
        os.environ.get("XDG_CURRENT_DESKTOP")
        or os.environ.get("XDG_SESSION_DESKTOP")
        or os.environ.get("DESKTOP_SESSION")
        or ""
    ).strip()

    # Normalize common multi-component values such as:
    # XDG_CURRENT_DESKTOP=KDE
    # XDG_CURRENT_DESKTOP=GNOME
    # XDG_CURRENT_DESKTOP=Unity:Unity7
    if desktop:
        desktop = desktop.replace(":", "/")

    # Detect common window managers/compositors from running processes.
    known_wms = (
        ("kwin_wayland", "KWin (Wayland)"),
        ("kwin_x11", "KWin (X11)"),
        ("gnome-shell", "Mutter"),
        ("mutter", "Mutter"),
        ("sway", "Sway"),
        ("hyprland", "Hyprland"),
        ("Hyprland", "Hyprland"),
        ("weston", "Weston"),
        ("xfwm4", "Xfwm4"),
        ("openbox", "Openbox"),
        ("i3", "i3"),
        ("bspwm", "bspwm"),
        ("awesome", "Awesome"),
        ("marco", "Marco"),
        ("cinnamon", "Muffin"),
        ("muffin", "Muffin"),
    )

    try:
        result = subprocess.run(
            ["ps", "-eo", "comm="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )

        processes = {
            process.strip()
            for process in result.stdout.splitlines()
            if process.strip()
        }

        for process, display_name in known_wms:
            if process in processes:
                wm = display_name
                break

    except (OSError, subprocess.SubprocessError):
        pass

    return {
        "desktop": desktop or "unknown",
        "wm": wm or "unknown",
    }


def _get_interface_mode() -> str:
    """Report which interface the app was running when the report was made.

    Some issues only reproduce in one interface, so reports carry this label.
    Interfaces are resolved from loaded modules because launch flows blur the
    environment: the CLI starts the TUI in-process and the MCP server reuses
    TUI helper modules, so environment variables alone cannot tell them apart.

    Checks are ordered so the more specific match wins:

    - ``app.tui.main`` loads only when the Textual interface is running.
    - ``app.window`` loads only when the GTK interface runs (app.main skips it
      in CLI mode).
    - ``LINUXTOYS_MCP=1`` marks the headless MCP agent server.
    - ``EASY_CLI``/``UPD_SERVICE`` mark the terminal interfaces (the TUI is
      matched above first, as its launcher sets EASY_CLI too).
    """
    import os

    if "app.tui.main" in sys.modules:
        return "TUI"

    if "app.window" in sys.modules:
        return "GUI"

    if os.environ.get("LINUXTOYS_MCP") == "1":
        return "MCP server"

    if os.environ.get("EASY_CLI") == "1" or os.environ.get("UPD_SERVICE") == "1":
        return "CLI"

    return "unknown"


def get_system_context() -> str:
    """Build the system info context for bug reports, one fact per line."""
    os_info = _get_os_info()
    wsl_info = _get_wsl_info()
    cpu_model = _get_cpu_model()
    ram_info = _get_ram_info()
    gpu_info = _get_gpu_info()
    init_system = _get_init_system_info()
    desktop_info = _get_desktop_info()

    context_parts = [f"OS: {os_info['id']}"]

    if os_info["version"]:
        context_parts[-1] += f" {os_info['version']}"

    if wsl_info:
        context_parts.append(f"Environment: {wsl_info}")

    context_parts.append(f"linuxtoys {get_current_version()}")
    context_parts.append(f"Interface: {_get_interface_mode()}")

    if init_system and init_system != "unknown":
        context_parts.append(f"Init: {init_system}")

    if cpu_model != "unknown":
        context_parts.append(f"CPU: {cpu_model}")

    if ram_info != "unknown":
        context_parts.append(f"RAM: {ram_info}")

    for index, gpu in enumerate(gpu_info["devices"], start=1):
        if gpu_info["gpu_count"] == 1:
            context_parts.append(f"GPU: {gpu}")
        else:
            context_parts.append(f"GPU {index}: {gpu}")
    
    if desktop_info["desktop"] != "unknown":
        context_parts.append(f"Desktop: {desktop_info['desktop']}")
        if desktop_info["wm"] != "unknown":
            context_parts.append(f"Compositor: {desktop_info['wm']}")
    elif desktop_info["wm"] != "unknown":
        context_parts.append(f"WM: {desktop_info['wm']}")

    return "\n".join(context_parts)

# --- Script History Management ---
def _load_history() -> list:
    """Load script execution history from file."""
    if not _HISTORY_FILE.exists():
        return []
    try:
        with open(_HISTORY_FILE, "r") as f:
            data = json.load(f)
        return data.get("history", [])
    except Exception:
        return []
 
def _save_history(history: list) -> None:
    """Save script execution history to file."""
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _HISTORY_FILE.parent.chmod(0o700)
        atomic_write_json(_HISTORY_FILE, {"history": history}, mode=0o600)
    except Exception:
        pass  # Fail silently to avoid breaking bug reports
 
def add_script_to_history(script_name: str) -> None:
    """Add a script execution to history (keep last 10)."""
    try:
        history = _load_history()
        history.append({
            "name": script_name,
            "timestamp": time.time()
        })
        history = history[-10:]
        _save_history(history)
    except Exception:
        pass  # Fail silently
 
def get_history_context() -> str:
    """Get formatted script execution history for bug reports."""
    try:
        history = _load_history()
        if not history:
            return ""
        
        # Format as "Script1, Script2, ..." (last first)
        script_names = [h.get("name", "unknown") for h in reversed(history)]
        return "Recent scripts: " + " → ".join(script_names[:10])
    except Exception:
        return ""


def _get_last_n_lines(text: str, n: int = 20) -> str:
    """Extract the last n lines from a text block."""
    lines = text.strip().split("\n")
    if len(lines) <= n:
        return text
    return "\n".join(lines[-n:])


def _get_transmap_content() -> str:
    """Load and format transmap file content for the report."""
    transmap_path = TRANSMAP_PATH
    try:
        if not Path(transmap_path).exists():
            return ""
        with open(transmap_path, "r") as f:
            content = f.read().strip()
        if not content:
            return ""
        return f"=== TRANSMAP (Operations Log) ===\n{content}\n"
    except Exception:
        return ""


def _get_last_registry_entries(n: int = 2) -> str:
    """Extract the last n script entries from the registry file."""
    registry_path = Path.home() / ".cache" / "linuxtoys" / "registry"
    try:
        if not registry_path.exists():
            return ""
        
        with open(registry_path, "r") as f:
            content = f.read()
        
        if not content.strip():
            return ""
        
        # Split by "---\n" to get individual entries
        entries = content.split("---\n")
        # Reverse and take the last n non-empty entries
        entries = [e.strip() for e in entries if e.strip()]
        entries = entries[-n:]
        
        if not entries:
            return ""
        
        formatted = "=== RECENT REGISTRY (Last Script Executions) ===\n"
        formatted += "\n---\n".join(entries)
        formatted += "\n"
        return formatted
    except Exception:
        return ""
class LogCapture:
    """Tees stdout/stderr into an in-memory buffer AND the real terminal."""
    def __init__(self):
        self._buffer = StringIO()
        self._stdout = sys.stdout
        self._stderr = sys.stderr
 
    def start(self):
        sys.stdout = self
        sys.stderr = self
 
    def stop(self):
        sys.stdout = self._stdout
        sys.stderr = self._stderr
 
    def write(self, msg: str):
        self._buffer.write(msg)
        self._stdout.write(msg)
 
    def flush(self):
        self._stdout.flush()
 
    def get_logs(self) -> str:
        return self._buffer.getvalue()

log_capture = LogCapture()
_antenna_initialized = False
 
# --- Token management ---
def _strip_control_characters(value: str) -> str:
    """Preserve printable Unicode while removing Cc/Cs/Cf format characters."""
    return "".join(
        char for char in unicodedata.normalize("NFC", value)
        if char in "\n\r\t"
        or unicodedata.category(char) not in {"Cc", "Cs", "Cf"}
    )


# Common credential shapes are removed from every uploaded field. The server
# repeats this redaction, but doing it here keeps secrets off the wire.
_PEM_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL | re.IGNORECASE,
)
_BEARER_TOKEN = re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9._~+/=-]{12,})")
_BASIC_AUTH = re.compile(r"(?i)(\bBasic\s+)([A-Za-z0-9+/=]{8,})")
_URL_USERINFO = re.compile(r"(https?://)[^\s/@:]+:[^\s/@]+@")
_QUOTED_SECRET = re.compile(
    r"""(?i)(["'][\w.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|authorization|authentication)[\w.-]*["']\s*:\s*)(["'])(.*?)\2"""
)
_SECRET_KEY_QUOTED_VALUE = re.compile(
    r"""(?i)([\w.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|authorization|authentication)[\w.-]*\s*[:=]\s*)(["'])(.*?)\2"""
)
_SECRET_KEY_VALUE = re.compile(
    r"""(?i)(["']?[\w.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|authorization|authentication)[\w.-]*["']?\s*[:=]\s*["']?)(?!Bearer\s|Basic\s)([^"'\s,;}]+)"""
)
_CLI_QUOTED_SECRET = re.compile(
    r"""(?i)((?:^|\s)--(?:password|passwd|token|secret|api-key|apikey|auth)(?:\s+|=))(["'])(.*?)\2"""
)
_CLI_SECRET = re.compile(
    r"(?i)((?:^|\s)--(?:password|passwd|token|secret|api-key|apikey|auth)(?:\s+|=))(\S+)"
)
_BARE_SECRET = re.compile(
    r"""(?ix)
    \b(?:
        gh[pousr]_[A-Za-z0-9]{20,}
        | github_pat_[A-Za-z0-9_]{20,}
        | AKIA[0-9A-Z]{16}
        | ASIA[0-9A-Z]{16}
        | sk-[A-Za-z0-9]{20,}
        | xox[baprs]-[A-Za-z0-9-]{10,}
    )\b
    | \beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b
    """
)
_IPV4_CANDIDATE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6_CANDIDATE = re.compile(
    r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![0-9a-f:])"
)
_HOSTNAME_SKIP = {
    "localhost",
    "arch",
    "bazzite",
    "debian",
    "ubuntu",
    "fedora",
    "linux",
    "host",
}
MAX_DESCRIPTION_LENGTH = 3_000
MAX_FEATURE_LENGTH = 100


def _redact_sensitive(value: str) -> str:
    value = _PEM_BLOCK.sub("[REDACTED]", value)
    value = _BEARER_TOKEN.sub(lambda match: f"{match.group(1)}[REDACTED]", value)
    value = _BASIC_AUTH.sub(lambda match: f"{match.group(1)}[REDACTED]", value)
    value = _URL_USERINFO.sub(r"\1[REDACTED]@", value)
    value = _QUOTED_SECRET.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]{match.group(2)}",
        value,
    )
    value = _SECRET_KEY_QUOTED_VALUE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]{match.group(2)}",
        value,
    )
    value = _SECRET_KEY_VALUE.sub(
        lambda match: f"{match.group(1)}[REDACTED]", value
    )
    value = _CLI_QUOTED_SECRET.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]{match.group(2)}",
        value,
    )
    value = _CLI_SECRET.sub(lambda match: f"{match.group(1)}[REDACTED]", value)
    return _BARE_SECRET.sub("[REDACTED]", value)


def _replace_ip(match: re.Match) -> str:
    candidate = match.group(0)
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return candidate
    return "<ip>"


def _scrub_personal_data(value: str) -> str:
    try:
        home = str(Path.home())
    except Exception:
        home = ""
    if home and home != "/":
        value = value.replace(home, "~")

    try:
        hostname = socket.gethostname().strip()
    except Exception:
        hostname = ""
    hostname_key = hostname.casefold()
    try:
        os_id = str(_get_os_info().get("id", "")).casefold()
    except Exception:
        os_id = ""
    if (
        len(hostname) >= 4
        and hostname_key not in _HOSTNAME_SKIP
        and not (os_id and hostname_key in {os_id, f"{os_id}-linux"})
    ):
        value = re.sub(
            rf"(?<![\w.-]){re.escape(hostname)}(?![\w.-])",
            "<hostname>",
            value,
            flags=re.IGNORECASE,
        )

    value = _IPV4_CANDIDATE.sub(_replace_ip, value)
    return _IPV6_CANDIDATE.sub(_replace_ip, value)


def _sanitize_upload_text(value: str) -> str:
    """Strip controls, scrub local identifiers, then redact credentials."""
    return _redact_sensitive(
        _scrub_personal_data(_strip_control_characters(str(value)))
    )


def _fit_description(description: str) -> str:
    if len(description) <= MAX_DESCRIPTION_LENGTH:
        return description
    return description[: MAX_DESCRIPTION_LENGTH - 1].rstrip() + "\u2026"


_jwt_token: str | None = None
_jwt_expires_at: float = 0
_app_token: str | None = None


def _load_secret_cache() -> dict:
    if not _SECRET_CACHE.exists():
        return {}
    try:
        with open(_SECRET_CACHE, "r") as cache_file:
            data = json.load(cache_file)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_secret_cache(data: dict) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _CACHE_DIR.chmod(0o700)
        atomic_write_json(_SECRET_CACHE, data, mode=0o600)
    except Exception as exc:
        print(
            f"[IssueReporter] Warning: Could not cache bootstrap token: {exc}",
            file=sys.stderr,
        )


def _get_install_id() -> str:
    """Return a stable random installation ID, creating it once."""
    data = _load_secret_cache()
    install_id = data.get("install_id")
    if isinstance(install_id, str) and re.fullmatch(r"[a-f0-9]{64}", install_id):
        return install_id

    install_id = os.urandom(32).hex()
    data["install_id"] = install_id
    data.pop("machine_id_obf", None)
    data.pop("creation_day", None)
    _save_secret_cache(data)
    return install_id


def _get_cached_app_token() -> str | None:
    """Load the app token from cache while its server-issued lifetime lasts."""
    data = _load_secret_cache()
    token = data.get("token")
    if not isinstance(token, str) or not token:
        return None

    expires_at = data.get("expires_at")
    if isinstance(expires_at, (int, float)):
        return token if time.time() < float(expires_at) else None

    # Legacy cache entry: the old client only stored a timestamp.
    timestamp = data.get("timestamp", 0)
    if isinstance(timestamp, (int, float)) and time.time() - timestamp <= 604800:
        return token
    return None


def _cache_app_token(token: str, expires_in: int | None = None) -> None:
    data = _load_secret_cache()
    try:
        ttl = int(expires_in) if expires_in else 604800
    except (TypeError, ValueError):
        ttl = 604800
    data["token"] = token
    data["expires_at"] = time.time() + max(60, ttl - 60)
    data.pop("timestamp", None)
    _save_secret_cache(data)


def _clear_cached_app_token() -> None:
    data = _load_secret_cache()
    for key in ("token", "expires_at", "timestamp"):
        data.pop(key, None)
    _save_secret_cache(data)


def _bootstrap_app_token() -> str:
    """Fetch an expiring app token bound to this installation ID."""
    import requests
    from requests.exceptions import ConnectionError, Timeout

    cached = _get_cached_app_token()
    if cached:
        return cached

    install_id = _get_install_id()
    try:
        resp = requests.post(
            f"{_REPORT_URL}/bootstrap",
            json={"install_id": install_id},
            timeout=10,
            allow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
        token = data["app_token"]
        _cache_app_token(token, data.get("expires_in"))
        return token
    except ConnectionError:
        print("[IssueReporter] Bootstrap failed: No internet connection", file=sys.stderr)
        raise
    except Timeout:
        print("[IssueReporter] Bootstrap failed: Connection timeout", file=sys.stderr)
        raise
    except requests.exceptions.HTTPError as e:
        print(f"[IssueReporter] Bootstrap failed: Server error ({e.response.status_code})", file=sys.stderr)
        raise
    except Exception as e:
        print(f"[IssueReporter] Bootstrap failed: {e}", file=sys.stderr)
        raise


def _authenticate() -> tuple[str, float]:
    import requests
    from requests.exceptions import ConnectionError, Timeout

    global _app_token

    try:
        for attempt in range(2):
            if _app_token is None:
                _app_token = _bootstrap_app_token()

            resp = requests.post(
                f"{_REPORT_URL}/auth",
                headers={"X-App-Token": _app_token},
                timeout=10,
                allow_redirects=False,
            )
            if resp.status_code in (401, 403) and attempt == 0:
                # The server may have expired or revoked the app token.
                _app_token = None
                _clear_cached_app_token()
                continue

            resp.raise_for_status()
            data = resp.json()
            expires_in = float(data.get("expires_in", 1800))
            expires_at = time.time() + max(60, expires_in - 60)
            return data["token"], expires_at

        raise RuntimeError("Authentication token refresh failed")
    except ConnectionError:
        print("[IssueReporter] Authentication failed: No internet connection", file=sys.stderr)
        raise
    except Timeout:
        print("[IssueReporter] Authentication failed: Connection timeout", file=sys.stderr)
        raise
    except requests.exceptions.HTTPError as e:
        print(f"[IssueReporter] Authentication failed: Server error ({e.response.status_code})", file=sys.stderr)
        raise


def _get_token() -> str:
    global _jwt_token, _jwt_expires_at
    if _jwt_token is None or time.time() >= _jwt_expires_at:
        _jwt_token, _jwt_expires_at = _authenticate()
        # Token is in memory only — cleared on process exit
    return _jwt_token
 
# --- Initialization ---
def _initialize_antenna() -> None:
    """Initialize antenna logging and exception hooks."""
    global _antenna_initialized
    if _antenna_initialized:
        return
    
    log_capture.start()
    sys.excepthook = _exception_hook
    _antenna_initialized = True
 
# --- Issue submission ---
def _rejected_for_logs(response) -> bool:
    """True when the server's 422 names the logs field, the only way it refuses an empty report."""
    try:
        detail = response.json().get("detail", [])
    except (ValueError, AttributeError):
        return False
    if not isinstance(detail, list):
        return False
    return any(
        isinstance(item, dict)
        and isinstance(item.get("loc"), (list, tuple))
        and "logs" in item["loc"]
        for item in detail
    )


def _validation_error_fields(response) -> list[str]:
    """Return the request fields named by a FastAPI/Pydantic 422 response."""
    try:
        detail = response.json().get("detail", [])
    except (ValueError, AttributeError):
        return []
    if not isinstance(detail, list):
        return []
    fields = []
    for item in detail:
        if not isinstance(item, dict):
            continue
        loc = item.get("loc")
        if not isinstance(loc, (list, tuple)):
            continue
        names = [str(part) for part in loc if part not in ("body", "query", "path")]
        if names:
            fields.append(".".join(names))
    return fields


def _fit_history_tail(history: str, limit: int) -> str:
    """Keep the newest whole script names that fit in *limit* characters."""
    prefix = "Recent scripts: "
    if limit <= len(prefix) + 1 or not history.startswith(prefix):
        return ""

    names = history.removeprefix(prefix).split(" \u2192 ")
    kept: list[str] = []
    for name in names:
        candidate = prefix + " \u2192 ".join(kept + [name])
        # Reserve one character for the truncation marker.
        if len(candidate) + 1 > limit:
            break
        kept.append(name)

    if not kept:
        return ""
    return prefix + " \u2192 ".join(kept) + "\u2026"


def _fit_context(context: str, limit: int = MAX_CONTEXT_LENGTH) -> str:
    """Trim a report context to the server budget without losing its head.

    Context facts are one per line and the most expendable line (the
    recent-script history) is appended last. When the earlier lines fit, the
    history is shortened to the remaining space rather than discarded: even a
    partial list identifies the most recent scripts, which is often the only
    clue to which feature produced the report. Otherwise whole trailing lines
    are dropped, and a single oversized line is hard-truncated as a last
    resort.
    """
    text = context.strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text

    head, separator, tail = text.rpartition("\n")
    if separator and tail.startswith("Recent scripts: "):
        clipped = _fit_history_tail(
            tail, limit - len(head) - len(separator)
        )
        if clipped:
            return f"{head}{separator}{clipped}"

    while len(text) > limit:
        separator = text.rfind("\n")
        if separator <= 0:
            break
        text = text[:separator].rstrip()
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "\u2026"
    return text


def _compose_report_context(
    context: str,
    extras: list[str] | None = None,
    history: str = "",
    limit: int = MAX_CONTEXT_LENGTH,
) -> str:
    """Compose a report context as lines, ending with the script history.

    Routing metadata in *extras* is kept ahead of the history so the context
    trimmer shortens the expendable history before it can drop an application
    identity.
    """
    context = context.strip()
    extras_text = "\n".join(
        extra.strip() for extra in (extras or []) if extra.strip()
    )
    history = history.strip()
    if history and context.endswith(history):
        context = context[:-len(history)].rstrip()

    if extras_text:
        context = _fit_context(
            context, max(0, limit - len(extras_text) - 1)
        ).rstrip()

    parts = [context, extras_text, history]
    return _fit_context(
        "\n".join(part for part in parts if part), limit
    )


def _fit_title(title: str, limit: int = MAX_TITLE_LENGTH) -> str:
    title = title.strip()
    if len(title) <= limit:
        return title
    return title[: max(0, limit - 1)].rstrip() + "\u2026"


def _fit_appstream_history(
    current_logs: str,
    history: str,
    *,
    max_lines: int = 480,
    max_bytes: int = 54_000,
) -> str:
    """Keep the current run's log intact and fit history below it.

    The antenna server trims an oversized report from the front (56,000 bytes
    of a 65,536-character issue body), so history must never push the current
    run's output out of the payload. Keep the newest history blocks and mark
    the cut when the budget is exhausted.
    """
    current_lines = len(current_logs.splitlines())
    current_bytes = len(current_logs.encode("utf-8"))
    line_budget = max(0, max_lines - current_lines)
    byte_budget = max(0, max_bytes - current_bytes)
    if not line_budget or not byte_budget:
        return ""

    kept = []
    used = 0
    lines = history.splitlines()
    for line in lines:
        line_bytes = len(line.encode("utf-8")) + 1
        if len(kept) >= line_budget or used + line_bytes > byte_budget:
            break
        kept.append(line)
        used += line_bytes
    if not kept:
        return ""
    if len(kept) < len(lines):
        kept.append("... (older AppStream job history truncated) ...")
    return "\n".join(kept)


def submit_issue(
    title: str,
    logs: str = "",
    description: str = "",
    context: str = "",
    is_footer_triggered: bool = False,
    related_app: str | None = None,
    feature: str | None = None,
) -> dict | None:
    """Submit a GitHub issue. Logs default to current captured output (last 20 lines).

    Raises EmptyReportError when the server has no report text left to file.

    Args:
        title: Issue title
        logs: Issue logs (defaults to captured output)
        description: User-written report text, rendered outside the log block
        context: System context
        is_footer_triggered: If True, include recent registry entries (for manual reports from footer)
        feature: Stable script/feature identity. When set, an identical
            already-reported current-run log for that feature is blocked and
            reported back as ``{"duplicate": True, ...}``.
    """
    import requests
    from requests.exceptions import ConnectionError, Timeout

    # Reject reports from outdated releases. Development builds bypass this
    # guard, and version-check failures fail open so reporting still works if
    # the release service is temporarily unavailable.
    from ..updater.update_helper import is_current_version

    current_version = get_current_version()
    is_current, latest_version = is_current_version(current_version)
    if not is_current:
        from ..gtk_common import Gtk
        from ..gtk_dialogs import run_message_dialog
        outdated_message = (
            _("bug_report_outdated_message")
            .replace("${current}", current_version)
            .replace("${latest}", latest_version)
        )

        run_message_dialog(
            None,
            title=_("bug_report_outdated_title"),
            secondary_text=outdated_message,
            message_type=Gtk.MessageType.ERROR,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )
        return None

    _initialize_antenna()

    description = _fit_description(
        _sanitize_upload_text(description).strip()
    )

    # Track if logs were explicitly provided (vs captured from stdout)
    logs_explicitly_provided = bool(logs)
    
    if not logs:
        logs = log_capture.get_logs()
    
    # If logs are empty even after getting from log_capture, treat as footer-triggered
    # to include recent registry entries (matches behavior of main menu reports)
    if not logs.strip():
        is_footer_triggered = True
    
    # Only truncate if logs came from log capture (not explicitly provided)
    # This preserves pre-formatted data like registry information or terminal dumps
    if not logs_explicitly_provided:
        logs = _get_last_n_lines(logs, n=20)
    
    # Append transmap content if available
    transmap_content = _get_transmap_content()
    if transmap_content:
        logs = logs + "\n" + transmap_content
    
    # Apply line limit after all content is assembled if it came from log_capture
    # This ensures transmap is never truncated
    if not logs_explicitly_provided and transmap_content:
        # Only apply additional truncation if we have a lot of lines from log_capture + transmap
        total_lines = len(logs.split("\n"))
        if total_lines > 50:
            # Truncate terminal lines but preserve transmap
            lines_list = logs.split("\n")
            transmap_start = next((i for i, l in enumerate(lines_list) if "=== TRANSMAP" in l), len(lines_list))
            # Keep terminal output trimmed, but preserve all transmap content
            if transmap_start > 0:
                terminal_lines = lines_list[:transmap_start]
                terminal_lines = terminal_lines[-15:]  # Keep last 15 lines of terminal output
                transmap_lines = lines_list[transmap_start:]
                logs = "\n".join(terminal_lines + transmap_lines)
    
    # Append recent registry entries only if footer-triggered (useful for manual reports from footer link)
    if is_footer_triggered:
        registry_content = _get_last_registry_entries(n=2)
        if registry_content:
            logs = logs + "\n" + registry_content

    # Background AppStream installs run without any terminal; their per-job
    # transcripts are the only output a report can carry for them. Keep the
    # current run's terminal output first and append the older job transcripts
    # as history below it, so the current failure is not mistaken for part of
    # the last historical job block.
    try:
        from ..appstream_logs import appstream_log_context

        appstream_logs = appstream_log_context()
    except Exception:
        appstream_logs = ""
    if appstream_logs:
        appstream_logs = _fit_appstream_history(logs, appstream_logs)
        if appstream_logs:
            logs = logs + "\n\n" + appstream_logs

    validated_app = None
    if related_app:
        try:
            from .. import official_index

            if official_index.is_verified_name(related_app):
                validated_app = related_app
        except Exception:
            pass
    context_extra = []
    if validated_app:
        context_extra.append(
            "Official application: "
            + _strip_control_characters(str(validated_app))[:MAX_FEATURE_LENGTH]
        )

    # Scrub local identifiers and credentials from every uploaded field. The
    # server repeats the credential redaction as defense in depth.
    logs    = _sanitize_upload_text(logs)
    title   = _fit_title(_sanitize_upload_text(title))
    if not title:
        title = "Bug Report from LinuxToys"

    # One fact per line, with the recent-script history always last. Routing
    # metadata sits ahead of the history so the context trimmer shortens the
    # expendable history before it can drop the application identity.
    context = _compose_report_context(
        _sanitize_upload_text(context),
        context_extra,
        _sanitize_upload_text(get_history_context()),
    )

    # A description-only report is valid; never submit one with neither text.
    if not logs.strip() and not description:
        return None

    # Block an identical current-run log this feature already reported. The
    # fingerprint ignores appended history and the store resets whenever the
    # application version changes, so an update makes old reports applicable
    # again.
    dedupe_feature = feature or related_app
    # Manual reports carry their prose in a separate field; include it in the
    # fingerprint so two descriptions of the same issue are still recognised.
    dedupe_logs = "\n".join(
        part for part in (description, logs) if part
    )
    try:
        duplicate = reported_logs.find_duplicate(
            current_version, dedupe_feature, dedupe_logs
        )
    except Exception:
        duplicate = None
    if duplicate is not None:
        issue_number = duplicate.get("issue_number", "unknown")
        print(
            "[IssueReporter] Duplicate report suppressed for "
            f"{dedupe_feature}: issue #{issue_number}",
            file=sys.stderr,
        )
        return {
            "duplicate": True,
            "feature": dedupe_feature,
            "issue_number": duplicate.get("issue_number"),
            "issue_url": duplicate.get("issue_url"),
        }
 
    try:
        resp = requests.post(
            f"{_REPORT_URL}/report-issue",
            headers={
                "Authorization": f"Bearer {_get_token()}",
                "Content-Type": "application/json",
            },
            json={
                "title": title,
                "description": description,
                "logs": logs,
                "context": context,
                "feature": _strip_control_characters(
                    str(dedupe_feature or "")
                )[:MAX_FEATURE_LENGTH],
            },
            timeout=10,
            allow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
        print(f"[IssueReporter] Issue #{data['issue_number']} filed: {data['issue_url']}")
        try:
            reported_logs.remember_report(
                current_version, dedupe_feature, dedupe_logs, data
            )
        except Exception:
            pass
        return data
    except ConnectionError:
        print("[IssueReporter] Could not file issue: No internet connection", file=sys.stderr)
        raise
    except Timeout:
        print("[IssueReporter] Could not file issue: Connection timeout", file=sys.stderr)
        raise
    except requests.exceptions.HTTPError as e:
        response = e.response
        if response is not None and response.status_code == 422 and _rejected_for_logs(response):
            print("[IssueReporter] Report rejected: no readable log lines", file=sys.stderr)
            raise EmptyReportError() from e
        fields = _validation_error_fields(response) if response is not None else []
        detail = f" [fields: {', '.join(fields)}]" if fields else ""
        status = response.status_code if response is not None else "unknown"
        print(
            f"[IssueReporter] Could not file issue: Server error ({status}){detail}",
            file=sys.stderr,
        )
        raise
    except Exception as e:
        print(f"[IssueReporter] Could not file issue: {e}", file=sys.stderr)
        raise
 
# --- Auto-submit on unhandled exceptions ---
def _exception_hook(exc_type, exc_value, exc_tb):
    tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    print(tb_str)

    # Crash uploads are opt-in through the existing settings checkbox. Never
    # send captured output unless the user enabled automatic error reports.
    try:
        from ..lang_utils import get_automatic_error_reports

        auto_reports_enabled = get_automatic_error_reports()
    except Exception:
        auto_reports_enabled = False

    if not auto_reports_enabled:
        print(
            "[IssueReporter] Automatic error reporting is disabled; "
            "crash details were not uploaded.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Unhandled exceptions bypass the manual-report dialogs, so assemble the
    # standard report shape here as well: crash output goes into logs and the
    # system context (including the interface label) into context. Keep the
    # exception message out of the title because it often contains local paths
    # or URLs; submit_issue scrubs the traceback itself.
    try:
        system_context = get_system_context()
    except Exception:
        system_context = ""  # Crash-path safety: context gathering must never raise.

    try:
        submit_issue(
            title=f"Unhandled Exception: {exc_type.__name__}",
            logs=tb_str,
            context=system_context,
        )
    except Exception:
        pass  # Silently fail to avoid infinite recursion
    sys.exit(1)
