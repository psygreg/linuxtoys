"""Plain-language privacy and permission facts for Flatpak app pages.

Flatpak stores the information displayed by Flathub and FlatPark inside the
remote's ``metadata`` INI document (``flatpak remote-info --show-metadata``).
This module is intentionally UI-free so app-page presentation can stay in the
native GTK helper.
"""

from __future__ import annotations

import configparser
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlparse


@dataclass(frozen=True)
class FilesystemGrant:
    path: str
    read_only: bool


@dataclass(frozen=True)
class FlatpakPermissions:
    shared: frozenset[str]
    sockets: frozenset[str]
    devices: frozenset[str]
    filesystems: tuple[FilesystemGrant, ...]
    persistent: bool
    features: frozenset[str]
    session_bus: Mapping[str, str]
    system_bus: Mapping[str, str]


@dataclass(frozen=True)
class DirectoryAccess:
    title_key: str
    title: str
    read_only: bool


@dataclass(frozen=True)
class PermissionRow:
    key: str
    icon_name: str
    level: int
    title_key: str
    title: str
    detail_key: str
    detail: str
    params: Mapping[str, str] = field(default_factory=dict)
    directories: tuple[DirectoryAccess, ...] = ()


# ---------------------------------------------------------------------------
# Translation fallbacks and catalog
# ---------------------------------------------------------------------------

FIXED_TEXT: dict[str, str] = {
    "app_page_privacy_title": "Privacy & permissions",
    "app_page_privacy_source": "A warning here does not necessarily mean the app is unsafe. Consider what the app is supposed to do.",
    "app_page_privacy_action_view": "view",
    "app_page_privacy_action_edit": "view and change",
    "app_page_privacy_folder_detail": "Can {action} files kept in this folder.",
    "app_page_privacy_directories_title": "Folders this app can access",
    "app_page_privacy_directories_write_title": "Folders this app can change",
    "app_page_privacy_directories_read_title": "Folders this app can only view",
    "app_page_privacy_directories_detail_edit": "Can view and change files in these folders:",
    "app_page_privacy_directories_detail_view": "Can only view files in these folders:",
}

