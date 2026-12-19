"""Plain-language privacy facts for Snap app pages.

Snap Store does not expose individual sandbox permissions through this catalog,
only the package's confinement level. This module turns that level into the same
payload shape used by :mod:`flatpak_privacy`, so app pages share one notice
renderer.
"""

from __future__ import annotations

from collections.abc import Mapping

FIXED_TEXT: dict[str, str] = {
    "app_page_privacy_snap_strict_title": "Strict confinement",
    "app_page_privacy_snap_strict_detail": (
        "Runs inside the Snap sandbox with restricted access to your files, "
        "devices and system."
    ),
    "app_page_privacy_snap_classic_title": "Classic confinement",
    "app_page_privacy_snap_classic_detail": (
        "Not confined by the Snap sandbox. It can access your files, devices "
        "and system like a regular program."
    ),
    "app_page_privacy_snap_devmode_title": "Developer mode confinement",
    "app_page_privacy_snap_devmode_detail": (
        "The Snap sandbox is disabled for development and testing. Do not use "
        "this build for regular work."
    ),
    "app_page_privacy_snap_unknown_title": "Confinement level not reported",
    "app_page_privacy_snap_unknown_detail": (
        "This Snap package did not report its sandbox confinement level."
    ),
}

_LEVELS: dict[str, tuple[str, str, int]] = {
    "strict": ("security-high-symbolic", "strict", 0),
    "classic": ("emblem-system-symbolic", "classic", 2),
    "devmode": ("utilities-terminal-symbolic", "devmode", 2),
}


def supported_snap(info: Mapping[str, object]) -> bool:
    return str(info.get("appstream_source") or "").strip().casefold() == "snap"


def describe_confinement(confinement: object) -> dict[str, object]:
    key = str(confinement or "").strip().casefold()
    icon_name, slug, level = _LEVELS.get(
        key, ("dialog-warning-symbolic", "unknown", 1)
    )
    title_key = f"app_page_privacy_snap_{slug}_title"
    detail_key = f"app_page_privacy_snap_{slug}_detail"
    return {
        "key": f"snap_{slug}",
        "icon_name": icon_name,
        "level": level,
        "title_key": title_key,
        "title": FIXED_TEXT[title_key],
        "detail_key": detail_key,
        "detail": FIXED_TEXT[detail_key],
    }


def notice_payload(info: Mapping[str, object]) -> dict[str, object] | None:
    if not supported_snap(info):
        return None
    return {
        "remote": "snap",
        "remote_label": "Snap Store",
        "rows": [describe_confinement(info.get("snap_confinement"))],
    }


def translation_keys() -> tuple[str, ...]:
    return tuple(sorted(FIXED_TEXT))
