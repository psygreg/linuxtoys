import os
import threading
import time

from .compat import (
    get_system_compat_keys,
    script_is_compatible,
    script_is_localized,
    is_containerized,
    script_is_container_compatible,
    get_script_file_data,
    clear_script_file_cache,
    seed_script_file_cache,
)
from .lang_utils import detect_system_language
from . import adult_content, api_compat, appstream_parser, aur_cache, git_scripts_manager, new_index, nix_extensions, official_index, repo_parser
from . import _catalog_rs as _rs


# Select an immediately available scripts tree. GUI synchronization happens later.
SCRIPTS_DIR = git_scripts_manager.get_available_scripts_dir()


def set_scripts_dir(path):
    """Switch the active scripts root used by parsers and repository lists."""
    global SCRIPTS_DIR
    SCRIPTS_DIR = os.path.abspath(path)
    clear_script_file_cache()
    clear_script_tree_cache()
    repo_parser.clear_runtime_caches()
    appstream_parser.clear_runtime_cache()
    return SCRIPTS_DIR

RESERVED_DIRECTORIES = {
    "lists",
}


# Structural index for the active scripts source. Startup previously rediscovered
# the same directory tree through independent os.listdir()/os.walk() calls in
# category, search, repository-map and display-name paths.
_SCRIPT_TREE_LOCK = threading.RLock()
_SCRIPT_TREE_CACHE = None
_RESOLVED_SCRIPT_CATALOG_CACHE = {}


def clear_script_tree_cache():
    """Drop structural and resolved managed-script caches after a source change."""
    global _SCRIPT_TREE_CACHE
    with _SCRIPT_TREE_LOCK:
        _SCRIPT_TREE_CACHE = None
        _RESOLVED_SCRIPT_CATALOG_CACHE.clear()


def _build_script_tree_index(root_path):
    """Build the managed scripts-tree index and parse script files in one Rust traversal."""
    root_path = os.path.abspath(root_path)
    raw = _rs.build_script_tree_index(os.fspath(root_path))

    directories = {}
    for directory_path, data in dict(raw.get("directories", {})).items():
        directories[str(directory_path)] = {
            "dirs": tuple(data.get("dirs", ())),
            "scripts": tuple(data.get("scripts", ())),
            "files": frozenset(data.get("files", ())),
            "entries": tuple(tuple(entry) for entry in data.get("entries", ())),
        }

    # compat.py remains the policy owner. Seed its existing cache with the file
    # contents/headers Rust already read so compatibility/localization checks do
    # not reopen every managed script after indexing.
    seed_script_file_cache(raw.get("script_data", ()))

    all_scripts = tuple(raw.get("all_scripts", ()))
    # Keep Python casefold semantics for public script-ID lookup. Rust lowercase
    # is intentionally not treated as a Unicode casefold substitute.
    scripts_by_id = {}
    for script_path in all_scripts:
        script_id = os.path.splitext(os.path.basename(script_path))[0].casefold()
        scripts_by_id.setdefault(script_id, script_path)

    return {
        "root": str(raw.get("root", root_path)),
        "directories": directories,
        "all_scripts": all_scripts,
        "scripts_by_id": scripts_by_id,
    }

def _get_script_tree_index():
    """Return the structural index for the current SCRIPTS_DIR."""
    global _SCRIPT_TREE_CACHE
    root_path = os.path.abspath(SCRIPTS_DIR)

    with _SCRIPT_TREE_LOCK:
        cached = _SCRIPT_TREE_CACHE
        if cached is not None and cached.get("root") == root_path:
            return cached

        cached = _build_script_tree_index(root_path)
        _SCRIPT_TREE_CACHE = cached
        return cached


def prepare_script_tree_index():
    """Build the managed scripts-tree index once before parallel consumers start."""
    return _get_script_tree_index()


def _indexed_category_paths():
    """Return every indexed category directory relative to SCRIPTS_DIR."""
    index = _get_script_tree_index()
    root = index["root"]
    result = []

    for directory_path in index["directories"]:
        if directory_path == root:
            continue
        relative = os.path.relpath(directory_path, root).replace(os.sep, "/")
        if relative and relative != ".":
            result.append(relative)

    for key in adult_content.ADULT_CATEGORY_KEYS:
        if key not in result:
            result.append(key)

    return tuple(result)


def _indexed_directory(directory_path):
    """Return indexed data only for paths inside the managed scripts source."""
    directory_path = os.path.abspath(directory_path)
    root_path = os.path.abspath(SCRIPTS_DIR)

    try:
        if os.path.commonpath((directory_path, root_path)) != root_path:
            return None
    except ValueError:
        return None

    return _get_script_tree_index()["directories"].get(directory_path)


def _script_names_in(directory_path):
    indexed = _indexed_directory(directory_path)
    if indexed is not None:
        return indexed["scripts"]

    # Local Scripts live outside SCRIPTS_DIR and stay intentionally live rather
    # than being frozen into the managed-source index.
    try:
        return tuple(
            name for name in os.listdir(directory_path)
            if name.endswith(".sh")
            and os.path.isfile(os.path.join(directory_path, name))
        )
    except OSError:
        return ()