# key -> (icon, level, title, detail_template)
ROW_CATALOG: dict[str, tuple[str, int, str, str]] = {
    "no_internet": (
        "network-offline-symbolic", 0, "No internet access",
        "This app cannot connect to the internet on its own.",
    ),
    "internet": (
        "network-wireless-symbolic", 1, "Internet access",
        "Can send and receive information over the internet and local networks.",
    ),
    "screen_capture": (
        "camera-photo-symbolic", 2, "Your screen",
        "Can take screenshots or record what you see on screen.",
    ),
    "passwords_keys": (
        "security-high-symbolic", 2, "Passwords and keys",
        "Can ask your password manager for saved passwords and security keys.",
    ),
    "host_commands": (
        "utilities-terminal-symbolic", 2, "Programs outside protection",
        "Can start and control other programs with full access to your computer.",
    ),
    "files_all": (
        "drive-harddisk-symbolic", 2, "All your files",
        "Can {action} files anywhere on your computer.",
    ),
    "files_home": (
        "user-home-symbolic", 2, "Your home folder",
        "Can {action} your personal files and folders.",
    ),
    "files_system": (
        "drive-harddisk-system-symbolic", 2, "System files",
        "Can {action} operating system files.",
    ),
    "folder_downloads": (
        "folder-download-symbolic", 0, "Downloads",
        "app_page_privacy_folder_detail",
    ),
    "folder_documents": (
        "folder-documents-symbolic", 0, "Documents",
        "app_page_privacy_folder_detail",
    ),
    "folder_pictures": (
        "folder-pictures-symbolic", 0, "Pictures",
        "app_page_privacy_folder_detail",
    ),
    "folder_videos": (
        "folder-videos-symbolic", 0, "Videos",
        "app_page_privacy_folder_detail",
    ),
    "folder_music": (
        "folder-music-symbolic", 0, "Music",
        "app_page_privacy_folder_detail",
    ),
    "folder_desktop": (
        "folder-desktop-symbolic", 0, "Desktop",
        "app_page_privacy_folder_detail",
    ),
    "folder_public": (
        "folder-publicshare-symbolic", 0, "Shared folder",
        "app_page_privacy_folder_detail",
    ),
    "folder_templates": (
        "folder-templates-symbolic", 0, "Templates",
        "app_page_privacy_folder_detail",
    ),
    "other_settings": (
        "emblem-system-symbolic", 1, "Other apps' settings",
        "Can {action} settings stored by other apps.",
    ),
    "other_data": (
        "emblem-system-symbolic", 1, "Other apps' saved data",
        "Can {action} data saved by other apps.",
    ),
    "network_folders": (
        "folder-remote-symbolic", 1, "Network folders",
        "Can {action} shared folders and network locations.",
    ),
    "custom_location": (
        "folder-symbolic", 1, "Selected location",
        "Can {action} files at this location: {path}",
    ),
    "saved_data": (
        "folder-symbolic", 0, "Saved app data",
        "Can keep its files in a private folder after it closes.",
    ),
    "legacy_display": (
        "video-display-symbolic", 1, "Older screen access",
        "Uses an older display method that gives less separation from other apps.",
    ),
    "display": (
        "video-display-symbolic", 0, "Screen and input",
        "Shows windows on your screen and receives keyboard and mouse input.",
    ),
    "direct_av": (
        "camera-web-symbolic", 2, "Audio, video and screen",
        "Can use cameras, microphones and capture your screen without asking.",
    ),
    "audio_microphone": (
        "audio-input-microphone-symbolic", 1, "Sound and microphone",
        "Can play sound and listen through your microphone without asking.",
    ),
    "devices_all": (
        "preferences-system-symbolic", 2, "Connected devices",
        "Can use cameras, microphones, USB devices and other connected hardware "
        "without asking.",
    ),
    "usb_devices": (
        "drive-removable-media-usb-symbolic", 1, "USB devices",
        "Can use USB devices connected to your computer.",
    ),
    "input_devices": (
        "input-gaming-symbolic", 1, "Input devices",
        "Can read game controllers, drawing tablets and similar devices.",
    ),
    "bluetooth": (
        "bluetooth-symbolic", 1, "Bluetooth",
        "Can connect to and use Bluetooth devices.",
    ),
    "ssh_keys": (
        "utilities-terminal-symbolic", 1, "SSH keys",
        "Can use your SSH keys to connect to other computers.",
    ),
    "gpg_keys": (
        "security-high-symbolic", 1, "Encryption keys",
        "Can use your personal encryption keys to sign and decrypt data.",
    ),
    "smart_cards": (
        "auth-smartcard-symbolic", 1, "Smart cards",
        "Can use connected smart cards and security tokens.",
    ),
    "system_services": (
        "emblem-system-symbolic", 2, "System services",
        "Can communicate with system services that can view or change your "
        "computer.",
    ),
    "user_accounts": (
        "system-users-symbolic", 1, "User accounts",
        "Can view account details or change how you sign in.",
    ),
    "location": (
        "find-location-symbolic", 1, "Your location",
        "Can ask for your current location.",
    ),
    "network_settings": (
        "preferences-system-network-symbolic", 1, "Network settings",
        "Can view or change your network connections.",
    ),
    "other_apps": (
        "application-x-executable-symbolic", 0, "Other desktop apps",
        "Can communicate with other programs on your desktop.",
    ),
    "other_apps_broad": (
        "application-x-executable-symbolic", 1, "Other desktop apps",
        "Can communicate with other programs on your desktop, including services "
        "that keep personal data.",
    ),
    "shared_apps": (
        "emblem-system-symbolic", 0, "Works with other apps",
        "Can exchange information directly with other programs on your computer.",
    ),
    "no_extra": (
        "emblem-ok-symbolic", 0, "No extra access requested",
        "This app stays separated from your files, devices and the internet.",
    ),
}

ROW_ORDER = (
    "no_internet", "internet", "screen_capture", "passwords_keys",
    "host_commands", "files_all", "files_home", "files_system",
    "directories_write", "directories_read", "directories",
    "folder_downloads", "folder_documents", "folder_pictures",
    "folder_videos", "folder_music", "folder_desktop", "folder_public",
    "folder_templates", "other_settings", "other_data", "network_folders",
    "custom_location", "saved_data", "legacy_display", "display", "direct_av",
    "audio_microphone", "devices_all", "usb_devices", "input_devices",
    "bluetooth", "ssh_keys", "gpg_keys", "smart_cards", "system_services",
    "user_accounts", "location", "network_settings", "other_apps",
    "other_apps_broad", "shared_apps", "no_extra",
)

