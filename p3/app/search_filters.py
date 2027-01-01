"""Shared category/source/installation filters for catalog search.

The same filter model is used by the GTK and Textual front ends and by
``SearchEngine`` itself, so a search filtered in one surface returns the same
entries as the other. Filter options are discovered from the live category
cache and the current AppStream/Nix/AUR/Homebrew catalogs; special search
scopes expose only the groups that make sense for them.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterable, Mapping

from . import (
    adult_content,
    appstream_cache,
    appstream_parser,
    aur_cache,
    homebrew_catalog,
    installed_packages,
    native_catalog,
    nix_catalog,
    package_sources,
    parser,
)
from .registry_utils import parse_registry_file

FILTER_KEYS = ("category", "source", "installation")
INSTALLATION_INSTALLED = "installed"
INSTALLATION_AVAILABLE = "available"

SCOPE_STANDARD = "standard"
SCOPE_AUR = "aur"
SCOPE_HOMEBREW = "homebrew"
SCOPE_NIX = "nix"
SCOPE_NATIVE = "native"
SCOPE_NONE = "none"
SCOPE_OTHER = "other"

_SOURCE_LOCK = threading.RLock()
_SOURCE_CACHE = {"token": None, "descriptors": []}


def empty_filters() -> dict[str, str]:
    """Return an unfiltered state."""
    return {key: "" for key in FILTER_KEYS}


def normalize_filters(filters: Mapping[str, str] | None) -> dict[str, str]:
    """Return a complete filter state from an optional partial mapping."""
    if not isinstance(filters, Mapping):
        return empty_filters()
    return {
        key: str(filters.get(key) or "").strip()
        for key in FILTER_KEYS
    }


def has_active_filters(filters: Mapping[str, str] | None) -> bool:
    return any(normalize_filters(filters).values())


def scope_from_category_info(category_info) -> str:
    """Return the special search scope implied by a category, if any."""
    if not isinstance(category_info, Mapping):
        return SCOPE_STANDARD
    if package_sources.is_other_packages_category(category_info):
        return SCOPE_OTHER
    if category_info.get("is_aur_category"):
        return SCOPE_AUR
    if category_info.get("is_homebrew_category"):
        return SCOPE_HOMEBREW
    if category_info.get("is_nix_category"):
        return SCOPE_NIX
    if category_info.get("is_native_category"):
        return SCOPE_NATIVE
    return SCOPE_STANDARD


def availability(scope: str) -> dict[str, bool]:
    """Return which filter groups make sense for one search scope."""
    return {
        "category": scope == SCOPE_STANDARD,
        "source": scope == SCOPE_STANDARD,
        "installation": scope in (
            SCOPE_STANDARD,
            SCOPE_AUR,
            SCOPE_HOMEBREW,
            SCOPE_NIX,
            SCOPE_NATIVE,
            SCOPE_OTHER,
        ),
    }


def filters_for_scope(
    filters: Mapping[str, str] | None, scope: str
) -> dict[str, str]:
    """Drop filter values whose group is unavailable in ``scope``."""
    normalized = normalize_filters(filters)
    allowed = availability(scope)
    return {
        key: value if allowed.get(key, False) else ""
        for key, value in normalized.items()
    }


def _relative_category(path) -> str:
    value = str(path or "").strip()
    if not value:
        return ""
    try:
        relative = os.path.relpath(
            os.path.abspath(value), os.path.abspath(parser.SCRIPTS_DIR)
        )
    except ValueError:
        return ""
    relative = relative.replace(os.sep, "/")
    if relative in ("", ".") or relative.startswith("../"):
        return ""
    return relative


def _category_cache_snapshot(category_cache, translations=None):
    if category_cache is not None and getattr(category_cache, "is_populated", False):
        return (
            category_cache.get_categories(),
            category_cache.scripts_by_category,
        )
    return parser.get_categories(translations or {}), {}


def available_category_options(category_cache=None, translations=None) -> list[dict]:
    """Return the category filter tree available to the user.

    Each node is ``{"key": relative/path, "label": display, "children": [...]}``.
    Selecting a key matches that category and everything below it.
    """
    categories, scripts_by_category = _category_cache_snapshot(
        category_cache, translations
    )
    translations = translations or {}
    subcategory_names = {}
    category_paths = set()

    for raw_path, items in (scripts_by_category or {}).items():
        relative = _relative_category(raw_path)
        if relative and not adult_content.is_adult_category_key(relative):
            category_paths.add(relative)
        for item in items or ():
            if not item.get("is_subcategory"):
                continue
            item_path = _relative_category(item.get("path"))
            if item_path and item.get("name"):
                subcategory_names[item_path] = str(item["name"])

    def label_for(relative: str, fallback: str = "") -> str:
        if fallback:
            return fallback
        if relative in subcategory_names:
            return subcategory_names[relative]
        leaf = relative.rsplit("/", 1)[-1]
        return translations.get(leaf, leaf.replace("_", " ").title())

    options = []
    for category in categories or ():
        if category.get("is_script") or category.get("is_create_script"):
            continue
        if any(
            category.get(flag)
            for flag in (
                "is_aur_category",
                "is_homebrew_category",
                "is_native_category",
                "is_nix_category",
                "is_other_packages_category",
            )
        ):
            continue
        key = _relative_category(category.get("path"))
        if not key or adult_content.is_adult_category_key(key):
            continue
        node = {
            "key": key,
            "label": label_for(key, str(category.get("name") or "")),
            "children": [],
        }
        prefix = f"{key}/"
        children = [
            path
            for path in category_paths
            if path.startswith(prefix)
        ]
        for child in sorted(
            children,
            key=lambda path: label_for(path).casefold(),
        ):
            node["children"].append(
                {
                    "key": child,
                    "label": label_for(child),
                    "children": [],
                }
            )
        options.append(node)

    options.sort(key=lambda node: node["label"].casefold())
    return options


def flatten_category_options(options: Iterable[dict], depth: int = 0):
    """Yield ``(depth, node)`` pairs in display order for flat menu builders."""
    for node in options or ():
        yield depth, node
        yield from flatten_category_options(node.get("children") or (), depth + 1)


def _runtime_catalog():
    """Return the current AppStream runtime catalog, loading it if necessary."""
    context = appstream_parser._LAST_LOAD_CONTEXT
    if context is None:
        context = (
            parser.SCRIPTS_DIR,
            parser._get_appstream_curated_entries(),
            parser._indexed_category_paths(),
        )
    return appstream_parser._runtime_catalog(*context)


def _appstream_source_descriptors() -> list[dict]:
    """Return distinct source descriptors from the current runtime catalog."""
    catalog = _runtime_catalog()
    token = appstream_parser.runtime_catalog_token()
    with _SOURCE_LOCK:
        if (
            _SOURCE_CACHE["token"] == token
            and _SOURCE_CACHE["descriptors"]
        ):
            return list(_SOURCE_CACHE["descriptors"])
    descriptors = list(catalog.available_sources())
    with _SOURCE_LOCK:
        _SOURCE_CACHE["token"] = token
        _SOURCE_CACHE["descriptors"] = descriptors
    return list(descriptors)


def _descriptor_source(descriptor: Mapping) -> str:
    return str(descriptor.get("appstream_source") or "").strip()


def _source_label(descriptor: Mapping, translations: dict) -> str:
    source = _descriptor_source(descriptor)
    if source == "native":
        return translations.get("app_page_source_native", "Native")
    if source == "nix":
        return appstream_parser.source_option_label(dict(descriptor))
    if source == "flatpak":
        return appstream_parser.flatpak_remote_label(dict(descriptor))
    if source == "snap":
        return "Snap"
    if source == "homebrew":
        return "Homebrew"
    if source == "appimage":
        return "AppImage"
    if source == "aur":
        return "AUR"
    return source.capitalize() or "Native"


def available_source_options(translations=None) -> list[dict]:
    """Return every source currently offered to the user."""
    translations = translations or {}
    descriptors = []
    try:
        descriptors = _appstream_source_descriptors()
    except Exception:
        descriptors = []

    options = {
        "linuxtoys": {
            "key": "linuxtoys",
            "label": translations.get(
                "search_filter_source_linuxtoys", "LinuxToys"
            ),
            "rank": 0,
        }
    }

    for descriptor in descriptors:
        source = _descriptor_source(descriptor)
        if not source:
            continue
        key = str(descriptor.get("key") or source).strip()
        if not key:
            continue
        rank = {
            "native": 1,
            "flatpak": 2,
            "snap": 3,
            "appimage": 4,
            "homebrew": 5,
            "nix": 6,
            "aur": 9,
        }.get(source, 7)
        options.setdefault(
            key,
            {
                "key": key,
                "label": _source_label(descriptor, translations),
                "rank": rank,
            },
        )

    if aur_cache.enabled():
        options.setdefault(
            "aur",
            {"key": "aur", "label": "AUR", "rank": 9},
        )
    if homebrew_catalog.enabled():
        options.setdefault(
            "homebrew",
            {"key": "homebrew", "label": "Homebrew", "rank": 5},
        )
    if nix_catalog.enabled():
        options.setdefault(
            "nix",
            {"key": "nix", "label": "Nix", "rank": 6},
        )
    if native_catalog.enabled():
        options.setdefault(
            "native",
            {
                "key": "native",
                "label": translations.get("app_page_source_native", "Native"),
                "rank": 1,
            },
        )

    # Fallback for a cold/unavailable runtime catalog: the source families the
    # published AppStream snapshot proves are still offered to the user.
    try:
        sources = appstream_cache.get_state().get("sources", {})
    except Exception:
        sources = {}
    if (
        not any(key.startswith("flatpak") for key in options)
        and sources.get("flatpak", {}).get("complete")
    ):
        options["flatpak"] = {
            "key": "flatpak",
            "label": "Flatpak",
            "rank": 2,
        }
    if "native" not in options and sources.get("native", {}).get("complete"):
        options["native"] = {
            "key": "native",
            "label": translations.get("app_page_source_native", "Native"),
            "rank": 1,
        }
    if "snap" not in options and sources.get("snap", {}).get("complete"):
        options["snap"] = {
            "key": "snap",
            "label": "Snap",
            "rank": 3,
        }

    options.setdefault(
        "appimage",
        {"key": "appimage", "label": "AppImage", "rank": 4},
    )
    if any(key.startswith("nix:") for key in options):
        options.pop("nix", None)

    return sorted(
        options.values(),
        key=lambda option: (
            int(option.get("rank", 7)),
            str(option.get("label", "")).casefold(),
        ),
    )


def entry_category_key(info: Mapping) -> str:
    """Return the relative catalog category key of one result entry."""
    category = str(info.get("category") or "").strip().strip("/")
    if category:
        return category
    path = str(info.get("path") or "").strip()
    if path and not path.startswith(("repo://", "aur://", "nix://", "homebrew://", "appimages://")):
        return _relative_category(os.path.dirname(path))
    return ""


def category_matches(info: Mapping, selected: str) -> bool:
    selected = str(selected or "").strip().strip("/")
    if not selected:
        return True
    key = entry_category_key(info)
    return bool(
        key
        and (key == selected or key.startswith(f"{selected}/"))
    )


def _source_key_for_entry(entry: Mapping) -> str:
    source = str(
        entry.get("appstream_source") or entry.get("source") or ""
    ).strip()
    if not source:
        return ""
    if source == "flatpak":
        remote = str(
            entry.get("flatpak_remote")
            or entry.get("appstream_origin")
            or entry.get("flatpak_origin")
            or ""
        ).strip()
        return f"flatpak:{remote.casefold()}" if remote else "flatpak"
    if source == "nix":
        scope = str(entry.get("nix_service_scope") or entry.get("nix_scope") or "").strip()
        if entry.get("nix_hardware"):
            return "nix:hardware"
        if entry.get("nix_service"):
            return f"nix:service:{scope}" if scope else "nix:service"
        return f"nix:{scope}" if scope else "nix"
    return source


def entry_source_keys(info: Mapping) -> set[str]:
    """Return every source identity an entry is available from."""
    candidates = [info]
    options = info.get("source_options") or ()
    if isinstance(options, (list, tuple)):
        candidates.extend(
            option for option in options if isinstance(option, Mapping)
        )

    keys = set()
    path = str(info.get("path") or "")
    if path.startswith("aur://") or info.get("is_aur_entry"):
        keys.add("aur")
    for candidate in candidates:
        key = _source_key_for_entry(candidate)
        if not key:
            continue
        keys.add(key)
        if key.startswith("flatpak:"):
            keys.add("flatpak")
        elif key.startswith("nix:"):
            keys.add("nix")
        elif key.startswith("nix"):
            keys.add("nix")
    if not keys:
        keys.add("linuxtoys")
    return keys


def source_matches(info: Mapping, selected: str) -> bool:
    selected = str(selected or "").strip()
    if not selected:
        return True
    return selected in entry_source_keys(info)


def registry_snapshot():
    """Read the action registry once for a filtered search pass."""
    try:
        return parse_registry_file()
    except Exception:
        return {}


def entry_is_installed(info: Mapping, registry_data=None) -> bool:
    """Whether one result entry is installed across any of its sources."""
    if registry_data is None:
        registry_data = registry_snapshot()
    candidates = (
        info.get("registry_name"),
        info.get("appstream_id"),
        info.get("name"),
        info.get("appstream_canonical_name"),
    )
    if any(
        str(candidate).strip() in registry_data
        for candidate in candidates
        if candidate
    ):
        return True
    if info.get("is_appstream_entry") or str(
        info.get("appstream_source") or ""
    ).strip() in ("homebrew", "nix"):
        try:
            return (
                installed_packages.installed_source(
                    dict(info), registry_data
                )
                is not None
            )
        except Exception:
            return False
    return False


def entry_matches_filters(
    info: Mapping,
    filters: Mapping[str, str] | None,
    registry_data=None,
) -> bool:
    active = normalize_filters(filters)
    if active["category"] and not category_matches(info, active["category"]):
        return False
    if active["source"] and not source_matches(info, active["source"]):
        return False
    installation = active["installation"]
    if installation:
        installed = entry_is_installed(info, registry_data)
        if installation == INSTALLATION_INSTALLED and not installed:
            return False
        if installation == INSTALLATION_AVAILABLE and installed:
            return False
    return True


def filter_entries(
    entries: Iterable[Mapping],
    filters: Mapping[str, str] | None,
    *,
    scope: str = SCOPE_STANDARD,
    registry_data=None,
):
    """Filter a flat entry list using the scope's applicable groups."""
    active = filters_for_scope(filters, scope)
    if not has_active_filters(active):
        return list(entries)
    if registry_data is None:
        registry_data = registry_snapshot()
    return [
        info
        for info in entries
        if entry_matches_filters(info, active, registry_data)
    ]