def _virtual_adult_names(directory_path):
    """Return app-defined adult leaf names missing from the active tree."""
    root_path = os.path.abspath(SCRIPTS_DIR)
    directory_path = os.path.abspath(directory_path)
    try:
        if os.path.commonpath((directory_path, root_path)) != root_path:
            return ()
    except ValueError:
        return ()
    relative = os.path.relpath(directory_path, root_path).replace(os.sep, "/")
    leaves = []
    for key in adult_content.ADULT_CATEGORY_KEYS:
        parent, leaf = key.split("/")
        if relative == parent:
            leaves.append(leaf)
    return tuple(leaves)


def is_adult_category_path(category_path):
    """Return whether a path is one of the app-defined adult categories."""
    root_path = os.path.abspath(SCRIPTS_DIR)
    try:
        relative = os.path.relpath(
            os.path.abspath(category_path), root_path
        ).replace(os.sep, "/")
    except ValueError:
        return False
    return relative in adult_content.ADULT_CATEGORY_KEYS


def _subcategory_names_in(directory_path):
    indexed = _indexed_directory(directory_path)
    if indexed is not None:
        names = tuple(indexed["dirs"])
        extra = tuple(
            name for name in _virtual_adult_names(directory_path)
            if name not in names
        )
        return names + extra

    try:
        names = tuple(
            name for name in os.listdir(directory_path)
            if not _should_skip_directory(name)
            and os.path.isdir(os.path.join(directory_path, name))
        )
    except OSError:
        names = ()
    extra = tuple(
        name for name in _virtual_adult_names(directory_path)
        if name not in names
    )
    return names + extra


def _directory_entries_in(directory_path):
    """Return visible script/directory entries in original filesystem order."""
    indexed = _indexed_directory(directory_path)
    if indexed is not None:
        return indexed["entries"]

    ordered = []
    try:
        for name in os.listdir(directory_path):
            path = os.path.join(directory_path, name)
            if name.endswith(".sh") and os.path.isfile(path):
                ordered.append(("script", name))
            elif not _should_skip_directory(name) and os.path.isdir(path):
                ordered.append(("dir", name))
    except OSError:
        pass
    return tuple(ordered)


def _directory_has_file(directory_path, file_name):
    indexed = _indexed_directory(directory_path)
    if indexed is not None:
        return file_name in indexed["files"]
    return os.path.isfile(os.path.join(directory_path, file_name))


def _path_exists(file_path):
    """Avoid a separate stat for files already represented by the tree index."""
    directory_path = os.path.dirname(os.path.abspath(file_path))
    indexed = _indexed_directory(directory_path)
    if indexed is not None:
        return os.path.basename(file_path) in indexed["files"]
    return os.path.exists(file_path)


def _get_negated_scripts(directory_path, compat_keys):
    """Return names negated by compatible scripts in one directory."""
    negated_scripts = set()

    for file_name in _script_names_in(directory_path):
        file_path = os.path.join(directory_path, file_name)
        if not script_is_compatible(file_path, compat_keys):
            continue

        negates_value = get_script_file_data(file_path)["headers"].get("negates")
        if not negates_value:
            continue

        negated_scripts.update(
            name.strip()
            for name in negates_value.split(",")
            if name.strip()
        )

    return negated_scripts

def script_requires_reboot(script_path, system_compat_keys):
    """
    Check whether a script requires a reboot for the current system.
    """
    reboot_value = (
        get_script_file_data(script_path)["headers"]
        .get("reboot", "")
        .strip()
        .lower()
    )
    if reboot_value == "yes":
        return True
    if reboot_value == "ostree":
        return bool({"ostree", "ublue"} & system_compat_keys)
    return False


def _parse_metadata_file(file_path, default_values, translations=None):
    """
    A generic parser for metadata files.

    Shell-script headers reuse compat.get_script_file_data(), so the script is
    opened only once even when compatibility/localization checks also need it.
    """
    metadata = default_values.copy()
    metadata["path"] = file_path

    if not _path_exists(file_path):
        return metadata

    try:
        if file_path.endswith(".sh"):
            headers = get_script_file_data(file_path)["headers"]
            for key, raw_value in headers.items():
                value = raw_value
                if translations and key in ("name", "description"):
                    translated_value = translations.get(value, value)
                    if key == "name" and translated_value != value:
                        metadata["_name_is_translated"] = True
                    if key == "description":
                        current_language = detect_system_language()
                        metadata["description_localized"] = (
                            current_language == "en"
                            or (
                                value in translations
                                and isinstance(translated_value, str)
                                and bool(translated_value.strip())
                            )
                        )
                    value = translated_value

                if key in metadata:
                    metadata[key] = value
                elif key in ("negates", "revert", "registry"):
                    metadata[key] = value
                elif key == "needed":
                    metadata["needed"] = value.split() or None
        else:
            with open(file_path, "r", encoding="utf-8") as metadata_file:
                for line in metadata_file:
                    line_content = line.strip()
                    parts = line_content.split(":", 1)
                    if len(parts) != 2:
                        continue

                    key = parts[0].strip().lower()
                    value = parts[1].strip()
                    if translations and key in ("name", "description"):
                        translated_value = translations.get(value, value)
                        if key == "name" and translated_value != value:
                            metadata["_name_is_translated"] = True
                        if key == "description":
                            current_language = detect_system_language()
                            metadata["description_localized"] = (
                                current_language == "en"
                                or (
                                    value in translations
                                    and isinstance(translated_value, str)
                                    and bool(translated_value.strip())
                                )
                            )
                        value = translated_value

                    if key in metadata:
                        metadata[key] = value
                    elif key in ("negates", "revert", "registry"):
                        metadata[key] = value
                    elif key == "needed":
                        metadata["needed"] = value.split() or None
    except Exception as error:
        print(f"Error reading metadata from {file_path}: {error}")

    if file_path.endswith(".sh"):
        metadata["is_new"] = new_index.is_new_script(file_path)
        metadata["is_official"] = official_index.is_verified_script(file_path)
        metadata["is_verified"] = metadata["is_official"]
    else:
        metadata["is_new"] = False
        metadata["is_official"] = False
        metadata["is_verified"] = False

    return metadata