FOLDER_XDG_MAP: dict[str, str] = {
    "xdg-download": "folder_downloads",
    "xdg-documents": "folder_documents",
    "xdg-pictures": "folder_pictures",
    "xdg-videos": "folder_videos",
    "xdg-music": "folder_music",
    "xdg-desktop": "folder_desktop",
    "xdg-public-share": "folder_public",
    "xdg-templates": "folder_templates",
}

BENIGN_BUS_PREFIXES = (
    "org.freedesktop.portal.",
    "org.freedesktop.impl.portal.",
)

BENIGN_BUS_NAMES = frozenset({
    "org.freedesktop.notifications",
    "org.freedesktop.screensaver",
    "org.freedesktop.powermanagement",
    "org.freedesktop.dbus",
    "org.freedesktop.reservedevice1",
    "org.freedesktop.upower",
    "org.freedesktop.login1",
    "org.freedesktop.avahi",
    "org.freedesktop.filemanager1",
    "org.mpris.mediaplayer2",
    "org.kde.kglobalsettings",
    "org.kde.kconfig.notify",
    "org.kde.statusnotifierwatcher",
    "org.kde.statusnotifieritem",
    "org.canonical.appmenu.registrar",
    "com.canonical.appmenu",
    "org.gnome.shell",
    "org.gnome.settingsdaemon",
})


def _title_key(key: str) -> str:
    return f"app_page_privacy_{key}_title"


def _detail_key(key: str) -> str:
    if key.startswith("folder_") and key in FOLDER_XDG_MAP.values():
        return "app_page_privacy_folder_detail"
    return f"app_page_privacy_{key}_detail"


def _split_list(value: str) -> list[str]:
    return [part.strip() for part in value.split(";") if part.strip()]


def _normalize_fs_path(path: str) -> str:
    value = path.strip()
    if value == "~":
        return "home"
    if value.startswith("~/"):
        value = "home/" + value[2:]
    if value != "/":
        value = value.rstrip("/")
    return value


def _normalize_modifiers(parts: list[str]) -> set[str]:
    return {part.strip().casefold() for part in parts if part.strip()}


# ---------------------------------------------------------------------------
# Metadata and origin detection
# ---------------------------------------------------------------------------

def supported_remote(info: Mapping[str, object]) -> tuple[str, str] | None:
    """Return ``(key, display_name)`` for Flathub/FlatPark Flatpak entries."""
    if str(info.get("appstream_source") or "").strip().casefold() != "flatpak":
        return None

    remote = str(info.get("flatpak_remote") or "").strip().casefold()
    if remote == "flathub":
        return ("flathub", "Flathub")
    if remote == "flatpark":
        return ("flatpark", "FlatPark")

    for field_name in ("flatpak_remote_url", "repo"):
        raw_url = str(info.get(field_name) or "").strip()
        if not raw_url:
            continue
        if raw_url[:4].casefold() == "oci+":
            raw_url = raw_url[4:]
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").casefold().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if host == "flathub.org":
            return ("flathub", "Flathub")
        if host == "flatpark.org":
            return ("flatpark", "FlatPark")
    return None


