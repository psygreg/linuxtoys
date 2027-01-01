"""Persistent AppStream catalog cache for LinuxToys.

The cache builder is deliberately UI-agnostic.  It loads the distribution's
AppStream pool through libappstream, normalizes the useful application metadata
into JSON, checkpoints partial work, and atomically publishes a completed
catalog under ~/.cache/linuxtoys/appstream.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from .atomic_io import atomic_write_json
from pathlib import Path

from . import popularity
from . import snap_catalog, homebrew_catalog, appimage_catalog, native_catalog
from . import _catalog_rs as _catalog_rs
from . import flatpark_verified
from .compat import get_linuxtoys_cache_dir


_MALLOC_TRIM = None


def trim_heap():
    """Ask glibc to return freed arena pages to the OS.

    Catalog refresh and derived-index rebuilds temporarily allocate hundreds of
    megabytes of serde maps and strings. Releasing those allocations lowers RSS
    only if the allocator hands the pages back; otherwise the process keeps the
    high-water mark (2 GB+ after a refresh) for its entire lifetime.
    """
    global _MALLOC_TRIM
    if _MALLOC_TRIM is None:
        try:
            import ctypes

            library = ctypes.CDLL("libc.so.6")
            library.malloc_trim.argtypes = [ctypes.c_size_t]
            library.malloc_trim.restype = ctypes.c_int
            _MALLOC_TRIM = library.malloc_trim
        except Exception:
            _MALLOC_TRIM = False
    if _MALLOC_TRIM:
        try:
            _MALLOC_TRIM(0)
        except Exception:
            pass


CACHE_SCHEMA = 31
CACHE_MAX_AGE = 14 * 24 * 60 * 60
CHECKPOINT_EVERY = 100

CACHE_DIR = Path(get_linuxtoys_cache_dir()) / "appstream"
ICONS_CACHE_DIR = Path(get_linuxtoys_cache_dir()) / "appstream-icons"
STATE_PATH = CACHE_DIR / "state.json"
CATALOG_PATH = CACHE_DIR / "catalog.json"
EXTENSIONS_PATH = CACHE_DIR / "extensions.json"
PARTIAL_PATH = CACHE_DIR / "native.partial.json"
SNAP_CATALOG_PATH = CACHE_DIR / "snap.json"
APPIMAGE_CATALOG_PATH = CACHE_DIR / "appimage-feed.json"
FLATPARK_APPROVED_PATH = CACHE_DIR / "flatpark-approved.json"
SOURCE_INVENTORY_PATH = CACHE_DIR / "source-inventory.json"
ODRS_RATED_PATH = Path(os.path.expanduser("~/.config/linuxtoys/odrs-ratings.json"))
ODRS_SUBMIT_URL = "https://odrs.gnome.org/1.0/reviews/api/submit"
ODRS_USER_SALT = "linuxtoys-odrs-v1"
SNAP_VOTED_PATH = Path(os.path.expanduser("~/.config/linuxtoys/snap-ratings.json"))

_LOCK = threading.RLock()


def _catalog_progress_enabled() -> bool:
    """Whether catalog rebuild phases should print terminal-visible progress."""
    return os.environ.get("LINUXTOYS_CATALOG_PROGRESS") == "1"


def _progress(message: str) -> None:
    """Print one rebuild phase note to stderr, when progress output is on.

    GUI refreshes surface status through ``status_callback`` and must stay
    silent. A nested ``call_script`` rebuild runs in a terminal (or the hidden
    AppStream PTY) with no callback, where a silent multi-second catalog
    rebuild is indistinguishable from a hung install. Callers opt in through
    ``LINUXTOYS_CATALOG_PROGRESS=1``; every phase line also resets the hidden
    PTY's stall watchdog, which would otherwise abort jobs whose rebuild runs
    longer than the idle timeout.

    Timefix uses the same ``[linuxtoys]`` stderr prefix.
    """
    if not _catalog_progress_enabled():
        return
    print(f"[linuxtoys] {message}", file=sys.stderr, flush=True)


def _snap_supported_host() -> bool:
    """Return whether Snap-backed catalog entries may be exposed on this host."""
    try:
        from .compat import get_system_compat_keys, is_containerized, is_gregos

        compat = get_system_compat_keys()
        # GregOS (a Bazzite-based ostree image) ships Snap support despite
        # carrying the 'ostree' key, so it is exempted from the ostree exclusion.
        return (
            not is_containerized()
            and "systemd" in compat
            and ("ostree" not in compat or is_gregos())
            and not {"steamos", "dakota", "gnomeos", "kde-linux"}.intersection(compat)
            and shutil.which("snap") is not None
        )
    except (ImportError, AttributeError):
        return False

def _flatpak_supported_host() -> bool:
    """Return whether Flatpak-backed AppStream should be considered on this host.

    LinuxToys treats Flatpak as systemd-only and does not expose Flatpak
    applications from containers.
    """
    try:
        from .compat import get_system_compat_keys, is_containerized

        return (
            not is_containerized()
            and "systemd" in get_system_compat_keys()
        )
    except (ImportError, AttributeError):
        return False


def _atomic_json_write(path: Path, value) -> None:
    atomic_write_json(
        path, value, ensure_ascii=False, separators=(",", ":"), fsync=True
    )


def _read_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError, TypeError):
        return default


def _safe_call(obj, method, default=None, *args):
    if obj is None:
        return default
    func = getattr(obj, method, None)
    if func is None:
        return default
    try:
        value = func(*args)
    except Exception:
        return default
    return default if value is None else value


def _as_list(value):
    if value is None:
        return []
    try:
        # AppStream 1.x ComponentBox exposes as_array(); older GI versions return
        # an iterable directly.
        converter = getattr(value, "as_array", None) or getattr(value, "asArray", None)
        if converter is not None:
            value = converter()
        return list(value)
    except (TypeError, AttributeError):
        return []


def _icon_value(component) -> str:
    # AppStream cached icons are not necessarily exposed as absolute filenames.
    # Arch-style catalogs, for example, keep them below /usr/share/swcatalog/icons
    # and may expose only the cached icon name plus its size.
    icons = _as_list(_safe_call(component, "get_icons", []))
    cached_roots = [
        "/usr/share/swcatalog/icons",
        "/var/cache/swcatalog/icons",
        "/var/lib/swcatalog/icons",
        "/usr/share/app-info/icons",
        "/var/cache/app-info/icons",
        "/var/lib/app-info/icons",
    ]

    # Icons extracted from repository icon tarballs (see _extract_zypp_icon_tarballs)
    # live per repository origin, mirroring the system swcatalog layout; try the
    # component's origin directly, then keep a cross-origin fallback for the glob.
    origin = str(_safe_call(component, "get_origin", "") or "").strip()
    if origin and "/" not in origin and origin not in (".", ".."):
        cached_roots.insert(0, str(ICONS_CACHE_DIR / origin))
    cached_roots.append(str(ICONS_CACHE_DIR))

    for icon in icons:
        for method in ("get_filename", "get_name"):
            value = _safe_call(icon, method, "")
            if not value:
                continue
            value = str(value).strip()
            if os.path.isabs(value) and os.path.isfile(value):
                return value

            # Resolve cached AppStream icon names against the distro cache.  Use
            # the advertised size first, but keep a recursive fallback because
            # repositories add an origin directory between icons/ and SIZE/.
            if value and not os.path.isabs(value):
                width = _safe_call(icon, "get_width", 0) or 0
                height = _safe_call(icon, "get_height", 0) or 0
                sizes = []
                if width and height:
                    sizes.append(f"{int(width)}x{int(height)}")
                sizes.extend(size for size in ("128x128", "64x64", "48x48") if size not in sizes)

                for root in cached_roots:
                    root_path = Path(root)
                    if not root_path.is_dir():
                        continue
                    # Some catalogs register cached icons without a file
                    # extension; the cache always stores a real file name.
                    candidates = (value,) if Path(value).suffix else tuple(
                        f"{value}{extension}" for extension in (".png", ".svg", ".jxl")
                    )
                    for size in sizes:
                        for candidate in candidates:
                            direct = root_path / size / candidate
                            if direct.is_file():
                                return str(direct)
                            try:
                                match = next(root_path.glob(f"*/{size}/{candidate}"), None)
                            except OSError:
                                match = None
                            if match is not None and match.is_file():
                                return str(match)

    # Remote icons carry real https URLs the native image loader can fetch.
    # Ubuntu's DEP-11 catalogs rely on them: the apt bridge exposes the icon
    # cache names even when no local icon files were downloaded. Relative
    # file:// values from cached entries are useless and are skipped.
    for icon in icons:
        url = str(_safe_call(icon, "get_url", "") or "").strip()
        if url.startswith(("https://", "http://")):
            return url

    # A stock icon name is the best portable fallback and lets Gtk.IconTheme do
    # the resolution.
    stock = _safe_call(component, "get_icon_stock")
    for method in ("get_name", "get_filename"):
        value = _safe_call(stock, method, "")
        if value:
            value = str(value)
            if not os.path.isabs(value):
                return value

    # Some metadata exposes a themed/stock icon through get_icons() without a
    # separate get_icon_stock() result.  Preserve a simple extensionless name so
    # Gtk.IconTheme still gets a chance to resolve it.
    for icon in icons:
        value = str(_safe_call(icon, "get_name", "") or "").strip()
        if value and not os.path.isabs(value) and "/" not in value and not Path(value).suffix:
            return value

    # Desktop-application components are ultimately identified by their desktop
    # file, whose icon usually lives in the system icon theme once the app is
    # installed (Debian/Ubuntu DEP-11 data often has no other usable icon).
    component_id = str(_safe_call(component, "get_id", "") or "").strip()
    if component_id.endswith(".desktop") and "/" not in component_id:
        themed_id = component_id[:-len(".desktop")]
        if themed_id and themed_id not in (".", ".."):
            return themed_id

    return "application-x-executable"


def _local_screenshots(component):
    paths = []
    for screenshot in _as_list(_safe_call(component, "get_screenshots_all", [])):
        images = _as_list(_safe_call(screenshot, "get_images", []))
        for image in images:
            value = _safe_call(image, "get_filename", "")
            if value and os.path.isfile(str(value)):
                path = str(value)
                if path.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                    paths.append(path)
                    break
    return paths


def _developer_name(component) -> str:
    developer = _safe_call(component, "get_developer")
    return str(_safe_call(developer, "get_name", "") or "").strip()


def _component_homepage(component) -> str:
    """Return the component homepage URL when libAppStream exposes one."""
    try:
        from gi.repository import AppStream

        url_kind = getattr(getattr(AppStream, "UrlKind", None), "HOMEPAGE", None)
        if url_kind is not None:
            value = _safe_call(component, "get_url", "", url_kind)
            if value:
                return str(value).strip()
    except (ImportError, AttributeError):
        pass

    # Keep compatibility with bindings exposing URL items rather than get_url().
    for item in _as_list(_safe_call(component, "get_urls", [])):
        kind = str(_safe_call(item, "get_kind", "") or "").casefold()
        if "homepage" in kind:
            value = _safe_call(item, "get_url", "") or _safe_call(item, "get_value", "")
            if value:
                return str(value).strip()
    return ""


def _component_donation(component) -> str:
    """Return the component donation URL when libAppStream exposes one."""
    try:
        from gi.repository import AppStream

        url_kind = getattr(getattr(AppStream, "UrlKind", None), "DONATION", None)
        if url_kind is not None:
            value = _safe_call(component, "get_url", "", url_kind)
            if value:
                return str(value).strip()
    except (ImportError, AttributeError):
        pass

    # Keep compatibility with bindings exposing URL items rather than get_url().
    for item in _as_list(_safe_call(component, "get_urls", [])):
        kind = str(_safe_call(item, "get_kind", "") or "").casefold()
        if "donation" in kind:
            value = _safe_call(item, "get_url", "") or _safe_call(item, "get_value", "")
            if value:
                return str(value).strip()
    return ""


def _component_license(component) -> str:
    return str(_safe_call(component, "get_project_license", "") or "").strip()


def _component_screenshots(component):
    """Return logical screenshots with all available libAppStream image variants."""
    screenshots = []
    for screenshot in _as_list(_safe_call(component, "get_screenshots_all", [])):
        variants = []
        seen = set()
        for image in _as_list(_safe_call(screenshot, "get_images", [])):
            value = _safe_call(image, "get_filename", "")
            if value and os.path.isfile(str(value)):
                candidate = str(value)
            else:
                candidate = str(_safe_call(image, "get_url", "") or "").strip()
            if not candidate or candidate in seen:
                continue
            if not (
                candidate.startswith(("https://", "http://"))
                or (
                    os.path.isfile(candidate)
                    and candidate.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                )
            ):
                continue
            seen.add(candidate)
            try:
                width = max(0, int(_safe_call(image, "get_width", 0) or 0))
                height = max(0, int(_safe_call(image, "get_height", 0) or 0))
            except (TypeError, ValueError):
                width = height = 0
            variants.append({"url": candidate, "width": width, "height": height})
        if variants:
            variants.sort(key=lambda item: (item.get("width", 0), item.get("height", 0)))
            screenshots.append({"images": variants})
    return screenshots


def _component_identity(component) -> str:
    data_id = str(_safe_call(component, "get_data_id", "") or "").strip()
    if data_id:
        return data_id
    component_id = str(_safe_call(component, "get_id", "") or "").strip()
    origin = str(_safe_call(component, "get_origin", "") or "").strip()
    packages = ",".join(str(p) for p in _as_list(_safe_call(component, "get_pkgnames", [])))
    return f"{origin}\0{component_id}\0{packages}"


def _odrs_user_hash() -> str:
    """Return LinuxToys' stable pseudonymous ODRS identity for this local user."""
    machine_id = ""
    for candidate in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            machine_id = Path(candidate).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if machine_id:
            break
    username = os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"
    payload = f"{machine_id}\0{username}\0{ODRS_USER_SALT}".encode("utf-8")
    return hashlib.sha1(payload).hexdigest()