def _get_resolved_script_catalog(translations=None):
    """Resolve managed-script policy once and reuse it across catalog consumers.

    Rust owns the structural/file parsing pass. Python intentionally remains the
    policy owner for compatibility, localization, container and optimizer rules.
    This cache makes those policy checks a publication-time operation rather
    than repeating them in categories, search/bootstrap and AppStream curation.
    """
    index = _get_script_tree_index()
    root = index["root"]
    compat_keys = get_system_compat_keys()
    current_locale = detect_system_language()
    containerized = is_containerized()

    # Developer simulations affect compatibility/container/optimizer policy.
    # Including their environment controls keeps direct dev-mode changes from
    # reusing a catalog resolved under a different simulated host state.
    runtime_key = (
        root,
        id(translations),
        tuple(sorted(compat_keys)),
        current_locale,
        containerized,
        os.environ.get("DEV_MODE", ""),
        os.environ.get("COMPAT", ""),
        os.environ.get("CONTAINER", ""),
        os.environ.get("OPTIMIZER", ""),
        api_compat.unsafe_functions(),
    )

    with _SCRIPT_TREE_LOCK:
        cached = _RESOLVED_SCRIPT_CATALOG_CACHE.get(runtime_key)
        if cached is not None:
            return cached

        # Keep the reentrant lock for the whole miss so competing consumers
        # reuse this resolution instead of repeating the compatibility scan.
        # Negation semantics only require the negating script itself to be host
        # compatible, matching _get_negated_scripts(). Compute that compatibility
        # and the library-API visibility once, then retain both for the final pass:
        # a hidden script must neither appear nor negate another visible script.
        host_compatible = {}
        hidden_paths = set()
        negated_by_dir = {}
        visited = 0
        for directory_path, directory in index["directories"].items():
            negated = set()
            for file_name in directory["scripts"]:
                file_path = os.path.join(directory_path, file_name)
                compatible = host_compatible.get(file_path)
                if compatible is None:
                    compatible = script_is_compatible(file_path, compat_keys)
                    host_compatible[file_path] = compatible
                if not compatible:
                    continue
                if api_compat.script_is_hidden(file_path, root):
                    hidden_paths.add(file_path)
                    continue
                negates_value = get_script_file_data(file_path)["headers"].get("negates")
                if negates_value:
                    negated.update(
                        name.strip() for name in negates_value.split(",") if name.strip()
                    )
                visited += 1
                # The policy scan runs off GTK after scripts syncs/catalog
                # refreshes; yield periodically so main-loop callbacks keep
                # running while a large scripts tree is resolved.
                if visited % 64 == 0:
                    time.sleep(0.0005)
            negated_by_dir[directory_path] = frozenset(negated)

        by_path = {}
        visible_by_dir = {}
        visited = 0
        for directory_path, directory in index["directories"].items():
            visible = []
            negated = negated_by_dir.get(directory_path, ())
            for file_name in directory["scripts"]:
                file_path = os.path.join(directory_path, file_name)
                script_id = os.path.splitext(file_name)[0]
                if script_id in negated or not host_compatible.get(file_path, False):
                    continue
                if not script_is_localized(file_path, current_locale):
                    continue
                if containerized and not script_is_container_compatible(file_path):
                    continue
                if file_path in hidden_paths:
                    continue
                defaults = {
                    "name": "No Name",
                    "version": "N/A",
                    "description": "",
                    "icon": "application-x-executable",
                    "reboot": "no",
                    "repo": "",
                    "revert": "yes",
                }
                item = _parse_metadata_file(file_path, defaults, translations)
                if item.pop("_name_is_translated", False):
                    item["registry_name"] = script_id
                item["is_script"] = True
                item["is_subcategory"] = False
                by_path[file_path] = item
                visible.append(file_path)
                visited += 1
                if visited % 64 == 0:
                    time.sleep(0.0005)
            visible_by_dir[directory_path] = tuple(visible)

        catalog = {
            "by_path": by_path,
            "visible_by_dir": visible_by_dir,
        }
        _RESOLVED_SCRIPT_CATALOG_CACHE.clear()
        _RESOLVED_SCRIPT_CATALOG_CACHE[runtime_key] = catalog
        return catalog