def parse_metadata(text: str) -> FlatpakPermissions | None:
    """Parse ``flatpak remote-info --show-metadata`` into structured grants."""
    if not isinstance(text, str) or not text.strip():
        return None
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    try:
        parser.read_string(text)
    except configparser.Error:
        return None
    if not parser.sections():
        return None

    def values(section: str, option: str) -> list[str]:
        if not parser.has_section(section) or not parser.has_option(section, option):
            return []
        return _split_list(parser.get(section, option, fallback=""))

    shared = frozenset(v.casefold() for v in values("Context", "shared"))
    sockets = frozenset(v.casefold() for v in values("Context", "sockets"))
    devices = frozenset(v.casefold() for v in values("Context", "devices"))
    features = frozenset(v.casefold() for v in values("Context", "features"))
    persistent = bool(values("Context", "persistent"))

    grants: list[FilesystemGrant] = []
    for item in values("Context", "filesystems"):
        pieces = item.split(":")
        raw_path = pieces[0].strip()
        if not raw_path:
            continue
        modifiers = _normalize_modifiers(pieces[1:])
        if "reset" in modifiers:
            continue
        if raw_path.startswith("~/"):
            normalized = "home/" + raw_path[2:]
        else:
            normalized = _normalize_fs_path(raw_path)
        if not normalized:
            continue
        read_only = "ro" in modifiers and "rw" not in modifiers
        grants.append(FilesystemGrant(path=normalized, read_only=read_only))

    def bus_policy(section: str) -> dict[str, str]:
        policy: dict[str, str] = {}
        if not parser.has_section(section):
            return policy
        for name, raw_value in parser.items(section, raw=True):
            key = str(name).strip()
            value = str(raw_value).strip().casefold()
            if key and value:
                policy[key] = value
        return policy

    return FlatpakPermissions(
        shared=shared,
        sockets=sockets,
        devices=devices,
        filesystems=tuple(grants),
        persistent=persistent,
        features=features,
        session_bus=bus_policy("Session Bus Policy"),
        system_bus=bus_policy("System Bus Policy"),
    )


# ---------------------------------------------------------------------------
# Permission explanation
# ---------------------------------------------------------------------------