def _odrs_locale() -> str:
    value = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or "en_US"
    return value.split(".", 1)[0] or "en_US"


def _odrs_distro() -> str:
    try:
        values = {}
        with open("/etc/os-release", "r", encoding="utf-8") as handle:
            for line in handle:
                if "=" not in line:
                    continue
                key, value = line.rstrip().split("=", 1)
                values[key] = value.strip().strip('"')
        return values.get("PRETTY_NAME") or values.get("NAME") or values.get("ID") or "Linux"
    except OSError:
        return "Linux"


def get_submitted_odrs_rating(app_id: str):
    """Return the locally submitted 1-5 star rating, or None if unrated.

    Current cache entries store {"stars": N, "submitted": timestamp}.  Integer
    values are also accepted for forward/backward compatibility with simpler
    cache formats.  Legacy marker-only entries remain rated, but have no score
    that can be rendered.
    """
    app_id = str(app_id or "").strip()
    if not app_id:
        return None
    data = _read_json(ODRS_RATED_PATH, {})
    if not isinstance(data, dict) or app_id not in data:
        return None

    entry = data.get(app_id)
    value = entry.get("stars") if isinstance(entry, dict) else entry
    try:
        stars = int(value)
    except (TypeError, ValueError):
        return None
    return stars if 1 <= stars <= 5 else None


def has_submitted_odrs_rating(app_id: str) -> bool:
    app_id = str(app_id or "").strip()
    if not app_id:
        return False
    data = _read_json(ODRS_RATED_PATH, {})
    return isinstance(data, dict) and app_id in data