def _managed_visible_scripts(directory_path, translations=None):
    """Return resolved visible script items for one managed directory."""
    directory_path = os.path.abspath(directory_path)
    if _indexed_directory(directory_path) is None:
        return None
    catalog = _get_resolved_script_catalog(translations)
    return [
        dict(catalog["by_path"][path])
        for path in catalog["visible_by_dir"].get(directory_path, ())
    ]


def category_has_visible_subcategories(category_path):
    """Cheap structural check for sidebar disclosure toggles.

    Mirrors the visibility policy of ``get_subcategories_for_category`` without
    reading every ``category-info.txt``: collapsed sidebar branches only need
    to know whether an expandable child row exists.
    """
    path = str(category_path or "")
    if not path or "://" in path:
        return False
    names = _subcategory_names_in(path)
    if not names:
        return False
    has_adult_child = any(
        adult_content.is_adult_category_key(os.path.join(path, name))
        for name in names
    )
    if not has_adult_child or adult_content.is_adult_content_enabled():
        return True
    return any(
        not adult_content.is_adult_category_key(os.path.join(path, name))
        for name in names
    )


def get_subcategories_for_category(category_path, translations=None, include_hidden_adult=False):
    """Return subcategories for a category using the shared structural index."""
    subcategories = []

    for item_name in _subcategory_names_in(category_path):
        item_path = os.path.join(category_path, item_name)
        defaults = {
            "name": item_name,
            "description": "A subcategory of scripts.",
            "icon": "folder-open",
            "mode": "auto",
        }
        is_virtual_adult = (
            not os.path.isdir(item_path)
            and is_adult_category_path(item_path)
        )
        if is_virtual_adult:
            defaults.update(
                adult_content.ADULT_CATEGORY_DEFAULTS.get(
                    f"{os.path.basename(category_path)}/{item_name}",
                    adult_content.ADULT_CATEGORY_DEFAULTS["game/adult"],
                )
            )
            info_file_path = os.path.join(
                git_scripts_manager.get_bundled_scripts_dir(),
                os.path.basename(category_path),
                item_name,
                "category-info.txt",
            )
        else:
            info_file_path = os.path.join(item_path, "category-info.txt")
        subcat_info = _parse_metadata_file(info_file_path, defaults, translations)
        if item_name == "adult":
            subcat_info['name'] = translations.get("adult", "Adult") if translations else "Adult"
        else:
            subcat_info['name'] = translations.get(item_name, item_name) if translations else item_name
        subcat_info['path'] = item_path
        subcat_info['is_script'] = False
        subcat_info['is_subcategory'] = True

        # The structural index already knows whether this directory contains a
        # visible child category. Resolve it once and derive display_mode from
        # the metadata we just parsed instead of calling get_category_mode(),
        # which would repeat the child check and re-read category-info.txt for
        # leaf categories.
        has_children = bool(_subcategory_names_in(item_path))
        subcat_info['has_subcategories'] = has_children
        if has_children:
            subcat_info['display_mode'] = 'menu'
        else:
            mode = str(subcat_info.get('mode', 'auto')).strip().lower()
            subcat_info['display_mode'] = 'checklist' if mode == 'checklist' else 'menu'

        subcategories.append(subcat_info)

    ordered = sorted(subcategories, key=lambda cat: cat['name'])
    if not include_hidden_adult:
        return adult_content.filter_visible_entries(ordered)
    return ordered

def get_categories(translations=None, include_hidden_adult=False):
    """Return top-level categories from the shared resolved script catalog."""
    categories = []
    if not os.path.isdir(SCRIPTS_DIR):
        return categories

    for script_info in _managed_visible_scripts(SCRIPTS_DIR, translations) or ():
        category_entry = {
            "name": script_info.get("name", os.path.basename(script_info["path"])),
            "path": script_info["path"],
            "icon": script_info.get("icon", "application-x-executable"),
            "description": script_info.get("description", ""),
            "is_script": True,
            "is_new": script_info.get("is_new", False),
            "is_official": script_info.get("is_official", False),
            "is_verified": script_info.get("is_verified", False),
        }
        if script_info.get("registry_name"):
            category_entry["registry_name"] = script_info["registry_name"]
        categories.append(category_entry)

    for category_name in _subcategory_names_in(SCRIPTS_DIR):
        category_path = os.path.join(SCRIPTS_DIR, category_name)
        info_file_path = os.path.join(category_path, "category-info.txt")
        defaults = {
            "name": category_name,
            "description": "A category of scripts.",
            "icon": "folder-open",
            "mode": "auto",
        }
        cat_info = _parse_metadata_file(info_file_path, defaults, translations)
        cat_info["name"] = translations.get(category_name, category_name) if translations else category_name
        cat_info["path"] = category_path
        cat_info["is_script"] = False
        cat_info["has_subcategories"] = has_subcategories(category_path)
        cat_info["display_mode"] = get_category_mode(category_path, translations)
        categories.append(cat_info)

    categories = sorted(categories, key=lambda cat: cat["name"])

    # AUR is an opt-in pseudo-category available only on Arch-family hosts. It is
    # deliberately appended after the localized alphabetical sort so it always
    # remains the final main-menu category.
    compat_keys = {str(key).casefold() for key in get_system_compat_keys()}
    if any(key == "arch" or key.startswith("cachy") for key in compat_keys):
        categories.append({
            "name": translations.get("aur_category", "AUR") if translations else "AUR",
            "path": "aur://catalog",
            "icon": "aur.svg",
            "description": translations.get(
                "aur_category_desc", "Browse packages from the Arch User Repository."
            ) if translations else "Browse packages from the Arch User Repository.",
            "is_script": False,
            "is_aur_category": True,
            "has_subcategories": False,
            "display_mode": "menu",
            "type": "category",
        })
    if not include_hidden_adult:
        return adult_content.filter_visible_entries(categories)
    return categories