def describe_permissions(metadata: FlatpakPermissions) -> list[PermissionRow]:
    """Turn raw Flatpak permissions into understandable, prioritized rows."""
    rows: dict[str, PermissionRow] = {}

    def add(
        key: str,
        *,
        level: int | None = None,
        params: Mapping[str, str] | None = None,
        dedupe_key: str | None = None,
        action: str | None = None,
    ) -> None:
        icon, default_level, title, detail_template = ROW_CATALOG[key]
        row_level = default_level if level is None else level
        row_params = dict(params or {})
        if action is not None:
            row_params["action"] = action
        elif "{action}" in detail_template:
            row_params["action"] = (
                "app_page_privacy_action_edit"
                if row_level > 0
                else "app_page_privacy_action_view"
            )
        detail_key = _detail_key(key)
        detail = FIXED_TEXT[detail_key] if detail_key in FIXED_TEXT else detail_template
        candidate = PermissionRow(
            key=key,
            icon_name=icon,
            level=row_level,
            title_key=_title_key(key),
            title=title,
            detail_key=detail_key,
            detail=detail,
            params=row_params,
        )
        store_key = dedupe_key or key
        previous = rows.get(store_key)
        if previous is None or candidate.level > previous.level:
            rows[store_key] = candidate

    shared = metadata.shared
    sockets = metadata.sockets
    devices = metadata.devices

    if "network" in shared:
        add("internet")
    if "ipc" in shared:
        add("shared_apps")

    if "x11" in sockets or "fallback-x11" in sockets:
        add("legacy_display")
    elif "wayland" in sockets:
        add("display")

    has_pipewire = "pipewire" in sockets
    if has_pipewire:
        add("direct_av")
    if "pulseaudio" in sockets and not has_pipewire:
        add("audio_microphone")

    if "session-bus" in sockets:
        add("other_apps_broad")
    if "system-bus" in sockets:
        add("system_services")
    if "ssh-auth" in sockets:
        add("ssh_keys")
    if "gpg" in sockets or "gpg-agent" in sockets:
        add("gpg_keys")
    if "pcsc" in sockets:
        add("smart_cards")

    if "all" in devices or "host" in devices:
        add("devices_all")
    else:
        if "usb" in devices:
            add("usb_devices")
        if "input" in devices:
            add("input_devices")

    grants = metadata.filesystems
    host_grants = [g for g in grants if g.path in ("host", "/")]
    if host_grants:
        read_only = all(g.read_only for g in host_grants)
        add(
            "files_all",
            level=1 if read_only else 2,
            action=(
                "app_page_privacy_action_view" if read_only
                else "app_page_privacy_action_edit"
            ),
        )

    home_grants = [g for g in grants if g.path == "home"]
    system_grants = [g for g in grants if g.path in ("host-os", "host-etc")]
    suppress_folders = bool(home_grants)

    for grant in home_grants:
        add(
            "files_home",
            level=1 if grant.read_only else 2,
            action=(
                "app_page_privacy_action_view" if grant.read_only
                else "app_page_privacy_action_edit"
            ),
        )
    for grant in system_grants:
        add(
            "files_system",
            level=1 if grant.read_only else 2,
            action=(
                "app_page_privacy_action_view" if grant.read_only
                else "app_page_privacy_action_edit"
            ),
        )

    directory_access: dict[str, DirectoryAccess] = {}

    def add_directory(title_key: str, title: str, read_only: bool) -> None:
        store_key = title_key or title
        previous = directory_access.get(store_key)
        if previous is None:
            directory_access[store_key] = DirectoryAccess(title_key, title, read_only)
        elif previous.read_only and not read_only:
            directory_access[store_key] = DirectoryAccess(title_key, title, False)

    for grant in grants:
        path = grant.path
        if path in ("host", "/", "home", "host-os", "host-etc"):
            continue
        action = (
            "app_page_privacy_action_view" if grant.read_only
            else "app_page_privacy_action_edit"
        )
        level = 0 if grant.read_only else 1

        if path == "xdg-run/pipewire-0":
            add("direct_av")
            continue
        if path in FOLDER_XDG_MAP:
            if suppress_folders:
                continue
            folder_key = FOLDER_XDG_MAP[path]
            add_directory(
                _title_key(folder_key),
                ROW_CATALOG[folder_key][2],
                grant.read_only,
            )
            continue
        if path == "xdg-config":
            if suppress_folders:
                continue
            add("other_settings", action=action)
            continue
        if path == "xdg-data":
            if suppress_folders:
                continue
            add("other_data", action=action)
            continue
        if path == "xdg-cache":
            continue
        if (
            path in ("xdg-run/gvfs", "xdg-run/gvfsd")
            or path.startswith("xdg-run/gvfs/")
        ):
            if suppress_folders:
                continue
            add("network_folders", action=action)
            continue
        if suppress_folders and (
            path.startswith("home/") or str(path).startswith("~/")
        ):
            continue

        if path.startswith("home/"):
            display_path = "~/" + path[len("home/"):]
        else:
            display_path = path
        add_directory("", display_path, grant.read_only)

    if directory_access:
        entries = tuple(directory_access.values())
        writable_entries = tuple(entry for entry in entries if not entry.read_only)
        readonly_entries = tuple(entry for entry in entries if entry.read_only)
        if writable_entries:
            rows["directories_write"] = PermissionRow(
                key="directories_write",
                icon_name="folder-symbolic",
                level=1,
                title_key="app_page_privacy_directories_write_title",
                title=FIXED_TEXT["app_page_privacy_directories_write_title"],
                detail_key="app_page_privacy_directories_detail_edit",
                detail=FIXED_TEXT["app_page_privacy_directories_detail_edit"],
                directories=writable_entries,
            )
        if readonly_entries:
            rows["directories_read"] = PermissionRow(
                key="directories_read",
                icon_name="folder-symbolic",
                level=0,
                title_key="app_page_privacy_directories_read_title",
                title=FIXED_TEXT["app_page_privacy_directories_read_title"],
                detail_key="app_page_privacy_directories_detail_view",
                detail=FIXED_TEXT["app_page_privacy_directories_detail_view"],
                directories=readonly_entries,
            )

    if metadata.persistent:
        add("saved_data")
    if "bluetooth" in metadata.features:
        add("bluetooth")

    def classify_bus_name(name: str) -> str | None:
        folded = name.casefold()
        if "org.freedesktop.secrets" in folded:
            return "passwords_keys"
        if "org.kde.kwalletd" in folded or "org.gnome.keyring" in folded:
            return "passwords_keys"
        if folded in ("org.freedesktop.flatpak", "org.freedesktop.portal.flatpak"):
            return "host_commands"
        if "screenshot" in folded or "screencast" in folded:
            return "screen_capture"
        if folded == "org.freedesktop.geoclue2":
            return "location"
        if folded == "org.freedesktop.accounts":
            return "user_accounts"
        if folded in ("org.freedesktop.networkmanager", "org.freedesktop.modemmanager1"):
            return "network_settings"
        if folded.startswith("org.bluez"):
            return "bluetooth"
        if folded.startswith("org.gtk.vfs"):
            return "network_folders"
        if folded in (
            "org.freedesktop.systemd1",
            "org.freedesktop.policykit1",
            "org.freedesktop.packagekit",
        ):
            return "system_services"
        return None

    def is_benign(name: str) -> bool:
        folded = name.casefold()
        if folded in BENIGN_BUS_NAMES:
            return True
        return any(folded.startswith(prefix) for prefix in BENIGN_BUS_PREFIXES)

    if "session-bus" not in sockets:
        for name, policy in metadata.session_bus.items():
            if policy != "talk":
                continue
            classification = classify_bus_name(name)
            if classification is not None:
                add(classification)
            elif not is_benign(name):
                add("other_apps")

    if "system-bus" not in sockets:
        for name, policy in metadata.system_bus.items():
            if policy != "talk":
                continue
            classification = classify_bus_name(name)
            if classification is not None:
                add(classification)
            elif not is_benign(name):
                add("system_services")

    if not rows:
        add("no_extra")
    elif "internet" not in rows:
        add("no_internet")

    order = {key: index for index, key in enumerate(ROW_ORDER)}
    result = sorted(
        rows.values(),
        key=lambda row: (order.get(row.key, len(order)), row.params.get("path", "")),
    )
    return result[:64]