def filter_scored_entries(
    entries: Iterable[tuple[Mapping, int]],
    filters: Mapping[str, str] | None,
    *,
    scope: str = SCOPE_STANDARD,
    registry_data=None,
):
    """Filter ``(entry, score)`` pairs without changing their scores."""
    active = filters_for_scope(filters, scope)
    if not has_active_filters(active):
        return list(entries)
    if registry_data is None:
        registry_data = registry_snapshot()
    return [
        (info, score)
        for info, score in entries
        if entry_matches_filters(info, active, registry_data)
    ]


__all__ = [
    "INSTALLATION_AVAILABLE",
    "INSTALLATION_INSTALLED",
    "SCOPE_AUR",
    "SCOPE_HOMEBREW",
    "SCOPE_NATIVE",
    "SCOPE_NONE",
    "SCOPE_NIX",
    "SCOPE_OTHER",
    "SCOPE_STANDARD",
    "available_category_options",
    "available_source_options",
    "availability",
    "category_matches",
    "empty_filters",
    "entry_category_key",
    "entry_is_installed",
    "entry_matches_filters",
    "entry_source_keys",
    "filter_entries",
    "filter_scored_entries",
    "filters_for_scope",
    "flatten_category_options",
    "has_active_filters",
    "normalize_filters",
    "scope_from_category_info",
    "source_matches",
]
