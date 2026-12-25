"""Shared grouping and lookup rules for package-source pseudo-categories."""

from collections.abc import Mapping, Sequence
from typing import Any

OTHER_PACKAGES_PREFIX = "otherpackages://"
OTHER_PACKAGES_PATH = "otherpackages://catalog"
NATIVE_CATEGORY_PATH = "native://catalog"

_SOURCE_FLAGS = (
    "is_aur_category",
    "is_homebrew_category",
    "is_native_category",
    "is_nix_category",
)


def is_native_category(info: Mapping[str, Any] | None) -> bool:
    """Return whether info belongs to the Native Packages synthetic category."""
    return bool(info and info.get("is_native_category"))


def native_category_info(
    translations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the Native Packages synthetic category card."""
    active = translations or {}
    return {
        "name": active.get("native_category", "Native Packages"),
        "description": active.get(
            "native_category_desc", "Browse native distribution packages."
        ),
        "icon": "nativepkg.svg",
        "path": NATIVE_CATEGORY_PATH,
        "type": "category",
        "is_script": False,
        "is_subcategory": False,
        "is_native_category": True,
    }


def is_package_source_category(info: Mapping[str, Any] | None) -> bool:
    """Return whether info is a single package-source category card."""
    if not info:
        return False
    return any(bool(info.get(flag)) for flag in _SOURCE_FLAGS)


def is_other_packages_category(info: Mapping[str, Any] | None) -> bool:
    """Return whether info is the aggregated Other Packages pseudo-category."""
    return bool(info and info.get("is_other_packages_category"))


def is_other_packages_path(path: str | None) -> bool:
    """Return whether path belongs to the Other Packages pseudo-category."""
    return str(path or "").startswith(OTHER_PACKAGES_PREFIX)


def package_source_categories(
    categories: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return the single package-source category cards in their current order."""
    return [dict(info) for info in categories if is_package_source_category(info)]


def other_packages_category_info(
    translations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the pseudo-category that aggregates the extra package sources."""
    active = translations or {}
    return {
        "name": active.get("other_packages_category", "Other Packages"),
        "description": active.get(
            "other_packages_category_desc",
            "Search AUR, Homebrew and Nix packages in one place.",
        ),
        "icon": "others.svg",
        "path": OTHER_PACKAGES_PATH,
        "type": "category",
        "is_script": False,
        "is_subcategory": False,
        "is_other_packages_category": True,
        "package_source_categories": [],
    }


def package_source_category_info(path: str, translations: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return pseudo-category metadata for a preserved source category path, localized via translations."""
    active = translations or {}
    if path == "aur://catalog":
        return {
            "name": active.get("aur_category", "AUR"),
            "description": active.get(
                "aur_category_desc", "Browse packages from the Arch User Repository."
            ),
            "icon": "aur.svg",
            "path": "aur://catalog",
            "type": "category",
            "is_script": False,
            "is_subcategory": False,
            "is_aur_category": True,
        }
    if path == "homebrew://catalog":
        return {
            "name": "Homebrew",
            "description": active.get(
                "homebrew_category_desc", "Browse packages from Homebrew."
            ),
            "icon": "brew.png",
            "path": "homebrew://catalog",
            "type": "category",
            "is_script": False,
            "is_subcategory": False,
            "is_homebrew_category": True,
        }
    if path == NATIVE_CATEGORY_PATH:
        return native_category_info(active)
    if path == "nix://catalog":
        return {
            "name": active.get("nix_category", "Nix Packages"),
            "description": active.get(
                "nix_category_desc", "Browse packages from Nixpkgs."
            ),
            "icon": "nix.svg",
            "path": "nix://catalog",
            "type": "category",
            "is_script": False,
            "is_subcategory": False,
            "is_nix_category": True,
        }
    return {}


def other_packages_source_infos(
    category: Mapping[str, Any] | None, translations: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Return category infos for the package-source paths stored in an Other Packages category."""
    if not is_other_packages_category(category):
        return []
    paths = category.get("package_source_categories", ())
    if paths is None:
        return []
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for p in paths:
        s = str(p)
        if not s or s in seen:
            continue
        seen.add(s)
        info = package_source_category_info(s, translations)
        if info:
            result.append(info)
    return result


def group_package_source_categories(
    categories: Sequence[Mapping[str, Any]],
    translations: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Collapse two or more package-source cards into one Other Packages card.

    A single available source keeps its own top-level card. The Other card keeps
    the list of source category paths that it contains, in their original order,
    so callers can render and resolve those children without parsing names.
    """
    snapshot: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for info in categories:
        entry = dict(info)
        if is_package_source_category(entry):
            path = str(entry.get("path", "") or "")
            if path and path in seen_paths:
                continue
            seen_paths.add(path)
            sources.append(entry)
        snapshot.append(entry)
    if len(sources) < 2:
        return snapshot
    grouped: list[dict[str, Any]] = []
    inserted = False
    for info in snapshot:
        if is_package_source_category(info):
            if not inserted:
                grouped.append(other_packages_category_info(translations))
                inserted = True
            continue
        if is_other_packages_category(info):
            continue
        grouped.append(info)
    if not inserted:
        grouped.append(other_packages_category_info(translations))
    for info in grouped:
        if is_other_packages_category(info):
            info["package_source_categories"] = [
                str(source.get("path", ""))
                for source in sources
                if source.get("path")
            ]
            break
    return grouped