def search_aur_entries(query, fuzzy=False):
    """Search the opt-in Rust-owned AUR catalog.

    ``fuzzy`` selects the typo-tolerant fallback and must only follow a direct
    search with no hits.
    """
    if not aur_cache.enabled():
        return []
    return aur_cache.search_entries(query, fuzzy=fuzzy)

def get_repo_entries(translations=None):
    """Return all valid dynamic repository entries from scripts/repos.json."""
    return repo_parser.load_repo_entries(SCRIPTS_DIR, translations)


def appstream_context(translations=None, curated=True):
    """Assemble the AppStream resolution context.

    Returns ``(scripts_dir, curated_entries, category_paths)``. ``curated``
    selects the entry set: True uses the fuller curated set (repository
    entries plus curated scripts — the duplicate-suppression universe the
    GUI resolves against), False uses the repository entries alone.
    ``category_paths`` is always included: without it the Rust category
    mapping drops every non-Homebrew component, so a resolution would miss
    entries the UI offers — and a background derived-cache rebuild
    triggered by such a caller would publish that incomplete generation
    for every other reader.
    """
    entries = (
        _get_appstream_curated_entries(translations)
        if curated
        else get_repo_entries(translations)
    )
    return (SCRIPTS_DIR, entries, _indexed_category_paths())


def _get_appstream_curated_entries(translations=None):
    """Return every LinuxToys-curated offer that should suppress AppStream duplicates."""
    return [
        *get_repo_entries(translations),
        *get_all_scripts_recursive(SCRIPTS_DIR, translations),
    ]


def get_appstream_entries(translations=None):
    """Return the last published AppStream catalog as repository-like entries."""
    return appstream_parser.load_entries(
        SCRIPTS_DIR,
        curated_entries=_get_appstream_curated_entries(translations),
        category_paths=_indexed_category_paths(),
    )


_installed_appstream_entries_cache = None


def get_installed_appstream_entries(native_packages, flatpak_ids, executed_names=(), translations=None, snap_names=None, homebrew_names=None):
    """Materialize only AppStream entries matching the current installed snapshot.

    Memoized on the exact installed-state inputs plus the translations object
    (held by reference so its id cannot be recycled while cached): the
    materialization is expensive (~150 ms) and installed state only changes
    when the snapshot or the registry does, so repeat views hit the cache.
    The returned list must be treated as read-only by callers.
    """
    global _installed_appstream_entries_cache
    if snap_names is None or homebrew_names is None:
        from . import installed_packages

        snapshot = installed_packages.snapshot()
        if snap_names is None:
            snap_names = snapshot.get("snap", ())
        if homebrew_names is None:
            homebrew_names = snapshot.get("homebrew", ())
    key = (
        SCRIPTS_DIR,
        tuple(sorted(str(value) for value in (native_packages or ()))),
        tuple(sorted(str(value) for value in (flatpak_ids or ()))),
        tuple(sorted(str(value) for value in (executed_names or ()))),
        tuple(sorted(str(value) for value in (snap_names or ()))),
        tuple(sorted(str(value) for value in (homebrew_names or ()))),
        id(translations),
    )
    cached = _installed_appstream_entries_cache
    if cached is not None and cached[0] == key and cached[2] is translations:
        return cached[1]

    entries = appstream_parser.get_installed_entries(
        SCRIPTS_DIR,
        native_packages,
        flatpak_ids,
        executed_names=executed_names,
        snap_names=snap_names,
        homebrew_names=homebrew_names,
        curated_entries=_get_appstream_curated_entries(translations),
        category_paths=_indexed_category_paths(),
    )
    _installed_appstream_entries_cache = (key, entries, translations)
    return entries