# ---------------------------------------------------------------------------
# Fetching and localization
# ---------------------------------------------------------------------------

def _app_request_id(info: Mapping[str, object]) -> str:
    value: object = info.get("flatpak_ref")
    if not value:
        value = info.get("appstream_id")
    if not value:
        value = info.get("package-name") or info.get("package_name")
    if isinstance(value, (list, tuple)):
        value = next((str(item).strip() for item in value if str(item).strip()), "")
    if not value:
        value = info.get("id") or ""
    request = str(value).strip()
    if request.casefold().endswith(".desktop"):
        request = request[:-8]
    return request


def fetch_notice(info: Mapping[str, object], runner=None) -> dict | None:
    """Run ``flatpak remote-info --show-metadata`` and summarize the notice."""
    remote_info = supported_remote(info)
    if remote_info is None:
        return None
    remote_key, remote_label = remote_info
    remote_name = str(info.get("flatpak_remote") or "").strip()
    if not remote_name:
        return None
    request = _app_request_id(info)
    if not request:
        return None

    args = ["flatpak"]
    scope = str(info.get("flatpak_scope") or "").strip().casefold()
    if scope == "user":
        args.append("--user")
    else:
        installation = str(info.get("flatpak_installation") or "").strip()
        if installation and installation.casefold() != "default":
            args.append(f"--installation={installation}")
        else:
            args.append("--system")
    args.append("remote-info")
    arch = str(info.get("flatpak_arch") or "").strip()
    if arch:
        args.append(f"--arch={arch}")
    args.extend(["--show-metadata", remote_name, request])

    run = runner or subprocess.run
    try:
        completed = run(
            args, capture_output=True, text=True, timeout=8, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    output = completed.stdout
    if output is None:
        return None
    if isinstance(output, bytes):
        output = output.decode("utf-8", "replace")
    if not str(output).strip():
        return None
    permissions = parse_metadata(str(output))
    if permissions is None:
        return None
    rows = describe_permissions(permissions)
    if len(rows) > 64:
        rows = rows[:64]
    return {
        "remote": remote_key,
        "remote_label": remote_label,
        "metadata": permissions,
        "rows": rows,
    }


def _resolve_params(text: str, params: Mapping[str, str], translations: Mapping[str, str]) -> str:
    result = text
    for name, value in params.items():
        if value == "app_page_privacy_action_view":
            replacement = str(
                translations.get(value, FIXED_TEXT[value]) or FIXED_TEXT[value]
            )
        elif value == "app_page_privacy_action_edit":
            replacement = str(
                translations.get(value, FIXED_TEXT[value]) or FIXED_TEXT[value]
            )
        else:
            replacement = str(value)
        result = result.replace("{" + name + "}", replacement)
    return result


def localize_notice(
    payload: Mapping[str, object], translations: Mapping[str, str]
) -> dict:
    """Resolve a fetched payload into translated strings for the GTK notice."""
    title = str(
        translations.get("app_page_privacy_title", FIXED_TEXT["app_page_privacy_title"])
        or FIXED_TEXT["app_page_privacy_title"]
    )
    source_template = str(
        translations.get(
            "app_page_privacy_source", FIXED_TEXT["app_page_privacy_source"]
        )
        or FIXED_TEXT["app_page_privacy_source"]
    )
    remote_label = str(payload.get("remote_label") or "").strip()
    source = source_template.replace("{remote}", remote_label)

    localized_rows: list[dict[str, object]] = []
    raw_rows = payload.get("rows") or ()
    for row in raw_rows:
        raw_directories = ()
        if isinstance(row, PermissionRow):
            row_key = row.key
            row_title_key = row.title_key
            row_title_fallback = row.title
            row_detail_key = row.detail_key
            row_detail_fallback = row.detail
            row_params = row.params
            icon_name = row.icon_name
            level = row.level
            raw_directories = row.directories
        elif isinstance(row, Mapping):
            key = str(row.get("key") or "")
            row_key = key
            row_title_key = str(row.get("title_key") or _title_key(key))
            row_title_fallback = str(row.get("title") or "")
            row_detail_key = str(row.get("detail_key") or _detail_key(key))
            row_detail_fallback = str(row.get("detail") or "")
            raw_params = row.get("params") or {}
            row_params = (
                {str(k): str(v) for k, v in raw_params.items()}
                if isinstance(raw_params, Mapping)
                else {}
            )
            icon_name = str(row.get("icon_name") or "dialog-information-symbolic")
            try:
                level = max(0, min(2, int(row.get("level", 0) or 0)))
            except (TypeError, ValueError):
                level = 0
            raw_directories = row.get("directories") or ()
        else:
            continue

        localized_title = str(
            translations.get(row_title_key, row_title_fallback) or row_title_fallback
        )
        if raw_directories:
            edit_labels: list[str] = []
            view_labels: list[str] = []
            for entry in raw_directories:
                if isinstance(entry, DirectoryAccess):
                    entry_title_key = entry.title_key
                    entry_title = entry.title
                    entry_read_only = entry.read_only
                elif isinstance(entry, Mapping):
                    entry_title_key = str(entry.get("title_key") or "")
                    entry_title = str(entry.get("title") or "")
                    entry_read_only = bool(entry.get("read_only"))
                else:
                    continue
                label = str(
                    translations.get(entry_title_key, entry_title) or entry_title
                ).strip()
                if not label:
                    continue
                (view_labels if entry_read_only else edit_labels).append(label)

            def append_directory_row(
                labels: list[str],
                row_title: str,
                row_level: int,
            ) -> None:
                if not labels:
                    return
                localized_rows.append({
                    "icon_name": icon_name,
                    "title": row_title,
                    "detail": "\n".join(labels),
                    "level": int(row_level),
                    "full_width": True,
                })

            if row_key == "directories":
                append_directory_row(
                    edit_labels,
                    str(
                        translations.get(
                            "app_page_privacy_directories_write_title",
                            FIXED_TEXT["app_page_privacy_directories_write_title"],
                        )
                        or FIXED_TEXT["app_page_privacy_directories_write_title"]
                    ),
                    1,
                )
                append_directory_row(
                    view_labels,
                    str(
                        translations.get(
                            "app_page_privacy_directories_read_title",
                            FIXED_TEXT["app_page_privacy_directories_read_title"],
                        )
                        or FIXED_TEXT["app_page_privacy_directories_read_title"]
                    ),
                    0,
                )
                continue

            if row_key == "directories_read":
                append_directory_row(view_labels, localized_title, level)
            else:
                append_directory_row(edit_labels, localized_title, level)
            continue

        localized_detail = str(
            translations.get(row_detail_key, row_detail_fallback)
            or row_detail_fallback
        )
        localized_rows.append({
            "icon_name": icon_name,
            "title": _resolve_params(localized_title, row_params, translations),
            "detail": _resolve_params(localized_detail, row_params, translations),
            "level": int(level),
        })

    return {
        "title": title,
        "source": source,
        "rows": localized_rows[:64],
    }


def translation_keys() -> tuple[str, ...]:
    """Every translation key this module can request."""
    keys = set(FIXED_TEXT)
    for key in ROW_CATALOG:
        keys.add(_title_key(key))
        keys.add(_detail_key(key))
    return tuple(sorted(keys))