def _record_submitted_odrs_rating(app_id: str, stars: int) -> None:
    data = _read_json(ODRS_RATED_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data[str(app_id)] = {"stars": int(stars), "submitted": int(time.time())}
    _atomic_json_write(ODRS_RATED_PATH, data)


def submit_odrs_rating(app_id: str, stars: int, summary: str, description: str, version: str = "unknown"):
    """Submit one irreversible LinuxToys preset review to ODRS.

    Returns (success, error_message). The local one-rating marker is written only
    after ODRS confirms success.
    """
    app_id = str(app_id or "").strip()
    summary = str(summary or "").strip()
    description = str(description or "").strip()
    version = str(version or "unknown").strip() or "unknown"
    try:
        stars = int(stars)
    except (TypeError, ValueError):
        return False, "invalid rating"
    if not app_id or stars not in (1, 2, 3, 4, 5) or not summary or not description:
        return False, "invalid review data"
    if has_submitted_odrs_rating(app_id):
        return False, "already rated"

    payload = {
        "app_id": app_id,
        "locale": _odrs_locale(),
        "summary": summary,
        "description": description,
        "user_hash": _odrs_user_hash(),
        "user_display": "LinuxToys User",
        "distro": _odrs_distro(),
        "rating": stars * 20,
        "version": version,
    }
    request = Request(
        ODRS_SUBMIT_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "LinuxToys-AppStream/1",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            result = json.loads(exc.read().decode("utf-8", errors="replace"))
            message = str(result.get("msg") or result.get("message") or exc.reason)
        except Exception:
            message = str(exc.reason or exc)
        return False, message
    except (URLError, OSError, ValueError) as exc:
        return False, str(exc)

    if not isinstance(result, dict) or not result.get("success"):
        message = result.get("msg") if isinstance(result, dict) else None
        return False, str(message or "ODRS rejected the review")

    _record_submitted_odrs_rating(app_id, stars)
    return True, ""


def get_snap_installed_revision(snap_name: str):
    snap_name = str(snap_name or "").strip()
    if not snap_name or shutil.which("snap") is None:
        return None
    try:
        result = subprocess.run(
            ["snap", "list", snap_name], capture_output=True, text=True, timeout=10, check=False
        )
        if result.returncode != 0:
            return None
        lines = [line.split() for line in result.stdout.splitlines() if line.strip()]
        if len(lines) < 2 or len(lines[1]) < 3:
            return None
        return int(lines[1][2])
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def get_submitted_snap_vote(snap_id: str, revision=None):
    snap_id = str(snap_id or "").strip()
    if not snap_id:
        return None
    data = _read_json(SNAP_VOTED_PATH, {})
    entry = data.get(snap_id) if isinstance(data, dict) else None
    if not isinstance(entry, dict) or "vote_up" not in entry:
        return None
    if revision is not None:
        try:
            if int(entry.get("revision", -1)) != int(revision):
                return None
        except (TypeError, ValueError):
            return None
    return bool(entry.get("vote_up"))


def sync_snap_vote(snap_id: str):
    """Refresh this user's latest Canonical vote into LT's local UI cache."""
    snap_id = str(snap_id or "").strip()
    if not snap_id:
        return None
    try:
        result = _catalog_rs.snap_user_vote(snap_id)
    except Exception:
        return None
    if not isinstance(result, dict) or result.get("_error") or "vote_up" not in result:
        return None
    try:
        revision = int(result.get("revision"))
    except (TypeError, ValueError):
        return None
    data = _read_json(SNAP_VOTED_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data[snap_id] = {"vote_up": bool(result.get("vote_up")), "revision": revision, "submitted": int(time.time())}
    _atomic_json_write(SNAP_VOTED_PATH, data)
    return bool(result.get("vote_up")), revision


def submit_snap_vote(snap_id: str, snap_name: str, vote_up: bool):
    snap_id = str(snap_id or "").strip()
    snap_name = str(snap_name or "").strip()
    if not snap_id or not snap_name:
        return False, "invalid snap vote data"
    revision = get_snap_installed_revision(snap_name)
    if revision is None:
        return False, "installed Snap revision could not be determined"
    try:
        _catalog_rs.submit_snap_vote(snap_id, int(revision), bool(vote_up))
    except Exception as exc:
        return False, str(exc)
    data = _read_json(SNAP_VOTED_PATH, {})
    if not isinstance(data, dict):
        data = {}
    data[snap_id] = {"vote_up": bool(vote_up), "revision": int(revision), "submitted": int(time.time())}
    _atomic_json_write(SNAP_VOTED_PATH, data)
    return True, ""

def _fetch_odrs_ratings():
    """Fetch the complete ODRS rating histogram in one HTTP request.

    Returns app-id -> {review_rating, review_count}.  None means the request or
    payload failed, allowing callers to preserve the previous completed cache.
    """
    url = "https://odrs.gnome.org/1.0/reviews/api/ratings"
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "LinuxToys-AppStream/1",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except Exception:
        return None

    if not isinstance(payload, dict):
        return None

    summaries = {}
    for component_id, histogram in payload.items():
        if not isinstance(histogram, dict):
            continue
        try:
            counts = [max(0, int(histogram.get(f"star{i}", 0) or 0)) for i in range(6)]
            count = max(0, int(histogram.get("total", sum(counts)) or 0))
        except (TypeError, ValueError):
            continue

        # ODRS currently publishes entries with at least two ratings.  Trust the
        # histogram itself for the average, but keep the advertised total for the
        # confidence weighting and app-page count.
        histogram_count = sum(counts)
        if count <= 0 or histogram_count <= 0:
            continue
        weighted_total = sum((i * 20) * counts[i] for i in range(6))
        rating = weighted_total / histogram_count
        summaries[str(component_id)] = {
            "review_rating": round(float(rating), 2),
            "review_count": int(count),
        }

    return summaries


def _native_content_rating_age(component) -> int:
    """Return the highest minimum age declared by native AppStream content ratings."""
    # AppStream 1.x exposes ratings as a component box, older bindings return a
    # plain sequence, and some parsers expose a single rating object. An absent
    # typelib or an unexpected shape degrades to 0 instead of failing the rebuild.
    try:
        ratings = _safe_call(component, "get_content_ratings", [])
        if isinstance(ratings, dict):
            candidates = list(ratings.values())
        elif isinstance(ratings, (list, tuple)):
            candidates = list(ratings)
        elif ratings is not None:
            candidates = _as_list(ratings) or [ratings]
        else:
            candidates = []

        age_max = 0
        for rating in candidates:
            raw_age = _safe_call(rating, "get_minimum_age", 0)
            try:
                age = int(raw_age)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 <= age <= 99:
                age_max = max(age_max, age)
        return age_max
    except Exception:
        return 0


def _native_component_payload(component):
    """Extract libappstream/GI values; Rust performs normalization and hashing."""
    return {
        "identity": _component_identity(component),
        "id": str(_safe_call(component, "get_id", "") or "").strip(),
        "name": str(_safe_call(component, "get_name", "") or "").strip(),
        "summary": str(_safe_call(component, "get_summary", "") or ""),
        "description": str(_safe_call(component, "get_description", "") or ""),
        "packages": [str(v) for v in _as_list(_safe_call(component, "get_pkgnames", []))],
        "categories": [str(v) for v in _as_list(_safe_call(component, "get_categories", []))],
        "content_rating_age": _native_content_rating_age(component),
        "launchable": _native_launchable_id(component),
        "icon": _icon_value(component),
        "screenshots": _component_screenshots(component),
        "homepage": _component_homepage(component),
        "donation": _component_donation(component),
        "license": _component_license(component),
        "developer": _developer_name(component),
        "origin": str(_safe_call(component, "get_origin", "") or "").strip(),
        "version": str(_safe_call(_safe_call(component, "get_release_default"), "get_version", "") or "").strip(),
    }


def _native_launchable_id(component) -> str:
    """Return the component's desktop-file launchable ID when AppStream exposes one."""
    for launchable in _as_list(_safe_call(component, "get_launchables", [])):
        value = str(_safe_call(launchable, "get_value", "") or "").strip()
        if value.endswith(".desktop"):
            return value
    component_id = str(_safe_call(component, "get_id", "") or "").strip()
    return component_id if component_id.endswith(".desktop") else ""


def _native_appstream_supported_host() -> bool:
    """Return whether LinuxToys may install native AppStream packages here.

    Immutable hosts (ostree/ublue and the SteamOS-family tags) never get a
    native package catalog: package overlays are not indiscriminately installed
    there. Scripts may still use overlays internally when called for, but the
    catalog hides native entries and falls back to Flatpak/AppImage sources.
    """
    try:
        from .compat import get_system_compat_keys

        return not {"ostree", "ublue", "steamos", "dakota", "gnomeos", "kde-linux"}.intersection(
            get_system_compat_keys()
        )
    except (ImportError, AttributeError):
        return True


def debian_appstream_metadata_missing() -> bool:
    """Whether Debian-family repository AppStream (DEP-11) data is absent.

    Ubuntu/Debian deliver repository AppStream metadata through the apt hook
    shipped in the 'appstream' package: the YAML only appears under
    /var/lib/app-info/yaml once an apt update runs with that hook installed,
    so fresh minimal systems keep an empty native catalog until then.
    """
    try:
        from .compat import get_system_compat_keys

        if not {"ubuntu", "debian"} & get_system_compat_keys():
            return False
    except Exception:
        return False

    yaml_dir = Path("/var/lib/app-info/yaml")
    try:
        if not yaml_dir.is_dir():
            return True
        return next(yaml_dir.iterdir(), None) is None
    except OSError:
        return True


# Match the system catalog layouts used by GNOME Software. Modern locations
# take precedence over legacy ones; resolve symlinks to avoid reading twice.
# NixOS keeps the system profile under /run/current-system/sw, where installed
# nixpkgs packages publish their AppStream catalogs instead of /usr/share.
_NATIVE_CATALOG_ROOTS = ("/usr/share", "/var/cache", "/var/lib", "/run/current-system/sw/share")
_NATIVE_CATALOG_LAYOUTS = (
    ("app-info", "xml"), ("app-info", "xmls"), ("app-info", "yaml"),
    ("swcatalog", "xml"), ("swcatalog", "yaml"),
)
_NATIVE_CATALOG_SUFFIXES = (".xml", ".xml.gz", ".xml.xz", ".xml.zst",
                            ".yml", ".yml.gz", ".yaml", ".yaml.gz")


def _native_catalog_dirs():
    directories = []
    seen = set()
    for root in _NATIVE_CATALOG_ROOTS:
        for layout, subdir in _NATIVE_CATALOG_LAYOUTS:
            directory = Path(root) / layout / subdir
            if not directory.is_dir():
                continue
            resolved = directory.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            directories.append(directory)
    return directories


def _zypp_enabled_repo_aliases():
    """Aliases currently enabled in /etc/zypp/repos.d, or None when unreadable.

    None keeps every cached repository so an unusual zypp setup still yields a
    catalog; a readable repos.d filters out stale disabled repositories.
    """
    repos_d = Path("/etc/zypp/repos.d")
    try:
        repo_files = sorted(repos_d.glob("*.repo"))
    except OSError:
        return None
    if not repo_files:
        return None

    import configparser

    parser = configparser.ConfigParser()
    try:
        parser.read(repo_files, encoding="utf-8")
    except Exception:
        return None
    aliases = set()
    for section in parser.sections():
        try:
            if parser.getboolean(section, "enabled", fallback=False):
                aliases.add(section)
        except (ValueError, TypeError):
            continue
    return aliases


def _zypp_raw_appdata_catalogs():
    """(path, origin) pairs for AppStream catalogs inside libzypp's raw repo cache.

    openSUSE ships one AppStream catalog per repository (`*-appdata.xml.gz` in
    rpm-md repodata, `appdata.xml.gz` in YaST2 descr). The merged system cache
    (/var/cache/swcatalog) is only written by libzypp-plugin-appdata — at boot
    via appstream-sync-cache.service or through `zypper appstream-cache` — and
    is frequently absent, so consume the repository copies directly. That needs
    no privileges, no commit and no download: the files are already local.
    """
    enabled = _zypp_enabled_repo_aliases()
    catalogs = []
    raw_root = Path("/var/cache/zypp/raw")
    try:
        repo_dirs = sorted(entry for entry in raw_root.iterdir() if entry.is_dir())
    except OSError:
        return catalogs
    for repo_dir in repo_dirs:
        if enabled is not None and repo_dir.name not in enabled:
            continue
        matches = [
            repo_dir / "repodata",
            repo_dir / "suse" / "setup" / "descr",
        ]
        origin = repo_dir.name.replace(":", "_")
        for directory in matches:
            try:
                found = sorted(directory.glob("*-appdata.xml.gz"))
            except OSError:
                continue
            for catalog in found:
                if catalog.is_file():
                    catalogs.append((catalog, origin))
    return catalogs


def _extract_zypp_icon_tarballs():
    """Unpack repository icon tarballs into the LinuxToys icons cache.

    openSUSE's per-repository AppStream catalogs reference `cached` icons that
    live in a sibling `*-appdata-icons.tar.gz`. The system cache normally
    holding them (/var/cache/swcatalog/icons) is frequently absent, so unpack
    the tarballs into ICONS_CACHE_DIR/<origin> — the same <origin>/<size>/<name>
    layout `appstream-util install-origin` produces system-wide. Already
    extracted tarballs are recognized by a source signature marker.
    """
    for catalog, origin in _zypp_raw_appdata_catalogs():
        if not origin:
            continue
        destination = ICONS_CACHE_DIR / origin
        try:
            for tarball in sorted(catalog.parent.glob("*-appdata-icons.tar.gz")):
                stat = tarball.stat()
                signature = f"{stat.st_mtime_ns}:{stat.st_size}"
                marker = destination / ".source"
                try:
                    if marker.is_file() and marker.read_text(encoding="utf-8").strip() == signature:
                        continue
                except OSError:
                    pass

                staging = ICONS_CACHE_DIR / f".{origin}.staging"
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                with tarfile.open(tarball, "r:gz") as archive:
                    try:
                        archive.extractall(staging, filter="data")
                    except TypeError:  # pre-3.12 runtimes without extraction filters
                        archive.extractall(staging)
                shutil.rmtree(destination, ignore_errors=True)
                destination.parent.mkdir(parents=True, exist_ok=True)
                staging.rename(destination)
                marker.write_text(f"{signature}\n", encoding="utf-8")
        except Exception as error:
            logging.debug("Cannot extract AppStream icons for %s: %s", origin, error)


def _native_catalog_files():
    """(path, origin) pairs for every readable native catalog source.

    Standard system layouts take precedence; libzypp repository catalogs
    follow. Origin is empty for system catalogs (they carry their own) and the
    repository alias for libzypp ones, mirroring install-origin.
    """
    files = []
    for directory in _native_catalog_dirs():
        try:
            entries = sorted(directory.iterdir())
        except OSError as error:
            logging.warning("Cannot read native AppStream directory %s: %s", directory, error)
            continue
        for entry in entries:
            if entry.is_file() and entry.name.endswith(_NATIVE_CATALOG_SUFFIXES):
                files.append((entry, ""))
    files.extend(_zypp_raw_appdata_catalogs())
    return files


def _apply_catalog_origin(component, origin):
    """Tag components from libzypp catalogs so each repository stays distinct."""
    if not origin:
        return
    set_origin = getattr(component, "set_origin", None)
    if set_origin is not None:
        try:
            set_origin(origin)
        except Exception:
            pass


def _native_component_usable(component):
    # Match the required fields in Rust's normalize_native_payload_rs without
    # resolving icons or building the expensive full payload here.
    for method in ("get_id", "get_name", "get_summary"):
        if not str(_safe_call(component, method, "") or "").strip():
            return False
    return all(
        any(str(value).strip() for value in _as_list(_safe_call(component, method, [])))
        for method in ("get_pkgnames", "get_categories")
    )


_RUST_NATIVE_XML_SUFFIXES = (".xml", ".xml.gz")


def _is_rust_native_xml_catalog(path):
    return str(path).lower().endswith(_RUST_NATIVE_XML_SUFFIXES)


def _native_catalog_language():
    """Match libappstream's system locale lookup for catalog translations."""
    for key in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(key)
        if not value:
            continue
        value = value.split(".", 1)[0].split("@", 1)[0].strip()
        if value and value.upper() not in ("C", "POSIX"):
            return value.replace("_", "-")
    return ""


def _load_appstream_pool_components(include_catalog=True):
    """Load native metadata with explicit current and legacy catalog locations."""
    import gi

    gi.require_version("AppStream", "1.0")
    from gi.repository import AppStream

    pool = AppStream.Pool()
    set_flags = getattr(pool, "set_flags", None)
    if set_flags is not None:
        flags = AppStream.PoolFlags.LOAD_OS_METAINFO
        if include_catalog:
            flags |= AppStream.PoolFlags.LOAD_OS_CATALOG
        set_flags(flags)
    add_location = getattr(pool, "add_extra_data_location", None)
    if include_catalog and add_location is not None:
        for directory in _native_catalog_dirs():
            try:
                add_location(os.fspath(directory), AppStream.FormatStyle.CATALOG)
            except Exception as error:
                logging.debug("Cannot register native catalog directory %s: %s", directory, error)
    pool.load()
    return _as_list(pool.get_components())


def _load_appstream_catalog_components(catalog_files=None):
    """Parse every native catalog file directly, bypassing pool merging.

    The pool re-validates cached icons against all registered origins and
    silently drops them whenever a component id also exists in a second
    catalog whose icon tree lacks the files — foreign catalogs shared through
    user or system cache locations can therefore strip most icons (observed
    with Arch's JPEG-XL swcatalog icons). Direct parsing keeps icon
    resolution deterministic; duplicate ids across duplicate locations are
    deduped by data id.
    """
    import gi

    gi.require_version("AppStream", "1.0")
    from gi.repository import AppStream, Gio

    catalog_components = {}
    seen_files = set()
    if catalog_files is None:
        catalog_files = _native_catalog_files()
    for catalog_path, catalog_origin in catalog_files:
        resolved = catalog_path.resolve()
        if resolved in seen_files:
            continue
        seen_files.add(resolved)
        try:
            metadata = AppStream.Metadata()
            metadata.set_format_style(AppStream.FormatStyle.CATALOG)
            metadata.parse_file(Gio.File.new_for_path(os.fspath(catalog_path)),
                                AppStream.FormatKind.UNKNOWN)
            for component in _as_list(metadata.get_components()):
                if not _native_component_usable(component):
                    continue
                # Data IDs preserve distinct repository origins. Later
                # modern locations replace duplicate legacy data.
                _apply_catalog_origin(component, catalog_origin)
                key = str(_safe_call(component, "get_data_id", "") or "")
                if not key:
                    key = (str(component.get_id()),
                           str(_safe_call(component, "get_origin", "") or ""))
                catalog_components[key] = component
        except Exception as error:
            logging.warning("Cannot parse native AppStream catalog %s: %s", catalog_path, error)
    return list(catalog_components.values())


def _native_universe_query(command, timeout=120):
    """Run one unprivileged package-manager listing, returning stdout or None."""
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _native_universe_from_lines(output):
    """Collect package names from a newline listing."""
    return {line.strip() for line in output.splitlines() if line.strip()}


def _native_universe_debian():
    """Package universe on Debian-family hosts, or None when it is unreliable."""
    # The pkgcache merges repository lists with dpkg's status records, so this
    # also carries locally installed packages no repository publishes anymore.
    output = _native_universe_query(["apt-cache", "pkgnames"])
    if not output or not output.strip():
        return None
    names = _native_universe_from_lines(output)
    # Evidence from dpkg itself, in case the pkgcache missed a status record.
    # Multiarch rows only count for the host's native architecture so an
    # installed :i386 sibling can never vouch for the bare name.
    try:
        native_arch = subprocess.run(
            ["dpkg", "--print-architecture"], capture_output=True, text=True,
            timeout=10, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        native_arch = ""
    output = _native_universe_query(
        ["dpkg-query", "-W", "-f=${Package}\\n"], timeout=30
    )
    if native_arch and output:
        for line in _native_universe_from_lines(output):
            if ":" in line:
                name, _, suffix = line.partition(":")
                if suffix not in (native_arch, "all"):
                    continue
                names.add(name)
            else:
                names.add(line)
    return frozenset(names) if names else None


def _native_universe_fedora():
    """Package universe on Fedora-family hosts, or None when it is unreliable."""
    # Repository availability is the decisive source: pkg_install's preflight
    # resolves a fresh install against it. The cache-only pass keeps cold
    # starts network-free; an empty result retries once so dnf can sync
    # metadata, mirroring the install path's own unprivileged recovery.
    query = ["dnf", "repoquery", "--available", "--qf", "%{name}\\n"]
    output = _native_universe_query([*query, "--cacheonly"])
    if not output or not output.strip():
        output = _native_universe_query(query)
    if not output or not output.strip():
        return None
    names = _native_universe_from_lines(output)
    # Installed-but-removed-from-repositories packages still back catalog
    # entries for apps that are already on the host.
    output = _native_universe_query(["rpm", "-qa", "--qf", "%{NAME}\\n"], timeout=30)
    if output:
        names.update(_native_universe_from_lines(output))
    return frozenset(names) if names else None


def _native_universe_arch():
    """Package universe on pacman-driven hosts, or None when it is unreliable."""
    output = _native_universe_query(["pacman", "-Slq"])
    if not output or not output.strip():
        return None
    names = _native_universe_from_lines(output)
    # -Slq prefixes every name with its repository ("core/kernel"); catalog
    # package names carry no repository part.
    names = {
        name.rpartition("/")[2] if "/" in name else name for name in names
    }
    output = _native_universe_query(["pacman", "-Qq"], timeout=30)
    if output:
        names.update(_native_universe_from_lines(output))
    return frozenset(names) if names else None


def _native_universe_suse():
    """Package universe on zypper-driven hosts, or None when it is unreliable."""
    packages = native_catalog._suse_packages()
    names = {name for name in packages if str(name).strip()}
    return frozenset(names) if names else None


def _native_universe_solus():
    """Package universe on eopkg-driven hosts, or None when it is unreliable."""
    packages = native_catalog._solus_packages()
    names = {name for name in packages if str(name).strip()}
    return frozenset(names) if names else None


_NATIVE_UNIVERSE_BUILDERS = {
    "debian": _native_universe_debian,
    "ubuntu": _native_universe_debian,
    "tuxedo": _native_universe_debian,
    "fedora": _native_universe_fedora,
    "rhel": _native_universe_fedora,
    "arch": _native_universe_arch,
    "cachy": _native_universe_arch,
    "manjaro": _native_universe_arch,
    "suse": _native_universe_suse,
    "solus": _native_universe_solus,
}

_NATIVE_UNIVERSE_CACHE: dict[str, frozenset] = {}
_NATIVE_UNIVERSE_CACHE_LOCK = threading.Lock()


def _native_package_universe():
    """Return the host package universe for native AppStream filtering.

    The set lists every package name a local native install could resolve
    (repository availability plus installed evidence). ``None`` means the host
    family has no trustworthy listing — unknown distros, or a manager whose
    query failed — and native components must not be filtered, preserving the
    previous behavior there.
    """
    try:
        from .compat import get_system_compat_keys

        compat_keys = get_system_compat_keys()
    except Exception:
        return None
    builder = next(
        (_NATIVE_UNIVERSE_BUILDERS[key] for key in compat_keys
         if key in _NATIVE_UNIVERSE_BUILDERS),
        None,
    )
    if builder is None:
        return None
    family = getattr(builder, "__name__", "unknown")
    with _NATIVE_UNIVERSE_CACHE_LOCK:
        if family in _NATIVE_UNIVERSE_CACHE:
            return _NATIVE_UNIVERSE_CACHE[family]
    universe = builder()
    if universe:
        with _NATIVE_UNIVERSE_CACHE_LOCK:
            _NATIVE_UNIVERSE_CACHE[family] = universe
    return universe


def _filter_unresolvable_native_components(components):
    """Drop native AppStream components the host package managers cannot plan.

    Foreign catalog data can reach this host (shared cache locations carry
    another distribution's components, distro derivates ship their upstream's
    catalogs), and its package names may not exist in any local repository.
    Their install preflight refuses, leaving cards that can only fail — e.g.
    Zorin OS advertising google-chrome-stable from appstream-data-zorin-os
    while apt has no candidate for it. Components whose package names do not
    resolve against the host's own package universe are hidden instead,
    matching the preflight verdict before a doomed install is offered.
    """
    universe = _native_package_universe()
    if not universe:
        return components
    usable = []
    dropped = 0
    for component in components:
        names = _as_list(_safe_call(component, "get_pkgnames", []))
        # Components without package-name evidence are not install handles and
        # keep their previous pass-through behavior.
        if not any(str(name).strip() for name in names):
            usable.append(component)
        elif any(str(name).strip() in universe for name in names):
            usable.append(component)
        else:
            dropped += 1
    if dropped:
        logging.info(
            "Dropped %d native AppStream components with unresolvable package names",
            dropped,
        )
    return usable


def _load_appstream_components():
    if not _native_appstream_supported_host():
        return []

    # Catalog files are the authoritative native source: parse them directly
    # so cached icons survive (see _load_appstream_catalog_components). The
    # pool then only contributes components the catalogs do not cover, such
    # as installed metainfo without catalog presence.
    _extract_zypp_icon_tarballs()
    components = _load_appstream_catalog_components()
    if any(_native_component_usable(component) for component in components):
        known_ids = {
            str(_safe_call(component, "get_id", "") or "").strip().lower()
            for component in components
        }
        known_ids.discard("")
        try:
            for component in _load_appstream_pool_components():
                component_id = str(_safe_call(component, "get_id", "") or "").strip().lower()
                if component_id and component_id not in known_ids:
                    components.append(component)
        except Exception as error:
            logging.warning("Native AppStream pool failed: %s", error)
        return _filter_unresolvable_native_components(components)

    try:
        pool_components = _load_appstream_pool_components()
    except Exception as error:
        logging.warning("Native AppStream pool failed: %s", error)
        pool_components = []
    if any(_native_component_usable(component) for component in pool_components):
        return _filter_unresolvable_native_components(pool_components)

    # Last resort diagnostics for unavailable pool discovery/merging.
    logging.warning(
        "No usable native AppStream repository catalog (%d local catalog files)",
        len(_native_catalog_files()),
    )
    try:
        from .compat import get_system_compat_keys
        compat_keys = get_system_compat_keys()
        if "suse" in compat_keys:
            provider = Path("/usr/lib/zypp/plugins/appdata/InstallAppdata")
            logging.warning(
                "openSUSE AppStream provider %s. Check libzypp-plugin-appdata, "
                "repository metadata with zypper refresh, and appstreamcli status.",
                "present" if provider.is_file() else "missing",
            )
        elif {"ubuntu", "debian"} & compat_keys:
            logging.warning(
                "Debian-family AppStream metadata is fetched from the apt cache "
                "into %s by the 'appstream' package. Install 'appstream' and "
                "run 'sudo apt update' to populate it.",
                "/var/lib/app-info/yaml",
            )
    except (ImportError, AttributeError):
        pass
    return []



def _load_gi_native_components(known_ids=None):
    """Load native components that still need GI/libappstream parsing.

    Standard XML catalogs are handled in Rust; this path covers YAML/DEP-11 and
    xz/zst XML catalog formats plus pool-only metainfo. Pool catalog loading is
    skipped when direct catalogs already ran so libappstream does not re-parse
    the same data and hold the GIL twice.
    """
    known = {str(value).strip().lower() for value in (known_ids or ())}
    known.discard("")
    _extract_zypp_icon_tarballs()
    catalog_files = [
        (path, origin)
        for path, origin in _native_catalog_files()
        if not _is_rust_native_xml_catalog(path)
    ]
    components = _load_appstream_catalog_components(catalog_files) if catalog_files else []
    if known:
        components = [
            component
            for component in components
            if str(_safe_call(component, "get_id", "") or "").strip().lower() not in known
        ]
    for component in components:
        component_id = str(_safe_call(component, "get_id", "") or "").strip().lower()
        if component_id:
            known.add(component_id)
    if known:
        try:
            for component in _load_appstream_pool_components(include_catalog=False):
                component_id = str(_safe_call(component, "get_id", "") or "").strip().lower()
                if component_id and component_id not in known:
                    components.append(component)
                    known.add(component_id)
        except Exception as error:
            logging.warning("Native AppStream pool failed: %s", error)
        return components

    # No direct catalog data was usable; fall back to full pool discovery.
    try:
        pool_components = _load_appstream_pool_components()
    except Exception as error:
        logging.warning("Native AppStream pool failed: %s", error)
        pool_components = []
    if any(_native_component_usable(component) for component in pool_components):
        return pool_components

    # Last resort diagnostics for unavailable pool discovery/merging.
    logging.warning(
        "No usable native AppStream repository catalog (%d local catalog files)",
        len(_native_catalog_files()),
    )
    try:
        from .compat import get_system_compat_keys
        compat_keys = get_system_compat_keys()
        if "suse" in compat_keys:
            provider = Path("/usr/lib/zypp/plugins/appdata/InstallAppdata")
            logging.warning(
                "openSUSE AppStream provider %s. Check libzypp-plugin-appdata, "
                "repository metadata with zypper refresh, and appstreamcli status.",
                "present" if provider.is_file() else "missing",
            )
        elif {"ubuntu", "debian"} & compat_keys:
            logging.warning(
                "Debian-family AppStream metadata is fetched from the apt cache "
                "into %s by the 'appstream' package. Install 'appstream' and "
                "run 'sudo apt update' to populate it.",
                "/var/lib/app-info/yaml",
            )
    except (ImportError, AttributeError):
        pass
    return []


def _ingest_native_catalog(generation, *, show_progress=False, checkpoint_partial=True):
    """Add native AppStream entries to a Rust generation.

    XML catalogs (.xml/.xml.gz) are parsed and normalized in Rust off-GIL. Any
    remaining catalog formats and pool-only metainfo come from GI, and package
    universe filtering happens in Rust for both paths.
    """
    if not _native_appstream_supported_host():
        return 0
    progress_enabled = show_progress or _catalog_progress_enabled()
    universe = _native_package_universe()
    if universe:
        generation.set_native_package_universe(list(universe))
    seen_files = set()
    xml_files = []
    for catalog_path, catalog_origin in _native_catalog_files():
        resolved = catalog_path.resolve()
        if resolved in seen_files:
            continue
        seen_files.add(resolved)
        if _is_rust_native_xml_catalog(catalog_path):
            xml_files.append((catalog_path, catalog_origin))
    language = _native_catalog_language()
    known_ids = set()
    xml_total = 0
    for catalog_path, catalog_origin in xml_files:
        try:
            count, ids = generation.add_native_xml_source(
                os.fspath(catalog_path),
                str(catalog_origin or ""),
                os.fspath(ICONS_CACHE_DIR),
                language,
                [],
            )
        except Exception as error:
            logging.warning("Cannot parse native AppStream catalog %s: %s", catalog_path, error)
            continue
        xml_total += int(count or 0)
        known_ids.update(ids or ())
    if progress_enabled and xml_total:
        print(
            f"[linuxtoys] indexed {xml_total} native XML components",
            file=sys.stderr,
            flush=True,
        )
    components = _load_gi_native_components(known_ids)
    if components:
        total = len(components)
        if progress_enabled:
            print(
                f"[linuxtoys] indexing {total} native fallback components",
                file=sys.stderr,
                flush=True,
            )
        show_batches = progress_enabled and total > CHECKPOINT_EVERY
        next_partial = 0.0
        for start in range(0, total, CHECKPOINT_EVERY):
            batch = components[start:start + CHECKPOINT_EVERY]
            generation.add_native([_native_component_payload(component) for component in batch])
            if checkpoint_partial:
                now = time.monotonic()
                if now >= next_partial:
                    generation.write_partial(os.fspath(PARTIAL_PATH), CACHE_SCHEMA)
                    next_partial = now + 5.0
            if show_batches:
                done = min(start + len(batch), total)
                print(
                    f"\r[linuxtoys] indexed {done}/{total} native fallback components",
                    end="",
                    file=sys.stderr,
                    flush=True,
                )
        if show_batches:
            print(file=sys.stderr, flush=True)
    return xml_total + len(components)


def _flatpak_installations():
    """Return Flatpak installations whose local AppStream caches we can consume.

    Default roots follow Flatpak's own overrides (FLATPAK_USER_DIR,
    FLATPAK_SYSTEM_DIR and XDG_DATA_HOME) before falling back to the usual paths.
    """
    result = []
    if os.environ.get("FLATPAK_USER_DIR"):
        user_root = Path(os.environ["FLATPAK_USER_DIR"])
    elif os.environ.get("XDG_DATA_HOME"):
        user_root = Path(os.environ["XDG_DATA_HOME"]) / "flatpak"
    else:
        user_root = Path(os.path.expanduser("~/.local/share/flatpak"))
    if user_root.is_dir():
        result.append(("user", "user", user_root))

    system_root = Path(os.environ.get("FLATPAK_SYSTEM_DIR") or "/var/lib/flatpak")
    if system_root.is_dir():
        result.append(("system", "default", system_root))

    # Flatpak supports additional named system installations. Keep this parser tiny
    # and dependency-free; Path is the only field we need from these INI-ish files.
    config_dir = Path("/etc/flatpak/installations.d")
    if config_dir.is_dir():
        for config in sorted(config_dir.glob("*.conf")):
            current_name = None
            current_path = None
            try:
                for raw in config.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw.strip()
                    match = re.match(r'^\[Installation\s+"([^"]+)"\]$', line)
                    if match:
                        if current_name and current_path:
                            result.append(("system", current_name, Path(current_path)))
                        current_name, current_path = match.group(1), None
                    elif current_name and line.lower().startswith("path="):
                        current_path = line.split("=", 1)[1].strip()
                if current_name and current_path:
                    result.append(("system", current_name, Path(current_path)))
            except OSError:
                continue
    return result


def _flatpak_scope_args(scope, installation):
    """Return the flatpak CLI scope arguments for one installation."""
    if scope == "user":
        return ["--user"]
    if installation and installation != "default":
        return [f"--installation={installation}"]
    return ["--system"]


def _flatpak_remote_table(cmd):
    """Read one remote listing, tolerating older flatpak column sets.

    ``title``/``homepage`` are available in current flatpak releases; when an
    older build rejects them, retry with the URL column and finally with names
    only so the catalog still lists every configured remote.
    """
    for columns in ("name,title,url,homepage", "name,url", "name"):
        try:
            proc = subprocess.run(
                [*cmd, "remotes", f"--columns={columns}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0:
            return proc.stdout, columns
    return "", ""


def _flatpak_web_url(homepage: str, url: str) -> str:
    """Return the first browser-usable URL from a remote's homepage/URL fields.

    Ordinary http(s) links win; OCI remotes publish ``oci+https://...``, so fall
    back to the URL underneath a leading ``oci+``. Other transports stay unset.
    """
    for value in (homepage, url):
        if value.lower().startswith(("https://", "http://")):
            return value
    for value in (homepage, url):
        if value.lower().startswith("oci+"):
            candidate = value[4:]
            if candidate.lower().startswith(("https://", "http://")):
                return candidate
    return ""


def _configured_flatpak_remotes():
    """Enumerate every configured remote without requiring libflatpak GI bindings.

    Flatpak's own remote list only returns enabled remotes unless
    ``--show-disabled`` is passed, which is exactly the catalog policy: a
    disabled remote's applications cannot be installed without enabling it
    first. Alongside the remote name, keep the user-facing title and the remote
    homepage/URL so app-page repository labels can link arbitrary remotes.
    """
    remotes = []
    if not shutil.which("flatpak"):
        return remotes
    for scope, installation, root in _flatpak_installations():
        cmd = ["flatpak", *_flatpak_scope_args(scope, installation)]
        output, columns = _flatpak_remote_table(cmd)
        for raw in output.splitlines():
            line = raw.rstrip("\r\n")
            if not line.strip():
                continue
            if columns == "name":
                name = line.strip()
                title = url = homepage = ""
            else:
                fields = line.split("\t")
                name = fields[0].strip()
                title = fields[1].strip() if "title" in columns and len(fields) > 1 else ""
                title = "" if title == "-" else title
                offset = 2 if "title" in columns else 1
                url = fields[offset].strip() if len(fields) > offset else ""
                homepage = (
                    fields[offset + 1].strip()
                    if "homepage" in columns and len(fields) > offset + 1
                    else ""
                )
                url = "" if url == "-" else url
                homepage = "" if homepage == "-" else homepage
            if not name or name.lower() == "name":
                continue
            web_url = _flatpak_web_url(homepage, url)
            remotes.append({
                "scope": scope,
                "installation": installation,
                "root": root,
                "remote": name,
                "title": title,
                "url": web_url,
            })
    return remotes


def _flatpak_eol_app_ids(source):
    """Return application IDs whose current Flatpak refs are marked EOL.

    EOL is ref/commit metadata, not AppStream XML metadata, so query libflatpak's
    local remote-ref view once per AppStream source instead of probing every app.
    Failure is intentionally non-fatal: AppStream remains usable on systems where
    the Flatpak GI typelib is unavailable.
    """
    try:
        import gi

        gi.require_version("Flatpak", "1.0")
        from gi.repository import Flatpak, Gio

        installation = Flatpak.Installation.new_for_path(
            Gio.File.new_for_path(str(source["root"])),
            source["scope"] == "user",
            None,
        )
        refs = installation.list_remote_refs_sync(source["remote"], None)
    except (ImportError, ValueError, TypeError, AttributeError, Exception):
        return set()

    eol_ids = set()
    for ref in refs or ():
        try:
            # Ignore runtimes/extensions: LinuxToys only publishes application
            # components from this catalog.
            kind = ref.get_kind()
            app_kind = getattr(getattr(Flatpak, "RefKind", None), "APP", None)
            if app_kind is not None and kind != app_kind:
                continue

            # Respect the architecture represented by this AppStream source.
            ref_arch = str(ref.get_arch() or "")
            if ref_arch and ref_arch != str(source.get("arch") or ""):
                continue

            if ref.get_eol():
                app_id = str(ref.get_name() or "").strip()
                if app_id:
                    eol_ids.add(app_id)
        except Exception:
            continue

    return eol_ids


def _flatpak_appstream_source_for_remote(remote):
    """Return the local AppStream source for one remote, if it is cached.

    OSTree remotes publish the XML under ``<arch>/active``; OCI remotes publish
    it directly under ``<arch>``, beside their ``icons/`` tree. Try the active
    layout first, then the direct one, and remember the chosen file's directory.
    """
    base = remote["root"] / "appstream" / remote["remote"]
    if not base.is_dir():
        return None
    from .architecture import label

    arch = label("flatpak")
    arch_dir = base / arch
    appstream_dir = None
    xml_path = None
    for candidate_dir in (arch_dir / "active", arch_dir):
        for filename in ("appstream.xml.gz", "appstream.xml"):
            candidate = candidate_dir / filename
            if candidate.is_file():
                appstream_dir, xml_path = candidate_dir, candidate
                break
        if xml_path is not None:
            break
    if xml_path is None:
        return None
    item = dict(remote)
    item.update({
        "arch": arch,
        "appstream_dir": appstream_dir,
        "xml_path": xml_path,
    })
    return item


def _flatpak_appstream_sources_from_remotes(remotes):
    sources = []
    for remote in remotes:
        source = _flatpak_appstream_source_for_remote(remote)
        if source is not None:
            sources.append(source)
    return sources


def _refresh_missing_flatpak_appstream():
    """Refresh AppStream metadata for configured remotes that have none cached.

    Flatpak normally refreshes this metadata itself, but a newly added remote can
    exist before its local AppStream database has been populated. Keep this as a
    narrow safeguard: only installations with a configured remote and no local
    AppStream XML for it are refreshed.
    """
    if not _flatpak_supported_host() or not shutil.which("flatpak"):
        return

    for remote in _configured_flatpak_remotes():
        if _flatpak_appstream_source_for_remote(remote) is not None:
            continue

        cmd = [
            "flatpak",
            *_flatpak_scope_args(remote["scope"], remote["installation"]),
            "update",
            "--appstream",
            remote["remote"],
        ]

        # With terminal progress enabled, let flatpak's own output through: the
        # metadata download can legitimately take most of the command's timeout
        # and a bare silent wait looks like a stall. Nested call_script rebuilds
        # want that visibility; GUI background refreshes stay silent.
        show_output = _catalog_progress_enabled()
        _progress(
            f"downloading {remote['remote']} Flatpak AppStream metadata "
            "(this can take a while)..."
        )
        try:
            subprocess.run(
                cmd,
                stdout=None if show_output else subprocess.DEVNULL,
                stderr=None if show_output else subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            # AppStream refresh is best-effort. Native metadata and any other
            # already-cached Flatpak installation must remain usable.
            continue


def _flatpak_appstream_sources():
    """Locate locally cached AppStream catalogs for every configured Flatpak remote.

    Every Flatpak remote publishes AppStream metadata at the same per-remote
    location, so the catalog does not need a hardcoded list of supported hubs:
    ``pkg_flat`` installs from whichever remote the entry names.
    """
    if not _flatpak_supported_host():
        return []

    return _flatpak_appstream_sources_from_remotes(
        _configured_flatpak_remotes()
    )


def _load_flatpak_components(generation, *, starter=False, force=False):
    """Parse local Flatpak AppStream catalogs directly into the Rust generation."""
    if not _flatpak_supported_host():
        return []

    sources = list(_flatpak_appstream_sources())
    flatpark_sources = [
        str(source.get("remote", "")).casefold() == "flatpark"
        for source in sources
    ]
    approved_ids = []
    if not starter and any(flatpark_sources):
        approved_ids = flatpark_verified.load_or_refresh(
            FLATPARK_APPROVED_PATH, force=force
        )

    source_keys = []
    now = int(time.time())
    for source, is_flatpark in zip(sources, flatpark_sources):
        source_keys.append(
            f"flatpak:{source['scope']}:{source['installation']}:{source['remote']}:{source['arch']}"
        )
        eol_app_ids = [] if starter else sorted(_flatpak_eol_app_ids(source))
        rust_source = {
            "scope": source.get("scope", ""),
            "installation": source.get("installation", ""),
            "remote": source.get("remote", ""),
            "remote_title": source.get("title", ""),
            "remote_url": source.get("url", ""),
            "arch": source.get("arch", ""),
            "appstream_dir": os.fspath(source.get("appstream_dir", "")),
            "media_baseurl": "",
        }
        if is_flatpark:
            rust_source["flatpark_approved_ids"] = approved_ids
        generation.add_flatpak_source(
            os.fspath(source["xml_path"]),
            json.dumps(rust_source, ensure_ascii=False, separators=(",", ":")),
            eol_app_ids,
            now,
        )
    return sorted(source_keys)


def _path_state(path):
    """Return a cheap metadata signature for one file or directory."""
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _directory_state(path):
    """Return metadata sufficient to detect directory membership changes."""
    path = Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_dir():
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size)


def _source_inventory_default():
    return {
        "schema": 1,
        "native": {"roots": {}},
    }


def _load_source_inventory():
    inventory = _read_json(SOURCE_INVENTORY_PATH, _source_inventory_default())
    if not isinstance(inventory, dict) or inventory.get("schema") != 1:
        return _source_inventory_default()
    native = inventory.get("native")
    if not isinstance(native, dict):
        inventory["native"] = {"roots": {}}
    elif not isinstance(native.get("roots"), dict):
        native["roots"] = {}
    return inventory


def _scan_source_root(root, recursive):
    """Discover source files once and retain only their paths.

    Directory mtimes are tracked separately. A later warm check can therefore
    reuse this file inventory until directory membership changes.
    """
    root = Path(root)
    files = []
    directories = {}

    if not root.exists():
        return {"kind": "missing", "recursive": bool(recursive), "directories": {}, "files": []}

    if root.is_file():
        return {
            "kind": "file",
            "recursive": False,
            "directories": {},
            "files": [str(root)],
        }

    def remember_directory(directory):
        state = _directory_state(directory)
        if state is not None:
            directories[str(directory)] = [state[1], state[2]]

    remember_directory(root)
    try:
        if recursive:
            # os.walk already yields every directory. Tracking each directory's
            # metadata lets us notice additions/removals anywhere below the root
            # without re-running Path.rglob() on an unchanged tree.
            for current, dirnames, filenames in os.walk(root):
                current_path = Path(current)
                remember_directory(current_path)
                for name in filenames:
                    files.append(str(current_path / name))
        else:
            for child in root.iterdir():
                if child.is_file():
                    files.append(str(child))
                elif child.is_dir():
                    # Non-recursive repository directories only need the root
                    # membership mtime; child contents are intentionally ignored.
                    pass
    except OSError:
        pass

    return {
        "kind": "directory",
        "recursive": bool(recursive),
        "directories": directories,
        "files": sorted(set(files)),
    }


def _source_root_inventory_is_current(root, cached):
    """Return True when a cached source inventory can be reused."""
    root = Path(root)
    if not isinstance(cached, dict):
        return False

    kind = cached.get("kind")
    if not root.exists():
        return kind == "missing"

    if root.is_file():
        return kind == "file"

    if not root.is_dir() or kind != "directory":
        return False

    directories = cached.get("directories")
    if not isinstance(directories, dict) or not directories:
        return False

    # A directory mtime changes when an immediate child is added, removed, or
    # renamed. Recursive roots remember every directory from the previous scan,
    # so membership changes anywhere in the tree invalidate only that root.
    for directory, old_state in directories.items():
        state = _directory_state(directory)
        if state is None:
            return False
        try:
            old_mtime, old_size = int(old_state[0]), int(old_state[1])
        except (TypeError, ValueError, IndexError):
            return False
        if state[1] != old_mtime or state[2] != old_size:
            return False

    return True


def _native_source_fingerprint(inventory=None):
    """Fingerprint native AppStream state while avoiding repeated tree discovery.

    Known source trees are persisted separately. On warm checks LinuxToys stats
    the remembered directories/files; Path.rglob()/os.walk is only repeated for
    roots whose directory membership changed.
    """
    if not _native_appstream_supported_host():
        return "unsupported", False

    inventory = inventory if isinstance(inventory, dict) else _source_inventory_default()
    native_inventory = inventory.setdefault("native", {})
    cached_roots = native_inventory.setdefault("roots", {})
    inventory_changed = False

    repo_locations = (
        "/etc/apt/sources.list",
        "/etc/apt/sources.list.d",
        "/etc/yum.repos.d",
        "/etc/dnf/repos.d",
        "/etc/zypp/repos.d",
        "/etc/pacman.conf",
        "/etc/pacman.d",
        "/etc/eopkg",
    )
    appstream_locations = tuple(
        os.fspath(Path(root) / layout)
        for root in _NATIVE_CATALOG_ROOTS
        for layout in ("app-info", "swcatalog")
    ) + ("/usr/share/appdata", "/usr/share/metainfo")

    roots = [(location, False) for location in repo_locations]
    roots.extend((location, True) for location in appstream_locations)

    states = []
    active_keys = set()
    for location, recursive in roots:
        key = f"{int(recursive)}:{location}"
        active_keys.add(key)
        cached = cached_roots.get(key)

        if not _source_root_inventory_is_current(location, cached):
            cached = _scan_source_root(location, recursive)
            cached_roots[key] = cached
            inventory_changed = True

        # Keep discovery/policy in Python, but let Rust perform the hot warm-start
        # metadata stat/hash pass over the already-known inventory.
        states.extend((cached.get("directories") or {}).keys())
        states.extend(cached.get("files") or ())

    stale_keys = set(cached_roots) - active_keys
    if stale_keys:
        for key in stale_keys:
            cached_roots.pop(key, None)
        inventory_changed = True

    return _catalog_rs.source_metadata_fingerprint(states), inventory_changed


def _flatpak_source_fingerprint():
    """Fingerprint configured Flatpak remotes and their cached AppStream data."""
    if not _flatpak_supported_host():
        return "unsupported"

    remotes = _configured_flatpak_remotes()
    sources = _flatpak_appstream_sources_from_remotes(remotes)
    sources_by_remote = {
        (source["scope"], source["installation"], source["remote"]): source
        for source in sources
    }
    states = []
    for remote in remotes:
        source = sources_by_remote.get(
            (remote["scope"], remote["installation"], remote["remote"])
        )
        states.append((
            remote["scope"],
            remote["installation"],
            remote["remote"],
            remote.get("title", ""),
            remote.get("url", ""),
            source["arch"] if source is not None else "",
            _path_state(source["xml_path"]) if source is not None else None,
        ))

    payload = {
        "flatpak": bool(shutil.which("flatpak")),
        "remotes": sorted(states, key=repr),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _snap_source_fingerprint():
    """Fingerprint Snap availability and the local Snap Store metadata snapshot."""
    if not _snap_supported_host():
        return "unavailable"

    state = _path_state(SNAP_CATALOG_PATH)
    if state is None:
        return "missing"

    raw = json.dumps(
        {"snap": True, "snapshot": state},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _source_fingerprints():
    inventory = _load_source_inventory()
    native, inventory_changed = _native_source_fingerprint(inventory)
    result = {
        "native": native,
        "flatpak": _flatpak_source_fingerprint(),
        "flatpark_approved": flatpark_verified.snapshot_fingerprint(
            FLATPARK_APPROVED_PATH
        ),
        "snap": _snap_source_fingerprint(),
        "homebrew": homebrew_catalog.fingerprint(),
    }
    if inventory_changed or not SOURCE_INVENTORY_PATH.is_file():
        _atomic_json_write(SOURCE_INVENTORY_PATH, inventory)
    return result


def _default_state():
    return {
        "schema": CACHE_SCHEMA,
        "complete": False,
        "last_completed": 0,
        "sources": {
            "native": {"complete": False, "updated": 0, "fingerprint": ""},
            "flatpak": {"complete": False, "updated": 0, "fingerprint": ""},
            "flatpark_approved": {"complete": False, "updated": 0, "fingerprint": ""},
            "snap": {"complete": False, "updated": 0, "fingerprint": ""},
            "homebrew": {"complete": False, "updated": 0, "fingerprint": ""},
        },
    }


def get_state():
    state = _read_json(STATE_PATH, _default_state())
    if not isinstance(state, dict) or state.get("schema") != CACHE_SCHEMA:
        return _default_state()
    return state


def load_catalog():
    """Return the last fully published catalog without triggering any work.

    The published JSON remains the on-disk interchange/cache format, but decoding
    is now owned by the Rust catalog backend.
    """
    return list(_catalog_rs.load_appstream_catalog(os.fspath(CATALOG_PATH)))


def cache_needs_refresh(now=None) -> bool:
    now = time.time() if now is None else float(now)
    state = get_state()
    if state.get("starter") or not state.get("complete") or not CATALOG_PATH.is_file() or not EXTENSIONS_PATH.is_file():
        return True

    # The AppImage feed is an independently cached source. A missing or stale
    # snapshot must schedule enrichment even when the main catalog is fresh.
    # Otherwise removing appimage-feed.json never reaches load_or_refresh().
    try:
        feed_age = now - APPIMAGE_CATALOG_PATH.stat().st_mtime
    except OSError:
        return True
    if feed_age >= appimage_catalog.REFRESH_SECONDS:
        return True

    completed = float(state.get("last_completed") or 0)
    if completed <= 0 or now - completed >= CACHE_MAX_AGE:
        return True

    # Refresh early when the installable software universe changed. This is cheap:
    # only repository definitions and local AppStream metadata are stat'ed.
    current = _source_fingerprints()
    sources = state.get("sources", {})
    has_flatpark = any(
        str(source.get("remote", "")).casefold() == "flatpark"
        for source in _flatpak_appstream_sources()
    )
    flatpark_updated = float(
        sources.get("flatpark_approved", {}).get("updated", 0) or 0
    )
    return (
        current["native"] != sources.get("native", {}).get("fingerprint")
        or current["flatpak"] != sources.get("flatpak", {}).get("fingerprint")
        or current["flatpark_approved"]
        != sources.get("flatpark_approved", {}).get("fingerprint")
        or (
            has_flatpark
            and (
                flatpark_updated <= 0
                or now - flatpark_updated >= flatpark_verified.TTL_SECONDS
            )
        )
        or current["snap"] != sources.get("snap", {}).get("fingerprint")
    )


_FLATPAK_PRIMARY_KEYS = frozenset(
    {"ostree", "ublue", "steamos", "dakota", "gnomeos", "kde-linux"}
)


def _starter_seed_source(keys):
    """Return the cold-start seed source for this host.

    ``"flatpak"`` on immutable/Flatpak-first hosts, ``"nix"`` where Nixpkgs is
    the native package source (NixOS and derivatives), and ``"native"``
    everywhere else. The Nix seed is only selected while the subsystem is
    actually usable, so a NixOS host without a working ``nix`` falls back to
    the local AppStream metadata instead of publishing an empty seed.
    """
    if _FLATPAK_PRIMARY_KEYS.intersection(keys):
        return "flatpak"
    if "nixos" in keys:
        try:
            from . import nix_catalog

            if nix_catalog.enabled():
                return "nix"
        except Exception:
            pass
    return "native"


def _build_starter_catalog(status_callback=None):
    """Publish one usable local generation; leave enrichment due for refresh.

    Called under _LOCK by refresh_cache(). Source fingerprinting and metrics
    belong to the enrichment path, not this cold-start seed. Two bounded
    exceptions run here: the ODRS ratings fetch alongside the component load
    so the starter catalog carries review ratings for Featured (featured
    candidates require a rating), and, on NixOS, the nixpkgs snapshot because
    Nix packages are the host's native source. A slow or failed ratings fetch
    publishes unrated; an unavailable Nix snapshot falls back to the local
    native AppStream seed. The enrichment rebuild upgrades the catalog
    afterwards.
    """
    from .compat import get_system_compat_keys

    keys = get_system_compat_keys()
    seed = _starter_seed_source(keys)
    generation = _catalog_rs.AppStreamGeneration(os.fspath(CATALOG_PATH))

    ratings_box = {"value": None, "done": False}

    def fetch_ratings():
        try:
            ratings_box["value"] = _fetch_odrs_ratings()
        finally:
            ratings_box["done"] = True

    ratings_thread = threading.Thread(
        target=fetch_ratings,
        name="linuxtoys-appstream-odrs-starter",
        daemon=True,
    )
    ratings_thread.start()

    if seed == "nix":
        # Nixpkgs is NixOS' installable universe: the native AppStream data
        # there only describes packages that are already installed. Seed the
        # snapshot before publishing so the runtime catalog built from this
        # starter already carries Nix packages. A failed first-boot fetch
        # falls back to the local native seed below.
        from . import nix_catalog

        try:
            seeded = nix_catalog.load_or_refresh() is not None
        except Exception:
            seeded = False
        if not seeded:
            seed = "native"

    if seed == "flatpak":
        _load_flatpak_components(generation, starter=True)
    elif seed == "native":
        _ingest_native_catalog(
            generation,
            show_progress=bool(_catalog_progress_enabled()),
            checkpoint_partial=False,
        )

    # Give the ratings fetch a short window — it usually completes during the
    # component load. A slow fetch publishes unrated and the enrichment rebuild
    # upgrades later. The Nix seed above is the only cold-start step allowed to
    # wait on the network, and only on NixOS where Nixpkgs is the native source.
    ratings_thread.join(3.0)
    ratings = ratings_box["value"]
    if ratings is not None:
        generation.apply_review_summaries(
            json.dumps(ratings, ensure_ascii=False, separators=(",", ":")),
            json.dumps({}, ensure_ascii=False, separators=(",", ":")),
            True,
            False,
        )

    generation.publish_extensions(os.fspath(EXTENSIONS_PATH))
    changed, count = generation.publish(os.fspath(CATALOG_PATH), False)
    try:
        generation.release_buffers()
    except Exception:
        pass
    state = _default_state()
    # Complete means this published generation is usable. Starter separately
    # records that enrichment is still due, including after an interrupted run.
    state.update({"complete": True, "starter": True, "count": int(count)})
    _atomic_json_write(STATE_PATH, state)
    if status_callback:
        status_callback("ready")
    return {"success": True, "changed": bool(changed), "count": int(count), "starter": True}


def refresh_cache(force=False, status_callback=None, *, starter=False):
    """Refresh the AppStream cache synchronously.

    ``starter`` publishes only the host's primary seed source on a cold start:
    native AppStream, local Flatpak AppStream, or the Nixpkgs snapshot on
    NixOS. A subsequent ordinary refresh constructs and publishes the full
    generation.

    Intended to run on a worker thread.  Returns a result dictionary containing
    ``changed``, ``count`` and, on failure, ``error``.  Existing completed data is
    never destroyed by a failed refresh.
    """
    with _LOCK:
        if not force and not cache_needs_refresh():
            if status_callback:
                status_callback("ready")
            # Do not decode the potentially large catalog merely to report a count.
            # A fresh cache needs no catalog contents in this worker at all.
            state = get_state()
            return {
                "success": True,
                "changed": False,
                "count": int(state.get("count") or 0),
            }

        if status_callback:
            status_callback("building")

        generation = None
        try:
            if starter:
                if not CATALOG_PATH.is_file():
                    return _build_starter_catalog(status_callback)
                state = get_state()
                if state.get("starter"):
                    # Resume an interrupted enrichment without blocking startup
                    # on a full build or replacing the usable starter again.
                    if status_callback:
                        status_callback("ready")
                    return {"success": True, "changed": False,
                            "count": int(state.get("count") or 0), "starter": True}

            published_state = _read_json(STATE_PATH, {})
            reuse_previous_entries = (
                isinstance(published_state, dict)
                and published_state.get("schema") == CACHE_SCHEMA
                and published_state.get("complete") is True
            )
            generation = _catalog_rs.AppStreamGeneration(os.fspath(CATALOG_PATH))

            native_packages_changed = False
            if native_catalog.supported():
                try:
                    native_result = native_catalog.load_or_refresh(force=force)
                    native_packages_changed = bool(native_result.get("changed"))
                except Exception as error:
                    logging.warning(
                        "Could not refresh the native package catalog: %s", error
                    )

            ratings_box = {"value": None, "done": False}

            def fetch_ratings():
                try:
                    ratings_box["value"] = _fetch_odrs_ratings()
                finally:
                    ratings_box["done"] = True

            ratings_thread = threading.Thread(
                target=fetch_ratings,
                name="linuxtoys-appstream-odrs",
                daemon=True,
            )
            ratings_thread.start()

            native_supported = _native_appstream_supported_host()
            _progress("reading native AppStream catalogs...")
            if native_supported:
                _ingest_native_catalog(
                    generation,
                    show_progress=bool(_catalog_progress_enabled()),
                    checkpoint_partial=True,
                )

            _refresh_missing_flatpak_appstream()
            _progress("reading Flatpak AppStream catalogs...")
            _flatpak_catalog_sources = _load_flatpak_components(generation, force=force)

            # Snap Store metadata is normalized into the same source-neutral catalog.
            # A failed refresh retains the previous Snap snapshot and never blocks
            # native/Flatpak publication.
            # AppImage community discovery is feed-only: no per-app release calls.
            # A failed fetch uses the last valid snapshot and cannot block AppStream.
            _progress("updating the AppImage discovery feed...")
            appimage_entries_path = appimage_catalog.normalized_entries_path(
                APPIMAGE_CATALOG_PATH, force=force
            )
            if appimage_entries_path is not None:
                generation.add_appimage_file(os.fspath(appimage_entries_path))

            snap_components = []
            if _snap_supported_host():
                _progress("loading Snap Store metadata...")
                snap_components = snap_catalog.load_or_refresh(
                    SNAP_CATALOG_PATH,
                    force=force,
                )
            homebrew_path = homebrew_catalog.cached_path()
            homebrew_complete = not homebrew_catalog.enabled()
            if homebrew_path is not None and homebrew_catalog.enabled():
                try:
                    homebrew_complete = bool(generation.add_homebrew(
                        os.fspath(homebrew_path), homebrew_catalog.linux_arch()))
                except Exception as error:
                    logging.warning("Could not load Homebrew metadata: %s", error)
            snap_ratings = None
            if snap_components:
                generation.add_snap(snap_components)
                snap_ids = sorted({
                    str(item.get("snap_id") or "").strip()
                    for item in snap_components
                    if isinstance(item, dict) and str(item.get("snap_id") or "").strip()
                })
                if snap_ids:
                    try:
                        fetched = _catalog_rs.snap_bulk_ratings(snap_ids)
                        if isinstance(fetched, dict) and not fetched.get("_error"):
                            snap_ratings = fetched
                    except Exception:
                        snap_ratings = None

            _progress("fetching review ratings...")
            ratings_thread.join()
            ratings = ratings_box["value"]
            generation.apply_review_summaries(
                json.dumps(ratings or {}, ensure_ascii=False, separators=(",", ":")),
                json.dumps(snap_ratings or {}, ensure_ascii=False, separators=(",", ":")),
                ratings is not None,
                snap_ratings is not None,
            )

            _progress("publishing the AppStream catalog...")
            generation.publish_extensions(os.fspath(EXTENSIONS_PATH))
            changed, published_count = generation.publish(
                os.fspath(CATALOG_PATH),
                reuse_previous_entries,
            )

            now = int(time.time())
            state = _default_state()
            state.update({"complete": True, "last_completed": now, "count": int(published_count)})
            # Capture fingerprints only after the successful build so the state
            # describes the exact environment represented by the published catalog.
            fingerprints = _source_fingerprints()
            state["sources"]["native"] = {
                "complete": True,
                "updated": now,
                "fingerprint": fingerprints["native"],
            }
            state["sources"]["flatpak"] = {
                "complete": True,
                "updated": now,
                "fingerprint": fingerprints["flatpak"],
            }
            state["sources"]["flatpark_approved"] = {
                "complete": True,
                "updated": now,
                "fingerprint": fingerprints["flatpark_approved"],
            }
            state["sources"]["snap"] = {
                "complete": True,
                "updated": now,
                "fingerprint": fingerprints["snap"],
            }
            state["sources"]["homebrew"] = {
                "complete": homebrew_complete, "updated": now,
                "fingerprint": fingerprints["homebrew"],
            }
            _atomic_json_write(STATE_PATH, state)

            try:
                PARTIAL_PATH.unlink()
            except FileNotFoundError:
                pass

            if status_callback:
                status_callback("ready")
            _progress(f"AppStream catalog ready ({int(published_count)} components).")
            return {
                "success": True,
                "changed": bool(changed or native_packages_changed),
                "count": int(published_count),
            }
        except Exception as error:
            # The published catalog/state were never invalidated, so a failed delta
            # leaves the last complete catalog authoritative. The partial checkpoint
            # is retained only as diagnostic/resume-friendly working state.
            if status_callback:
                status_callback("error")
            _progress(f"AppStream catalog refresh failed: {error}")
            return {
                "success": False,
                "changed": False,
                "count": int(get_state().get("count") or 0),
                "error": str(error),
            }
        finally:
            if generation is not None:
                try:
                    generation.release_buffers()
                except Exception:
                    pass
            trim_heap()


def _published_homebrew_matches(homebrew_path, arch):
    """Compare the runtime Homebrew binary with published install counts.

    Runs entirely in Rust/off-GIL and streams the published catalog, avoiding
    loading a second copy of the full catalog generation just to answer an
    unchanged-source no-op refresh.
    """
    matcher = getattr(
        _catalog_rs.AppStreamGeneration, "homebrew_catalog_matches", None
    )
    if matcher is None:
        return False
    try:
        return bool(matcher(
            os.fspath(CATALOG_PATH),
            os.fspath(homebrew_path),
            str(arch),
        ))
    except Exception:
        return False


def refresh_homebrew_cache(force=False):
    """Refresh only the optional source; call from a background worker.

    Serialize publication with AppStream, preserve all other sources/extensions,
    and leave the starter/enrichment state untouched.
    """
    if not homebrew_catalog.enabled():
        return {"success": True, "changed": False}
    with _LOCK:
        source = get_state().get("sources", {}).get("homebrew", {})
        generation = None
        try:
            path = homebrew_catalog.load_or_refresh(force=force)
            if path is None or not homebrew_catalog.enabled():
                return {"success": False, "changed": False}
            homebrew_catalog.refresh_popularity(force=force)
            fingerprint = homebrew_catalog.fingerprint()
            if (not force and source.get("complete")
                    and source.get("fingerprint") == fingerprint
                    and not homebrew_catalog.needs_refresh()
                    and _published_homebrew_matches(path, homebrew_catalog.linux_arch())):
                return {"success": True, "changed": False}
            generation = _catalog_rs.AppStreamGeneration(os.fspath(CATALOG_PATH))
            # Even a current published generation must validate/repair the
            # source binary. The Rust loader rebuilds empty or corrupt files.
            source_count = generation.add_homebrew(os.fspath(path), homebrew_catalog.linux_arch())
            if not source_count:
                return {"success": False, "changed": False, "error": "No usable Linux formulae"}
            if (not force and source.get("complete")
                    and source.get("fingerprint") == homebrew_catalog.fingerprint()
                    and generation.previous_source_count("homebrew") > 0
                    and generation.homebrew_popularity_matches_previous()
                    and not homebrew_catalog.needs_refresh()):
                return {"success": True, "changed": False}
            generation.retain_other_sources("homebrew")
            if not homebrew_catalog.enabled():
                return {"success": False, "changed": False}
            changed, count = generation.publish(os.fspath(CATALOG_PATH), False)
            state = get_state()
            state["count"] = int(count)
            state.setdefault("sources", {})["homebrew"] = {
                "complete": True, "updated": int(time.time()),
                "fingerprint": homebrew_catalog.fingerprint(),
            }
            _atomic_json_write(STATE_PATH, state)
            return {"success": True, "changed": bool(changed)}
        except Exception as error:
            logging.warning("Homebrew catalog refresh failed: %s", error)
            return {"success": False, "changed": False, "error": str(error)}
        finally:
            if generation is not None:
                try:
                    generation.release_buffers()
                except Exception:
                    pass
            trim_heap()


def _extensions_index():
    """Return the parsed extensions catalog indexed by parent/source identity.

    The app page resolves one app's extensions every time it opens. Parsing the
    ~350 KB catalog on every open costs a few milliseconds on the GTK thread;
    memoize the index by the file's (path, mtime, size) instead.
    """
    try:
        stat = os.stat(EXTENSIONS_PATH)
        state = (os.fspath(EXTENSIONS_PATH), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}, None
    with _LOCK:
        cached = _EXTENSIONS_INDEX_CACHE.get("state")
        if cached == state and _EXTENSIONS_INDEX_CACHE.get("index") is not None:
            return _EXTENSIONS_INDEX_CACHE["index"], state
    try:
        payload = _read_json(EXTENSIONS_PATH, [])
    except (OSError, ValueError, TypeError):
        return {}, state
    index: dict[tuple[str, str, str, str], list[dict]] = {}
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            key = (
                str(item.get("parent_id") or "").strip(),
                str(item.get("flatpak_scope") or "").strip(),
                str(item.get("flatpak_installation") or "").strip(),
                str(item.get("flatpak_remote") or "").strip(),
            )
            index.setdefault(key, []).append(item)
    with _LOCK:
        _EXTENSIONS_INDEX_CACHE["state"] = state
        _EXTENSIONS_INDEX_CACHE["index"] = index
    return index, state


_EXTENSIONS_INDEX_CACHE: dict = {"state": None, "index": None}


def get_flatpak_extensions(info):
    """Return extensions belonging to the selected Flatpak source/app."""
    if not isinstance(info, dict) or info.get("appstream_source") != "flatpak":
        return []
    app_id = str(info.get("appstream_id") or info.get("package-name") or "").strip()
    if app_id.endswith(".desktop"):
        app_id = app_id[:-8]
    scope = str(info.get("flatpak_scope") or "").strip()
    installation = str(info.get("flatpak_installation") or "").strip()
    remote = str(info.get("flatpak_remote") or info.get("appstream_origin") or "").strip()
    index, state = _extensions_index()
    if state is None:
        return []
    return [
        dict(item) for item in index.get((app_id, scope, installation, remote), ())
    ]


def installed_flatpak_extension_refs(info):
    """Return installed runtime refs for the selected Flatpak installation."""
    if not isinstance(info, dict) or info.get("appstream_source") != "flatpak":
        return set()
    cmd = ["flatpak"]
    scope = str(info.get("flatpak_scope") or "").strip()
    installation = str(info.get("flatpak_installation") or "").strip()
    if scope == "user":
        cmd.append("--user")
    elif installation and installation != "default":
        cmd.append(f"--installation={installation}")
    else:
        cmd.append("--system")
    cmd += ["list", "--runtime", "--columns=ref"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=8, check=False)
    except (OSError, subprocess.SubprocessError):
        return set()
    if result.returncode != 0:
        return set()
    refs = set()
    for line in result.stdout.splitlines():
        ref = line.strip()
        if not ref:
            continue

        # `flatpak list --columns=ref` normally prints the compact form
        #   org.example.Extension/x86_64/stable
        # while AppStream <bundle type="flatpak"> values use the canonical
        #   runtime/org.example.Extension/x86_64/stable
        # form. Extensions are runtimes, so retain both spellings. This also
        # keeps the lookup tolerant of Flatpak versions that already include
        # the ref kind in their output.
        refs.add(ref)
        if ref.startswith("runtime/"):
            refs.add(ref[len("runtime/"):])
        elif ref.startswith("app/"):
            refs.add(ref[len("app/"):])
        else:
            refs.add(f"runtime/{ref}")

    return refs