def search_appstream_entries(query, translations=None, translated_new="new", translated_official="official", fuzzy=False, max_per_category=10, included_sources=None, excluded_sources=None):
    """Search the Rust-owned AppStream catalog without materializing unrelated entries.

    Plugin packages are excluded from the catalog. A query matching a Nix
    extension name resolves to the host application card so the plugin can be
    found and installed from that app's Extensions tab. ``fuzzy`` selects the
    typo-tolerant fallback and must only follow a direct search with no hits.
    ``max_per_category`` caps direct matches per category in Rust after full
    ranking (word-boundary bonus included and adult/unavailable rows excluded);
    zero preserves the full scan. ``included_sources``/``excluded_sources``
    restrict AppStream catalog sources (for example nix/homebrew vs standard
    flatpak/appimage entries) before scoring.
    """
    from . import nix_services

    excluded = {name.casefold() for name in nix_extensions.catalog_wrappers()}
    excluded.update(
        name.casefold() for name in nix_services.unavailable_service_attrs()
    )
    included_sources = {
        str(source or "").strip().casefold()
        for source in (included_sources or ())
        if str(source or "").strip()
    }
    excluded_sources = {
        str(source or "").strip().casefold()
        for source in (excluded_sources or ())
        if str(source or "").strip()
    }

    def entry_sources(info):
        candidates = [info]
        options = info.get("source_options")
        if isinstance(options, (list, tuple)):
            candidates.extend(
                option for option in options if isinstance(option, dict)
            )
        sources = {
            str(
                candidate.get("appstream_source")
                or candidate.get("source")
                or ""
            ).strip().casefold()
            for candidate in candidates
        }
        sources.discard("")
        return sources

    def source_allowed(info):
        sources = entry_sources(info)
        if included_sources and not (sources & included_sources):
            return False
        if excluded_sources and sources and sources <= excluded_sources:
            return False
        return True

    results = list(
        appstream_parser.search_entries(
            SCRIPTS_DIR, query, translated_new, translated_official,
            curated_entries=_get_appstream_curated_entries(translations),
            category_paths=_indexed_category_paths(),
            fuzzy=fuzzy,
            max_per_category=max_per_category,
            excluded_nix_attrs=sorted(excluded),
            included_sources=included_sources,
            excluded_sources=excluded_sources,
        )
    )
    target = str(query or "").strip().casefold()
    filtered = []
    seen = set()
    seen_ids = set()
    for info, score in results:
        attr = str(info.get("nix_name") or "").casefold()
        if attr and attr in excluded:
            continue
        if not source_allowed(info):
            continue
        filtered.append((info, score))
        if attr:
            seen.add(attr)
        entry_id = str(info.get("appstream_id") or "")
        if entry_id:
            seen_ids.add(entry_id)
    for host, score in nix_extensions.search_extensions(target, fuzzy=fuzzy):
        key = host.casefold()
        if key in seen:
            continue
        entry = appstream_parser.find_appstream_entry_by_nix_attr(host)
        if entry is None:
            entry = appstream_parser.find_nix_entry(host)
        if entry is None or not source_allowed(entry):
            continue
        entry_id = str(entry.get("appstream_id") or "")
        if entry_id and entry_id in seen_ids:
            continue
        filtered.append((entry, score))
        seen.add(key)
        if entry_id:
            seen_ids.add(entry_id)
    return filtered


def get_appstream_featured_descriptors(translations=None):
    """Return lightweight review-eligible AppStream candidates for Featured."""
    return appstream_parser.get_featured_descriptors(
        SCRIPTS_DIR,
        curated_entries=_get_appstream_curated_entries(translations),
        category_paths=_indexed_category_paths(),
    )


def materialize_appstream_featured_entries_by_ids(appstream_ids, translations=None):
    """Materialize selected Featured candidates by stable AppStream component ID."""
    return appstream_parser.materialize_featured_entries_by_ids(
        SCRIPTS_DIR,
        appstream_ids,
        curated_entries=_get_appstream_curated_entries(translations),
        category_paths=_indexed_category_paths(),
    )

def get_repository_map():
    """Return internal software names mapped to upstream repositories."""
    repositories = {}

    for entry in get_repo_entries():
        entry_name = str(entry.get("name", "")).strip()
        entry_id = str(
            entry.get("id")
            or entry.get("script")
            or entry_name
        ).strip()
        repo = entry.get("repo")

        if entry_id and isinstance(repo, str) and repo.strip():
            repositories[entry_id.casefold()] = repo.strip()

    for file_path in _get_script_tree_index()["all_scripts"]:
        file_name = os.path.basename(file_path)
        script_id = os.path.splitext(file_name)[0]
        normalized_id = script_id.casefold()
        if normalized_id in repositories:
            continue

        metadata = _parse_metadata_file(file_path, {"repo": ""})
        repo = metadata.get("repo")
        if isinstance(repo, str) and repo.strip():
            repositories[normalized_id] = repo.strip()

    return repositories

_DISPLAY_NAME_CACHE = {"translations": None, "resolved": {}}


def clear_display_name_cache():
    """Drop memoized display names (catalog resync / language change)."""
    _DISPLAY_NAME_CACHE["translations"] = None
    _DISPLAY_NAME_CACHE["resolved"] = {}


