"""Policy helpers for identifying and hiding adult-only catalog entries."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

from . import lang_utils

ADULT_AGE = 18
ADULT_CATEGORY_KEYS = ("game/adult", "media/adult")
ADULT_CATEGORY_DEFAULTS = {
    "game/adult": {"icon": "gaming.svg", "description": "game_adult_desc", "mode": "auto"},
    "media/adult": {"icon": "media.svg", "description": "media_adult_desc", "mode": "auto"},
}
ADULT_MARKER = "18+"


def _clean(value) -> str:
    """Normalize a path-like value into a stripped relative-style key."""
    return str(value or "").replace("\\", "/").strip().strip("/")


def is_adult_category_key(value) -> bool:
    """Return whether a path/key contains a ``game/adult`` or ``media/adult`` segment pair."""
    text = _clean(value)
    if not text or "://" in text:
        return False
    segments = [part.casefold() for part in text.split("/") if part and part != "."]
    return any(
        index + 1 < len(segments)
        and segments[index] in ("game", "media")
        and segments[index + 1] == "adult"
        for index in range(len(segments))
    )


def relative_category_key(info_or_path) -> str:
    """Return the relative adult category key for catalog metadata or a path."""
    if isinstance(info_or_path, Mapping):
        raw = info_or_path.get("path") or info_or_path.get("category") or ""
    else:
        raw = info_or_path
    text = str(raw or "").strip()
    if not text or "://" in text:
        return ""
    normalized = text.replace("\\", "/").strip().strip("/")
    if not normalized:
        return ""

    # Imported lazily: parser imports this module during catalog bootstrap.
    from . import parser

    try:
        root = os.path.abspath(parser.SCRIPTS_DIR)
        candidate = os.path.abspath(text)
    except (OSError, ValueError, TypeError):
        return normalized
    if candidate != root and not candidate.startswith(root + os.sep):
        return normalized

    segments = [
        part for part in os.path.relpath(candidate, root).replace(os.sep, "/").split("/") if part
    ]
    for key in ADULT_CATEGORY_KEYS:
        parent, leaf = key.split("/")
        if (
            len(segments) >= 2
            and segments[0].casefold() == parent
            and segments[1].casefold() == leaf
        ):
            return key
    return "/".join(segments)


def is_adult_entry(info) -> bool:
    """Return whether one catalog entry or category card is adult content."""
    if not isinstance(info, Mapping):
        return False
    if bool(info.get("is_adult")):
        return True
    for key in ("category", "nix_category"):
        if is_adult_category_key(info.get(key)):
            return True
    path = str(info.get("path") or "")
    if path and "://" not in path and is_adult_category_key(path):
        return True

    categories = info.get("categories") or ()
    if isinstance(categories, str):
        categories = categories.split(",")
    elif isinstance(categories, Mapping):
        categories = [*categories.keys(), *categories.values()]
    try:
        iterator = iter(categories)
    except TypeError:
        return False
    return any(
        str(value or "").strip().casefold().strip("/") in ("adult", "nsfw")
        for value in iterator
    )


def is_adult_app(info) -> bool:
    """Return whether one entry is an actual adult app rather than a category card."""
    if not isinstance(info, Mapping) or not is_adult_entry(info):
        return False
    if info.get("is_subcategory") or info.get("is_create_script"):
        return False
    if any(
        info.get(flag)
        for flag in ("is_script", "is_appstream_entry", "is_repo_entry", "is_aur_entry")
    ):
        return True
    return bool(
        info.get("is_adult")
        or info.get("appstream_id")
        or info.get("source_options")
    )


def is_adult_category_info(info) -> bool:
    """Return whether metadata describes an adult category or subcategory card."""
    return (
        isinstance(info, Mapping)
        and not info.get("is_script")
        and not info.get("is_create_script")
        and (bool(info.get("is_adult_category")) or is_adult_entry(info))
    )


def display_name(name_or_info, info=None) -> str:
    """Return a display name, adding the age marker to adult app names."""
    if info is None and isinstance(name_or_info, Mapping):
        info = name_or_info
        name = info.get("name")
    else:
        name = name_or_info
    text = "" if name is None else str(name)
    if isinstance(info, Mapping) and is_adult_app(info) and ADULT_MARKER not in text:
        trimmed = text.rstrip()
        return f"{trimmed} {ADULT_MARKER}" if trimmed else ""
    return text


def is_adult_content_enabled() -> bool:
    """Return the persisted adult-content preference."""
    return bool(lang_utils.get_adult_content_enabled())


def set_adult_content_enabled(enabled: bool) -> bool:
    """Persist the adult-content preference."""
    return bool(lang_utils.save_adult_content_enabled(bool(enabled)))


def filter_visible_entries(entries: Iterable | None, enabled: bool | None = None) -> list:
    """Filter adult entries unless adult content is explicitly enabled."""
    results = list(entries or ())
    if enabled is None:
        enabled = is_adult_content_enabled()
    if enabled:
        return results
    return [entry for entry in results if not is_adult_entry(entry)]


def _warning_key(info) -> str:
    """Resolve the per-category acknowledgement key for adult warnings."""
    key = relative_category_key(info)
    if key:
        return key
    raw = ""
    if isinstance(info, Mapping):
        raw = info.get("path") or info.get("category") or ""
    elif info is not None:
        raw = info
    return _clean(raw) or "adult"


def is_adult_warning_acknowledged(info) -> bool:
    """Return whether this adult category's warning was already accepted."""
    return bool(lang_utils.get_adult_content_warning_acknowledged(_warning_key(info)))


def acknowledge_adult_warning(info) -> bool:
    """Remember that the user accepted this adult category's warning."""
    return bool(lang_utils.save_adult_content_warning_acknowledged(_warning_key(info), True))