def get_display_name(name, translations=None):
    """Resolve an internal script/repository name to its UI display name."""
    if not name:
        return name

    # Removal/auto-revert registry identities store a stable, untranslated
    # prefix so maintenance (expiry pruning) never depends on the UI language.
    # The localized pattern is presentation-only and rendered here.
    text = str(name)
    if text.startswith("Nix: "):
        attr = text[len("Nix: "):].strip()
        try:
            from . import nix_metadata

            record = nix_metadata.index_record(attr) or {}
            display = str(record.get("name") or "").strip()
            if display:
                return f"Nix: {display}"
        except Exception:
            pass
        return text
    for prefix, template_key, default_template in (
        ("Remove: ", "remove_action_name", "Remove {name}"),
        ("Auto-revert: ", "auto_revert_action_name", "Auto-revert {name}"),
    ):
        if text.startswith(prefix):
            target = text[len(prefix):].strip()
            template = (translations or {}).get(template_key, default_template)
            return template.format(name=get_display_name(target, translations))

    # Resolution walks the repo lists and the script tree on every call, which
    # is measurable during startup bursts; memoize per translations object.
    cache = _DISPLAY_NAME_CACHE
    if cache["translations"] is not translations:
        cache["translations"] = translations
        cache["resolved"] = {}
    cache_key = text
    if cache_key in cache["resolved"]:
        return cache["resolved"][cache_key]

    resolved = _resolve_display_name(text, translations)
    cache["resolved"][cache_key] = resolved
    return resolved


def _resolve_display_name(name, translations=None):
    normalized_name = str(name).strip().casefold()

    for entry in get_repo_entries(translations):
        entry_name = str(entry.get("name", "")).strip()
        entry_id = str(
            entry.get("id")
            or entry.get("script")
            or entry_name
        ).strip()
        if entry_id.casefold() == normalized_name:
            return entry_name or name

    file_path = _get_script_tree_index()["scripts_by_id"].get(normalized_name)
    if file_path:
        script_id = os.path.splitext(os.path.basename(file_path))[0]
        metadata = _parse_metadata_file(
            file_path,
            {"name": script_id},
            translations,
        )
        return metadata.get("name", script_id)

    return name

def get_scripts_for_category(category_path, translations=None, include_appstream=True, include_hidden_adult=False):
    """Return scripts and subcategories for one category.

    ``include_appstream=False`` is used by the startup bootstrap so the curated
    LinuxToys interface can be published without waiting for the much larger
    AppStream catalog. Normal callers retain the previous behavior.
    """
    items = []

    if category_path.endswith('.local/linuxtoys/scripts'):
        create_script_name = translations.get('create_new_script_name', 'Create New Script') if translations else 'Create New Script'
        create_script_desc = translations.get('create_new_script_desc', 'Create a new local script') if translations else 'Create a new local script'
        items.append({
            'name': create_script_name,
            'description': create_script_desc,
            'icon': 'document-new',
            'path': category_path,
            'is_script': False,
            'is_subcategory': False,
            'is_create_script': True
        })

    # Managed source paths are represented by the index; Local Scripts and other
    # external paths keep the previous live-filesystem behavior.
    if (
        _indexed_directory(category_path) is None
        and not os.path.isdir(category_path)
        and not is_adult_category_path(category_path)
    ):
        return items

    items.extend(get_subcategories_for_category(
        category_path, translations, include_hidden_adult=include_hidden_adult,
    ))

    if category_path.endswith('sysadm') or category_path.endswith('sysadm/'):
        local_dir = f'{os.environ["HOME"]}/.local/linuxtoys/scripts'
        local_scripts_name = translations.get('local_scripts_name', 'Local Scripts') if translations else 'Local Scripts'
        local_scripts_desc = translations.get('local_scripts_desc', 'Drop your scripts here') if translations else 'Drop your scripts here'
        items.append({
            'name': local_scripts_name,
            'description': local_scripts_desc,
            'icon': 'local-script.svg',
            'mode': 'auto',
            'path': local_dir,
            'is_script': False,
            'is_subcategory': True,
            'has_subcategories': False,
            'display_mode': 'menu'
        })

    managed_scripts = _managed_visible_scripts(category_path, translations)
    if managed_scripts is not None:
        items.extend(managed_scripts)
    else:
        # Local Scripts intentionally remain live and outside the managed cache.
        compat_keys = get_system_compat_keys()
        current_locale = detect_system_language()
        negated_scripts = _get_negated_scripts(category_path, compat_keys)
        for file_name in _script_names_in(category_path):
            file_path = os.path.join(category_path, file_name)
            script_name_without_ext = os.path.splitext(file_name)[0]
            if script_name_without_ext in negated_scripts:
                continue
            if not script_is_compatible(file_path, compat_keys):
                continue
            if not script_is_localized(file_path, current_locale):
                continue
            if is_containerized() and not script_is_container_compatible(file_path):
                continue
            defaults = {
                "name": "No Name", "version": "N/A",
                "description": "",
                "icon": "application-x-executable",
                "reboot": "no",
                "repo": "",
                "revert": "yes",
            }
            script_info = _parse_metadata_file(file_path, defaults, translations)
            if script_info["name"] == "No Name":
                script_info["name"] = script_name_without_ext
            if script_info.pop("_name_is_translated", False):
                script_info["registry_name"] = script_name_without_ext
            script_info["is_script"] = True
            script_info["is_subcategory"] = False
            items.append(script_info)

    items.extend(
        repo_parser.get_entries_for_category(
            SCRIPTS_DIR,
            category_path,
            translations,
        )
    )

    if include_appstream:
        items.extend(
            appstream_parser.get_entries_for_category(
                SCRIPTS_DIR,
                category_path,
                curated_entries=_get_appstream_curated_entries(translations),
                category_paths=_indexed_category_paths(),
            )
        )

    sorted_items = sorted(
        items,
        key=lambda item: (
            not item.get("is_create_script", False),
            not item.get("is_subcategory", False),
            item["name"],
        ),
    )
    if not include_hidden_adult:
        return adult_content.filter_visible_entries(sorted_items)
    return sorted_items

def get_all_scripts_recursive(directory_path, translations=None):
    """Recursively return compatible scripts from the resolved managed catalog."""
    scripts = []
    managed = _indexed_directory(directory_path)
    if managed is None:
        if not os.path.isdir(directory_path):
            return scripts
        # External/local trees preserve the previous live-filesystem behavior.
        compat_keys = get_system_compat_keys()
        current_locale = detect_system_language()
        negated_scripts = _get_negated_scripts(directory_path, compat_keys)
        for entry_kind, item_name in _directory_entries_in(directory_path):
            item_path = os.path.join(directory_path, item_name)
            if entry_kind == "dir":
                scripts.extend(get_all_scripts_recursive(item_path, translations))
                continue
            script_id = os.path.splitext(item_name)[0]
            if script_id in negated_scripts:
                continue
            if not script_is_compatible(item_path, compat_keys):
                continue
            if not script_is_localized(item_path, current_locale):
                continue
            if is_containerized() and not script_is_container_compatible(item_path):
                continue
            defaults = {
                "name": "No Name", "version": "N/A", "description": "",
                "icon": "application-x-executable", "reboot": "no", "repo": "",
            }
            item = _parse_metadata_file(item_path, defaults, translations)
            if ".local/linuxtoys/scripts" in item_path and item["name"] == "No Name":
                item["name"] = script_id
            if item.pop("_name_is_translated", False):
                item["registry_name"] = script_id
            item["is_script"] = True
            item["is_subcategory"] = False
            scripts.append(item)
        return scripts

    catalog = _get_resolved_script_catalog(translations)
    for entry_kind, item_name in _directory_entries_in(directory_path):
        item_path = os.path.join(directory_path, item_name)
        if entry_kind == "dir":
            scripts.extend(get_all_scripts_recursive(item_path, translations))
            continue
        item = catalog["by_path"].get(item_path)
        if item is not None:
            scripts.append(dict(item))
    return scripts


def has_subcategories(category_path):
    """Return whether a category contains any visible subcategory."""
    return bool(_subcategory_names_in(category_path))

def get_category_mode(category_path, translations=None):
    """
    Determine the display mode for a category based on its metadata and content.
    Returns 'menu' for navigation or 'checklist' for bulk operations.

    Important: Categories with subcategories MUST use 'menu' mode.
    Only leaf categories (no subdirectories) can use 'checklist' mode.
    """
    # First check if this category has subcategories
    has_subs = has_subcategories(category_path)

    # Categories with subcategories MUST be in menu mode
    if has_subs:
        return 'menu'

    # For leaf categories (no subcategories), check the metadata preference
    info_file_path = os.path.join(category_path, 'category-info.txt')
    defaults = {
        'mode': 'auto'  # auto, menu, checklist
    }
    cat_info = _parse_metadata_file(info_file_path, defaults, translations)

    mode = cat_info.get('mode', 'auto')

    if mode == 'checklist':
        # Explicit checklist mode - only allowed for leaf categories
        return 'checklist'

    # menu mode or any other value defaults to menu
    return 'menu'


def get_breadcrumb_path(current_path, translations=None):
    """
    Generate a breadcrumb navigation path for nested categories.
    Returns a list of dictionaries with 'name' and 'path' for each level.
    """
    breadcrumbs = []

    # Start from scripts directory
    scripts_path = os.path.abspath(SCRIPTS_DIR)
    current_abs_path = os.path.abspath(current_path)

    # If current path is not within scripts directory, return empty
    if not current_abs_path.startswith(scripts_path):
        return breadcrumbs

    # Get relative path from scripts directory
    rel_path = os.path.relpath(current_abs_path, scripts_path)

    # If we're in the root scripts directory, return empty
    if rel_path == '.':
        return breadcrumbs

    # Build breadcrumb path
    path_parts = rel_path.split(os.sep)
    current_build_path = scripts_path

    for part in path_parts:
        current_build_path = os.path.join(current_build_path, part)

        # Get the display name for this level
        display_name = part
        if translations:
            display_name = translations.get(part, part)

        # Try to get name from category-info.txt if it exists
        info_file = os.path.join(current_build_path, 'category-info.txt')
        if _directory_has_file(current_build_path, 'category-info.txt'):
            defaults = {'name': part}
            cat_info = _parse_metadata_file(info_file, defaults, translations)
            display_name = cat_info.get('name', display_name)

        breadcrumbs.append({
            'name': display_name,
            'path': current_build_path
        })

    return breadcrumbs


def _should_skip_directory(name):
    return name.startswith(".") or name in RESERVED_DIRECTORIES
