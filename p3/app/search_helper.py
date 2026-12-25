"""
Search functionality for LinuxToys application.
Provides search capabilities across script names, descriptions, and categories.
Uses caching for improved performance during runtime.

Works transparently with both git-synced and bundled scripts:
- Scripts are sourced from parser.SCRIPTS_DIR which may be git-synced or bundled
- Automatically filters hidden directories (e.g., .git) from git-synced repos
- Includes local scripts from ~/.local/linuxtoys/scripts
"""

import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from . import (
    adult_content,
    appstream_parser,
    fuzzy_search,
    installed_packages,
    native_catalog,
    parser,
    popularity,
    registry_utils,
    search_filters,
    _catalog_rs,
)
from .compat import (
    get_system_compat_keys,
    script_is_compatible,
    script_is_localized,
    is_containerized,
    script_is_container_compatible,
    get_revert_capability,
    should_enable_manual_revert,
)
from .lang_utils import detect_system_language
from .gtk_common import resolve_symbolic_icon
from .revert_helper import _get_executed_script_names
from .official_index import is_verified_script, is_verified_name


DEFAULT_MAX_RESULTS_PER_CATEGORY = 5
OTHER_PACKAGE_SOURCES = frozenset({"aur", "nix", "homebrew"})


def _source_filter_requests_other_source(value):
    """Return True/False for an explicit source filter, None when unset."""
    source = str(value or "").strip().casefold()
    if not source:
        return None
    if source in OTHER_PACKAGE_SOURCES:
        return True
    return any(source.startswith(f"{name}:") for name in OTHER_PACKAGE_SOURCES)


def _iter_completed_futures(future_map):
    """Yield futures as they finish without importing another public iterator."""
    pending = set(future_map)
    while pending:
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        yield from done


class ScriptCache:
    """
    Caches available scripts based on system compatibility.
    Built on app startup to provide fast searches without traversing directories.

    The cache stores:
    - All compatible scripts filtered by system compat keys
    - Locale-specific scripts
    - Container compatibility
    - Optimization script visibility state
    - Removable state (whether the script can currently be uninstalled)
    """

    def __init__(self):
        self.scripts = []  # List of cached script info dicts
        self.is_populated = False
        self.system_compat_keys = get_system_compat_keys()
        self.current_locale = detect_system_language()
        self.is_containerized = is_containerized()
        self._removable_cache = {}  # script_path -> bool
        self._removable_state_key = None  # signature the cache was built from
        self._removable_scripts_cache = []  # cached removable entries
        self._removable_scripts_state_key = None
        self._registry_names_cache = None
        self.generation = 0  # Explicit content generation for derived search indexes

    def populate(self, translations=None):
        """
        Populate the cache with all available scripts for the current system.
        This should be called once on app startup.

        Args:
            translations: Dictionary of translations for script names/descriptions
        """
        if self.is_populated:
            return  # Already populated

        self.scripts = []
        self._removable_cache = {}
        self._removable_scripts_cache = []
        self._removable_scripts_state_key = None
        scripts_dir = parser.SCRIPTS_DIR

        self._collect_scripts_from_directory(scripts_dir, translations)

        for repo_item in parser.get_repo_entries(translations):
            self.scripts.append(repo_item)

        for appstream_item in parser.get_appstream_entries(translations):
            self.scripts.append(appstream_item)

        local_scripts_dir = f'{os.environ.get("HOME", "")}/.local/linuxtoys/scripts'
        if os.path.isdir(local_scripts_dir):
            self._collect_scripts_from_directory(local_scripts_dir, translations)

        self._populate_removable_cache()
        self._registry_names_cache = None

        self.is_populated = True
        self.generation += 1
        self._mark_removable_state_current()

    def populate_from_category_cache(self, category_cache):
        """Build the search cache from already parsed category data.

        This avoids a second recursive filesystem walk during startup. Repository
        entries and normal scripts are deduplicated by their stable path/virtual path.
        """
        if self.is_populated:
            return

        self.scripts = []
        self._removable_cache = {}
        self._removable_scripts_cache = []
        self._removable_scripts_state_key = None
        seen = set()

        def add_item(item):
            if not item.get("is_script"):
                return
            key = item.get("path") or (
                "repo-name", item.get("name", "").casefold()
            )
            if key in seen:
                return
            seen.add(key)
            self.scripts.append(item)

        for category in category_cache.get_categories():
            add_item(category)

        for scripts in category_cache.scripts_by_category.values():
            for item in scripts:
                add_item(item)

        self._populate_removable_cache()
        self._registry_names_cache = None
        self.is_populated = True
        self.generation += 1
        self._mark_removable_state_current()

    def _collect_scripts_from_directory(self, directory_path, translations=None):
        """Recursively collect scripts from a directory."""
        if not os.path.isdir(directory_path):
            return

        # Get the set of scripts that should be hidden due to negation
        negated_scripts = parser._get_negated_scripts(directory_path, self.system_compat_keys)

        for item_name in os.listdir(directory_path):
            # Important for git-synced scripts which include .git directory
            if item_name.startswith('.'):
                continue

            item_path = os.path.join(directory_path, item_name)

            if item_name.endswith('.sh') and os.path.isfile(item_path):
                # Check if this script is negated by another compatible script
                script_name_without_ext = os.path.splitext(item_name)[0]
                if script_name_without_ext in negated_scripts:
                    continue

                if not script_is_compatible(item_path, self.system_compat_keys):
                    continue
                if not script_is_localized(item_path, self.current_locale):
                    continue
                if self.is_containerized and not script_is_container_compatible(item_path):
                    continue
                defaults = {
                    'name': 'No Name',
                    'version': 'N/A',
                    'description': '',
                    'icon': 'application-x-executable',
                    'reboot': 'no',
                    'repo': '',
                }
                script_info = parser._parse_metadata_file(item_path, defaults, translations)

                script_info['path'] = item_path

                # For local scripts, use filename if no name was found
                is_local_script = '.local/linuxtoys/scripts' in item_path
                if is_local_script and script_info['name'] == 'No Name':
                    script_info['name'] = os.path.splitext(item_name)[0]

                script_info['is_script'] = True
                script_info['is_subcategory'] = False
                self.scripts.append(script_info)

            elif os.path.isdir(item_path):
                self._collect_scripts_from_directory(item_path, translations)

    def get_all_scripts(self):
        """Get all cached scripts."""
        return self.scripts.copy()

    def get_registry_names(self):
        """Return the cached set of registry/display names used by the catalog."""
        if self._registry_names_cache is None:
            self._registry_names_cache = frozenset(
                name for name in (
                    str(info.get("registry_name") or info.get("name") or "").strip()
                    for info in self.scripts
                )
                if name
            )
        return self._registry_names_cache

    @staticmethod
    def _is_registered(script_info, executed_names):
        """Match Registry entries by stable identity, with display-name fallback."""
        script_name = str(script_info.get("name", "") or "").strip()
        registry_name = str(
            script_info.get("registry_name", script_name) or ""
        ).strip()

        return (
            registry_name in executed_names
            or (
                registry_name != script_name
                and script_name in executed_names
            )
        )

    def _removable_state_signature(self):
        """Identity of every input the removable cache is derived from."""
        snapshot = installed_packages.snapshot()
        flatpak = tuple(
            sorted(
                (str(app_id), tuple(sorted(str(scope) for scope in scopes)))
                for app_id, scopes in (snapshot.get("flatpak") or {}).items()
            )
        )
        return (
            self.generation,
            bool(snapshot.get("loaded")),
            snapshot.get("manager"),
            tuple(sorted(str(value) for value in (snapshot.get("native") or ()))),
            flatpak,
            tuple(sorted(str(value) for value in (snapshot.get("snap") or ()))),
            tuple(sorted(str(value) for value in (snapshot.get("homebrew") or ()))),
            tuple(sorted(str(value) for value in (snapshot.get("nix") or ()))),
            registry_utils.registry_file_signature(),
        )

    def _compute_removable_state(self, script_info, executed_names):
        """Return whether one cached script can currently be uninstalled."""
        script_path = script_info.get("path", "")
        is_appstream = bool(script_info.get("is_appstream_entry"))
        # AppStream entries can be installed outside LinuxToys (or from a
        # non-default source of a merged card). Their observed package state is
        # therefore part of removability, not just Registry state. Provider
        # features with any registry transaction (even operation-less) also
        # count as installed.
        if is_appstream:
            return installed_packages.appstream_removable(
                script_info, executed_names
            )

        # Provider features (Homebrew, Flathub, Snapcraft, Paru, Gear Lever)
        # count as installed with ANY registry transaction, even one without
        # recorded operations (e.g. Flathub only adds a remote); the dependency
        # gate overlays the removal block.
        registered = self._is_registered(script_info, executed_names)
        if not registered:
            registered = installed_packages.provider_has_transaction(script_info)

        if script_info.get("appstream_source") in ("homebrew", "nix"):
            return (
                installed_packages.installed_source(script_info, executed_names)
                is not None
            )

        if script_info.get("is_repo_entry"):
            return registered

        if (
            not script_info.get("is_script")
            or not script_path
            or not os.path.isfile(script_path)
        ):
            return False

        if not script_info.get("name"):
            return False

        revert_capability = get_revert_capability(
            script_path,
            self.system_compat_keys,
        )
        if revert_capability == "no":
            return False

        if revert_capability == "internal":
            return registered

        if not should_enable_manual_revert(
            script_path,
            self.system_compat_keys,
        ):
            return False

        return registered

    def _populate_removable_cache(self):
        """
        Pre-compute the removable state for every cached script.

        This avoids repeatedly opening the registry file and re-reading each
        script's revert header while browsing categories or search results.
        """
        executed_names = _get_executed_script_names()
        removable_cache = {}
        removable_scripts = []
        for script_info in self.scripts:
            state = self._compute_removable_state(script_info, executed_names)
            script_path = script_info.get("path", "")
            if script_path:
                removable_cache[script_path] = state
            if state:
                removable_scripts.append(script_info)
        self._removable_cache = removable_cache
        self._removable_scripts_cache = removable_scripts
        self._removable_scripts_state_key = None

    def _mark_removable_state_current(self):
        """Record the state signature the removable cache now reflects."""
        self._removable_state_key = self._removable_state_signature()
        self._removable_scripts_state_key = (
            self.generation,
            self._removable_state_key,
        )

    def refresh_removable_cache(self):
        """
        Refresh only the removable state of cached scripts.

        This re-reads the action registry without rebuilding script metadata,
        compatibility information, translations, or categories.
        """
        state_key = self._removable_state_signature()
        if self._removable_state_key == state_key:
            return
        self._populate_removable_cache()
        self._removable_state_key = state_key
        self._removable_scripts_state_key = (self.generation, state_key)

    def get_removable_scripts(self):
        """Return cached scripts that can currently be removed."""
        self.refresh_removable_cache()
        state_key = (self.generation, self._removable_state_key)
        if self._removable_scripts_state_key != state_key:
            self._removable_scripts_cache = [
                script_info
                for script_info in self.scripts
                if self.is_script_removable(script_info)
            ]
            self._removable_scripts_state_key = state_key
        return self._removable_scripts_cache.copy()

    def is_script_removable(self, script_info):
        script_path = script_info.get("path", "")
        if script_path and script_path in self._removable_cache:
            return self._removable_cache[script_path]

        value = self._compute_removable_state(
            script_info, _get_executed_script_names()
        )
        if script_path:
            self._removable_cache[script_path] = value
        return value

    def update_removable_for_script(self, script_info):
        """
        Recompute the removable state for a single script.
        """
        script_path = script_info.get("path", "")
        if not script_path:
            return

        # Remove the previous value so is_script_removable() performs
        # a direct registry-based computation instead of returning stale data.
        self._removable_cache.pop(script_path, None)
        self._removable_cache[script_path] = self.is_script_removable(script_info)
        self._removable_scripts_cache = []
        self._removable_scripts_state_key = None

    def invalidate(self):
        """Invalidate the cache, forcing repopulation on next use."""
        self.is_populated = False
        self.scripts = []
        self._removable_cache = {}
        self._removable_state_key = None
        self._removable_scripts_cache = []
        self._removable_scripts_state_key = None
        self._registry_names_cache = None
        self.generation += 1

    def refresh_for_translations(self, translations):
        """
        Invalidate and repopulate the cache with new translations.
        Call this when language settings change.

        Args:
            translations: Updated dictionary of translations
        """
        self.invalidate()
        self.populate(translations)


class CategoryCache:
    """
    Caches all categories and their scripts for fast navigation.
    Built on app startup to provide fast category/script loading without traversing directories.

    The cache stores:
    - All top-level categories with their metadata
    - All scripts for each category
    - Subcategory information
    - All filtered by system compatibility
    """

    def __init__(self):
        self.categories = []  # List of cached category info dicts
        self.scripts_by_category = {}  # Dict mapping category path -> list of scripts
        self.is_populated = False
        self.system_compat_keys = get_system_compat_keys()
        self.current_locale = detect_system_language()
        self.is_containerized = is_containerized()
        self._translations = None
        self._appstream_by_category = {}
        self._appstream_lock = threading.RLock()

    def populate(
        self,
        translations=None,
        top_level_ready=None,
        top_level_ready_min_scripts=0,
        max_workers=1,
    ):
        """Populate category data from the scripts tree.

        The scripts-tree structure is built once before the walk. Top-level
        categories are parsed first and published progressively, followed by
        dynamically discovered nested categories. The default single worker is
        intentional: the parse is Python/GIL-bound, so extra workers were both
        slower on the real cache and starved the GTK main loop's Python
        callbacks while the user browsed categories during startup/sync.

        ``top_level_ready`` retains the progressive startup contract: it receives a
        stable snapshot as soon as enough top-level normal scripts are available, or
        once all top-level work finishes for small trees.
        """
        if self.is_populated:
            return

        self.categories = []
        self.scripts_by_category = {}
        self._translations = translations
        with self._appstream_lock:
            self._appstream_by_category = {}

        # Build shared structural state before the pool starts. Without this, several
        # workers could all arrive at the tree-cache initialization lock together and
        # gain no useful parallelism during their first category lookup.
        parser.prepare_script_tree_index()
        self.categories = parser.get_categories(translations, include_hidden_adult=True)

        # Warm repository-list parsing once before category workers fan out. Every
        # category consults this shared dataset; doing the first load here avoids
        # several workers redundantly scanning scripts/lists on the same cold miss.
        parser.get_repo_entries(translations)

        top_level_paths = []
        seen_top_level = set()
        for category in self.categories:
            if category.get('is_script'):
                continue
            category_path = category.get('path', '')
            if not category_path:
                continue
            category_path = os.path.abspath(category_path)
            if category_path in seen_top_level or not os.path.isdir(category_path):
                continue
            seen_top_level.add(category_path)
            top_level_paths.append(category_path)

        minimum_scripts = max(0, int(top_level_ready_min_scripts or 0))
        worker_count = max(1, min(int(max_workers or 1), len(top_level_paths) or 1))
        top_level_published = False
        top_level_script_count = 0
        completed_top_level = set()
        nested_paths = []

        def publish_top_level(force=False):
            nonlocal top_level_published
            if top_level_published or top_level_ready is None:
                return
            if not force and minimum_scripts > 0 and top_level_script_count < minimum_scripts:
                return

            categories_snapshot = self.categories.copy()
            scripts_snapshot = {
                path: items.copy()
                for path, items in self.scripts_by_category.items()
            }
            top_level_published = True
            top_level_ready(categories_snapshot, scripts_snapshot)

        def parse_category(category_path):
            # Keep AppStream off the startup-critical category walk. The normal
            # LinuxToys tree is enough to render the interface immediately; the
            # larger AppStream dataset is merged after the structural walk.
            scripts = parser.get_scripts_for_category(
                category_path, translations, include_appstream=False,
                include_hidden_adult=True,
            )
            popularity.sort_for_browse(scripts)
            # Yield briefly between categories. This walk runs off GTK while
            # the user may already be browsing; a tiny sleep releases the GIL
            # so the main loop's Python callbacks are not starved by a tight
            # background bytecode loop.
            time.sleep(0.001)
            return category_path, scripts

        # Phase 1: top-level categories. Completion order is intentionally allowed to
        # differ from source order for latency, while consumers still iterate the
        # original category list and therefore retain stable display ordering.
        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="linuxtoys-category",
        ) as executor:
            futures = {
                executor.submit(parse_category, path): path
                for path in top_level_paths
            }

            for future in _iter_completed_futures(futures):
                category_path = futures[future]
                try:
                    _, scripts = future.result()
                except Exception as error:
                    print(f"Error parsing category {category_path}: {error}")
                    scripts = []

                self.scripts_by_category[category_path] = scripts
                completed_top_level.add(category_path)

                for item in scripts:
                    if item.get('is_subcategory'):
                        subcategory_path = item.get('path', '')
                        if subcategory_path:
                            nested_paths.append(os.path.abspath(subcategory_path))
                    elif item.get('is_script') and not item.get('is_create_script'):
                        top_level_script_count += 1

                if minimum_scripts > 0:
                    publish_top_level()

            publish_top_level(force=True)

            # Phase 2: nested categories. Use a dynamic queue because parsing one
            # category reveals its children. The coordinator alone owns ``visited``
            # and cache mutation; workers only return plain parsed data.
            visited = set(completed_top_level)
            pending = {}

            def submit_nested(path):
                path = os.path.abspath(path)
                if (
                    path in visited
                    or path in pending.values()
                    or (
                        not os.path.isdir(path)
                        and not parser.is_adult_category_path(path)
                    )
                ):
                    return
                visited.add(path)
                pending[executor.submit(parse_category, path)] = path

            for path in nested_paths:
                submit_nested(path)

            while pending:
                done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
                for future in done:
                    category_path = pending.pop(future)
                    try:
                        _, scripts = future.result()
                    except Exception as error:
                        print(f"Error parsing category {category_path}: {error}")
                        scripts = []

                    self.scripts_by_category[category_path] = scripts
                    for item in scripts:
                        if item.get('is_subcategory'):
                            subcategory_path = item.get('path', '')
                            if subcategory_path:
                                submit_nested(subcategory_path)

        # AppStream intentionally remains Rust-owned here. Category entries cross
        # the PyO3 boundary only when that category is actually opened. This keeps
        # startup from materializing the complete AppStream catalog category-by-category.
        self.is_populated = True

    def get_categories(self):
        """Get all cached root categories visible under the current policy."""
        return adult_content.filter_visible_entries(self.categories)

    def get_scripts_for_category(self, category_path):
        """Return one category, lazily materializing its AppStream entries.

        The structural LinuxToys items are populated at startup. AppStream remains
        inside ``AppStreamCatalog`` until this method is called for a real cached
        category; the materialized slice is then retained for subsequent visits.
        """
        category_path = os.path.abspath(category_path)
        structural = self.scripts_by_category.get(category_path)
        if structural is None:
            return []

        # Rank the complete category in Rust. The structural LinuxToys slice is
        # small; AppStream stays indexed/native until the final ordered category is
        # materialized, avoiding Python-side AppStream scoring and a second sort.
        with self._appstream_lock:
            result = self._appstream_by_category.get(category_path)
            if result is None:
                try:
                    result = appstream_parser.get_browse_entries_for_category(
                        parser.SCRIPTS_DIR,
                        category_path,
                        structural,
                        popularity.KNOWN_POPULAR,
                        curated_entries=parser._get_appstream_curated_entries(self._translations),
                        category_paths=parser._indexed_category_paths(),
                    )
                except Exception as error:
                    print(f"Error loading AppStream category {category_path}: {error}")
                    result = structural.copy()
                    popularity.sort_for_browse(result)
                self._appstream_by_category[category_path] = result
        return adult_content.filter_visible_entries(result)

    def get_linuxtoys_special_categories(self, translations=None):
        """Return a flat list of categories containing LinuxToys-curated items."""
        translations = translations or {}
        categories = []

        for category_path, items in self.scripts_by_category.items():
            real_path = os.path.abspath(category_path)
            if adult_content.is_adult_category_key(real_path):
                continue
            curated = [
                item for item in items
                if not adult_content.is_adult_entry(item)
                and not item.get("is_subcategory")
                and not item.get("is_create_script")
                and popularity.is_linuxtoys_curated(item)
            ]
            if not curated:
                continue

            info = None

            for candidate in self.categories:
                candidate_path = candidate.get("path", "")
                if candidate_path and os.path.abspath(candidate_path) == real_path:
                    info = candidate.copy()
                    break

            if info is None:
                parent_path = os.path.dirname(real_path)
                for candidate in parser.get_subcategories_for_category(
                    parent_path, translations, include_hidden_adult=True
                ):
                    candidate_path = candidate.get("path", "")
                    if candidate_path and os.path.abspath(candidate_path) == real_path:
                        info = candidate.copy()
                        break

            if info is None:
                # Defensive fallback for a category that exists in the cache but has
                # no parser metadata. Keep it navigable rather than dropping its apps.
                leaf = os.path.basename(real_path)
                info = {
                    "name": translations.get(leaf, leaf.replace("_", " ").title()),
                    "description": "",
                    "icon": resolve_symbolic_icon("folder-symbolic"),
                    "type": "category",
                    "is_script": False,
                    "is_subcategory": True,
                }

            if adult_content.is_adult_category_info(info):
                continue

            info["path"] = f"specials://category/{len(categories)}"
            info["type"] = "category"
            info["is_script"] = False
            info["is_subcategory"] = True
            info["is_linuxtoys_specials_category"] = True
            info["specials_category_path"] = real_path
            categories.append(info)

        categories.sort(key=lambda item: item.get("name", "").casefold())
        return categories

    def get_linuxtoys_special_scripts(self, category_path):
        """Return only LinuxToys-curated items from one real category path."""
        real_path = os.path.abspath(category_path)
        items = [
            item for item in self.scripts_by_category.get(real_path, ())
            if not adult_content.is_adult_entry(item)
            and not item.get("is_subcategory")
            and not item.get("is_create_script")
            and popularity.is_linuxtoys_curated(item)
        ]
        popularity.sort_for_browse(items)
        return items

    def invalidate(self):
        """Invalidate the cache, forcing repopulation on next use."""
        self.is_populated = False
        self.categories = []
        self.scripts_by_category = {}
        self._translations = None
        with self._appstream_lock:
            self._appstream_by_category = {}

    def refresh_for_translations(self, translations):
        """
        Invalidate and repopulate the cache with new translations.
        Call this when language settings change.

        Args:
            translations: Updated dictionary of translations
        """
        self.invalidate()
        self.populate(translations)


class SearchResult:
    """Represents a single search result."""

    def __init__(self, item_info, match_type, match_score):
        self.item_info = item_info
        self.match_type = match_type  # 'name', 'description', 'category'
        self.match_score = match_score  # Higher score = better match

    def __lt__(self, other):
        # Relevance remains authoritative. Flathub popularity is only a tie-breaker
        # when both equally relevant results have real cached Flathub scores.
        if self.match_score != other.match_score:
            return self.match_score > other.match_score

        own_popularity = popularity.flathub_search_tiebreak(self.item_info)
        other_popularity = popularity.flathub_search_tiebreak(other.item_info)
        if (
            own_popularity is not None
            and other_popularity is not None
            and own_popularity != other_popularity
        ):
            return own_popularity > other_popularity

        return self.item_info.get('name', '').lower() < other.item_info.get('name', '').lower()


class SearchEngine:
    """Main search engine for LinuxToys."""

    SEARCH_ALIASES = {
        "r": ("positron", "rstudio"),
    }

    def __init__(self, translations=None, script_cache=None):
        self.translations = translations or {}
        self.system_compat_keys = get_system_compat_keys()
        self.current_locale = detect_system_language()
        self.script_cache = script_cache or ScriptCache()
        self._rust_search_index = None
        self._rust_search_index_token = None
        self._rust_search_items = []

    def update_translations(self, translations):
        """
        Update translations for the search engine and invalidate cache.
        The cache will be repopulated with new translations in background.

        Args:
            translations: Dictionary of translations
        """
        self.translations = translations
        self._rust_search_index = None
        self._rust_search_index_token = None
        self._rust_search_items = []

        # Invalidate cache and repopulate with new translations in a background thread
        def refresh_cache():
            try:
                self.script_cache.refresh_for_translations(translations)
            except Exception as e:
                print(f"Error refreshing search cache for translations: {e}")

        import threading
        threading.Thread(target=refresh_cache, daemon=True).start()

    def set_cache(self, script_cache):
        """Set the script cache to use."""
        self.script_cache = script_cache
        self._rust_search_index = None
        self._rust_search_index_token = None
        self._rust_search_items = []

    def _ensure_rust_search_index(self):
        """Build the immutable Rust-side search index for the current ScriptCache."""
        scripts = self.script_cache.scripts
        # Do not use id(scripts) as a cache generation. CPython may reuse object
        # addresses after an old list dies, and length says nothing about content.
        token = (self.script_cache, self.script_cache.generation)
        if self._rust_search_index_token == token and self._rust_search_index is not None:
            return

        rows = []
        indexed_items = []
        for script_info in scripts:
            # AppStream already lives in AppStreamCatalog. Do not duplicate thousands
            # of its strings into the generic Rust SearchIndex.
            if script_info.get("is_appstream_entry"):
                continue
            indexed_items.append(script_info)
            name = str(script_info.get("name", "") or "").casefold()
            description = str(script_info.get("description", "") or "").casefold()
            developer = str(script_info.get("developer", "") or "").casefold()
            aliases = tuple(self.SEARCH_ALIASES.get(name, ()))
            packages = tuple(
                package.casefold()
                for package in self._searchable_package_names(script_info)
            )

            if script_info.get("is_repo_entry"):
                official = is_verified_name(script_info.get("name", ""))
            else:
                official = is_verified_script(script_info.get("path", ""))

            rows.append((
                name,
                description,
                developer,
                aliases,
                packages,
                bool(script_info.get("is_new", False)),
                bool(official),
            ))

        self._rust_search_index = _catalog_rs.build_search_index(rows)
        self._rust_search_items = indexed_items
        self._rust_search_index_token = token

    @staticmethod
    def _is_other_package_source(script_info):
        """Return whether an entry belongs to AUR/Nix/Homebrew fallback sources."""
        if script_info.get("is_aur_entry"):
            return True
        source = str(
            script_info.get("appstream_source") or script_info.get("source") or ""
        ).strip().casefold()
        return source in OTHER_PACKAGE_SOURCES

    def search(self, query, max_results=DEFAULT_MAX_RESULTS_PER_CATEGORY, filters=None):
        """
        Search for scripts matching the query using the cache.
        Returns results grouped by category for improved UX.

        Standard LinuxToys/AppStream/AppImage results are searched first.
        AUR, Nix and Homebrew ("Other Packages") sources are only consulted
        when no standard result matches the query and active filters.

        Args:
            query: Search string
            max_results: Maximum number of results to return (per category)
            filters: Category/source/installation state from ``search_filters``

        Returns:
            List of category groups: [
                {
                    'category_name': 'Category Name',
                    'category_path': '/path/to/category',
                    'best_match_score': 95,  # Highest score in this category
                    'scripts': [SearchResult, ...]  # Sorted by relevance
                },
                ...
            ]
            Sorted by best_match_score (descending)
        """
        if not query or len(query.strip()) < 2:
            return []

        query = query.strip().casefold()
        results = []

        # "linuxtoys" is a special discovery filter: show everything curated by
        # LinuxToys, plus AppStream entries explicitly selected as KNOWN_POPULAR.
        if query == "linuxtoys":
            self._search_linuxtoys_entries(results)
            results = self._filter_results(
                results, filters, search_filters.SCOPE_STANDARD
            )
        else:
            active_scope_filters = search_filters.filters_for_scope(
                filters, search_filters.SCOPE_STANDARD
            )
            active_filters = search_filters.has_active_filters(
                active_scope_filters
            )
            max_per_category = (
                max_results if max_results > 0 and not active_filters else 0
            )
            source_filter_kind = _source_filter_requests_other_source(
                active_scope_filters.get("source", "")
            )
            other_source_filter = source_filter_kind is True
            standard_source_filter = source_filter_kind is False

            # Standard sources: LinuxToys scripts/repositories plus standard
            # AppStream/AppImage/Flatpak/Snap entries. An explicit Other
            # Packages source filter skips this pass entirely.
            if not other_source_filter:
                self._search_cached_scripts(
                    query,
                    results,
                    max_per_category,
                    other_sources=False,
                )
                results = self._filter_results(
                    results, filters, search_filters.SCOPE_STANDARD
                )

            # Other Packages fallback: AUR, Nix and Homebrew are only shown
            # when the standard catalog has no matching entries.
            if not results and not standard_source_filter:
                other_results = []
                self._search_cached_scripts(
                    query,
                    other_results,
                    max_per_category,
                    other_sources=True,
                )
                results = self._filter_results(
                    other_results, filters, search_filters.SCOPE_STANDARD
                )

            # Direct search found no exact or partial match anywhere;
            # fall back to typo-tolerant matching, still preferring standard
            # sources over Other Packages.
            if not results and not other_source_filter:
                fuzzy_results = []
                self._search_cached_scripts_fuzzy(
                    query, fuzzy_results, other_sources=False
                )
                results = self._filter_results(
                    fuzzy_results, filters, search_filters.SCOPE_STANDARD
                )
            if not results and not standard_source_filter:
                fuzzy_other_results = []
                self._search_cached_scripts_fuzzy(
                    query, fuzzy_other_results, other_sources=True
                )
                results = self._filter_results(
                    fuzzy_other_results, filters, search_filters.SCOPE_STANDARD
                )

        grouped = self._group_results_by_category(results, max_results)

        return grouped

    def search_aur_only(self, query, max_results=DEFAULT_MAX_RESULTS_PER_CATEGORY, filters=None):
        """Search only the enabled AUR catalog.

        This is used while the user is browsing the AUR pseudo-category. It
        deliberately bypasses normal scripts, AppStream, smart category matches,
        and LinuxToys' special discovery query so the search field behaves as a
        local filter for the AUR catalog.
        """
        if not query or len(query.strip()) < 2:
            return []

        query = query.strip().casefold()
        results = [
            SearchResult(script_info, "script", int(base_score))
            for script_info, base_score in parser.search_aur_entries(query)
        ]
        if not results:
            results = [
                SearchResult(script_info, "script", int(base_score))
                for script_info, base_score in parser.search_aur_entries(
                    query, fuzzy=True
                )
            ]
        results = self._filter_results(results, filters, search_filters.SCOPE_AUR)
        return self._group_results_by_category(results, max_results)

    def search_homebrew_only(self, query, max_results=DEFAULT_MAX_RESULTS_PER_CATEGORY, filters=None):
        """Filter the current Homebrew category without global discovery/navigation."""
        if not query or len(query.strip()) < 2:
            return []
        normalized = query.strip().casefold()
        results = [SearchResult(info, "script", int(score))
                   for info, score in appstream_parser.search_homebrew_entries(normalized)]
        if not results:
            results = [SearchResult(info, "script", int(score))
                       for info, score in appstream_parser.search_homebrew_entries(
                           normalized, fuzzy=True
                       )]
        results = self._filter_results(
            results, filters, search_filters.SCOPE_HOMEBREW
        )
        return self._group_results_by_category(results, max_results)

    def search_nix_only(self, query, max_results=DEFAULT_MAX_RESULTS_PER_CATEGORY, kind=None, filters=None):
        """Filter the current Nix category without global discovery/navigation."""
        if not query or len(query.strip()) < 2:
            return []
        normalized = query.strip().casefold()
        results = [
            SearchResult(info, "script", int(score))
            for info, score in appstream_parser.search_nix_entries(
                normalized, kind=kind
            )
        ]
        if not results:
            results = [
                SearchResult(info, "script", int(score))
                for info, score in appstream_parser.search_nix_entries(
                    normalized, kind=kind, fuzzy=True
                )
            ]
        results = self._filter_results(results, filters, search_filters.SCOPE_NIX)
        # Services are the largest homogeneous Nix slice (over a thousand on
        # NixOS). The lower package-search cap would silently cut that list at
        # 50 even though the result cards are populated lazily.
        limit = (
            max(max_results, 5000)
            if kind == "service"
            or normalized.startswith("service.")
            or kind == "hardware"
            or normalized.startswith("hardware.")
            else max_results
        )
        # This is the local filter inside the Nix Packages browser: keep its
        # results in that catalog even when the API also gives each package an
        # application category.
        return self._group_results_by_category(results, limit, force_nix_group=True)

    def search_native_only(self, query, max_results=DEFAULT_MAX_RESULTS_PER_CATEGORY, filters=None):
        """Filter the Native Packages category without global discovery/navigation.

        Native Packages contains both AppStream-backed applications with a
        native source and standalone native packages without AppStream metadata.
        Results stay in the Native Packages group, matching the source-scoped
        search behavior of AUR/Homebrew/Nix in Other Packages.
        """
        if not query or len(query.strip()) < 2:
            return []
        normalized = query.strip().casefold()
        results = [
            SearchResult(info, "script", int(score))
            for info, score in appstream_parser.search_native_entries(normalized)
        ]
        results.extend(
            SearchResult(info, "script", int(score))
            for info, score in native_catalog.search_entries(normalized, limit=200)
        )
        if not results:
            results = [
                SearchResult(info, "script", int(score))
                for info, score in appstream_parser.search_native_entries(
                    normalized, fuzzy=True
                )
            ]
            results.extend(
                SearchResult(info, "script", int(score))
                for info, score in native_catalog.search_entries(
                    normalized, limit=200, fuzzy=True
                )
            )
        results = self._filter_results(
            results, filters, search_filters.SCOPE_NATIVE
        )
        return self._group_results_by_category(
            results, max_results, force_native_group=True
        )

    def search_other_packages_only(
        self,
        query: str,
        max_results: int = DEFAULT_MAX_RESULTS_PER_CATEGORY,
        filters: dict[str, str] | None = None,
    ) -> list[dict]:
        """Search AUR, Homebrew, Nix and Native sources together for Other Packages.

        max_results is applied per source so no single large catalog starves
        the others. Each source keeps its existing result-group shape, including
        its category path and localized title, so the regular result renderer can
        display the groups unchanged.
        """
        if not query or len(query.strip()) < 2:
            return []
        # Keep the same AUR, Homebrew, Nix, Native order as the category's source
        # cards. Other Packages contains the Nix package catalog only; services
        # and hardware live inside the Nix category itself.
        return [
            *self.search_aur_only(query, max_results=max_results, filters=filters),
            *self.search_homebrew_only(
                query, max_results=max_results, filters=filters
            ),
            *self.search_nix_only(
                query, max_results=max_results, kind="package", filters=filters
            ),
            *self.search_native_only(
                query, max_results=max_results, filters=filters
            ),
        ]

    def _filter_results(self, results, filters, scope):
        """Apply adult visibility and the scope's shared search filters."""
        active = search_filters.filters_for_scope(filters, scope)
        selected = active.get("category", "")
        adult_scope = (
            scope == search_filters.SCOPE_STANDARD
            and adult_content.is_adult_content_enabled()
            and adult_content.is_adult_category_key(selected)
        )
        has_active = search_filters.has_active_filters(active)
        registry_data = None
        visible = []
        for result in results:
            if adult_content.is_adult_entry(result.item_info) and not adult_scope:
                continue
            if not has_active:
                visible.append(result)
                continue
            if registry_data is None:
                registry_data = search_filters.registry_snapshot()
            if search_filters.entry_matches_filters(
                result.item_info, active, registry_data
            ):
                visible.append(result)
        return visible

    def _group_results_by_category(
        self,
        results,
        max_results_per_category,
        force_nix_group=False,
        force_native_group=False,
    ):
        """
        Group search results by category and sort appropriately.
        Scripts without a proper category are kept as 'Uncategorized' without a header.

        Args:
            results: List of SearchResult objects
            max_results_per_category: Max results to include per category

        Returns:
            List of category group dicts sorted by best match score
        """
        category_groups = {}

        for result in results:
            item_info = result.item_info

            # Resolve every managed category through the parser's breadcrumb
            # metadata.  Explicit category values are relative paths such as
            # ``sys/sysadm`` rather than translation keys, so translating the whole
            # string directly produces labels like "Sys/Sysadm".
            category_key = str(item_info.get("category", "") or "").strip().strip("/")
            # A merged entry keeps the application's own category even when its
            # selected/default source is Nix. Only uncategorized Nix packages
            # (the standalone Nix Packages fallback) stay in the source group.
            nix_category = (
                category_key
                if item_info.get("appstream_source") == "nix"
                and category_key
                and category_key != "nix"
                else ""
            )
            if force_native_group or item_info.get("native_package_only"):
                category_name = self.translations.get(
                    "native_category", "Native Packages"
                )
                category_path = "native://catalog"
            elif item_info.get("appstream_source") == "homebrew":
                category_name = "Homebrew"
                category_path = "homebrew://catalog"
            elif item_info.get("appstream_source") == "nix" and (
                force_nix_group or not nix_category
            ):
                category_name = self.translations.get("nix_category", "Nix Packages")
                category_path = "nix://catalog"
            elif item_info.get("is_aur_entry"):
                category_name = self.translations.get("aur_category", "AUR")
                category_path = "aur://catalog"
            elif category_key:
                category_path = os.path.abspath(os.path.join(parser.SCRIPTS_DIR, category_key))
                # Normal category navigation uses the directory leaf as the
                # translation key (see parser.get_categories() /
                # get_subcategories_for_category()).  Do the same here rather than
                # get_breadcrumb_path(), whose category-info fallback can replace a
                # translated leaf with the raw directory name.
                leaf = category_key.rsplit("/", 1)[-1]
                category_name = self.translations.get(
                    leaf,
                    leaf.replace("_", " ").title(),
                )
            else:
                # Traditional scripts do not carry category metadata. Resolve their
                # containing directory through the same parser path so both sources
                # use identical category naming rules.
                path = str(item_info.get("path", "") or "")
                if path and "/" in path:
                    category_path = os.path.abspath(path.rsplit("/", 1)[0])
                    try:
                        relative_category = os.path.relpath(category_path, parser.SCRIPTS_DIR)
                    except ValueError:
                        relative_category = "."

                    if relative_category not in ("", ".") and not relative_category.startswith(".."):
                        leaf = relative_category.replace(os.sep, "/").rsplit("/", 1)[-1]
                        category_name = self.translations.get(
                            leaf,
                            leaf.replace("_", " ").title(),
                        )
                    else:
                        category_name = self.translations.get(
                            "uncategorized",
                            "Uncategorized",
                        )
                        category_path = "uncategorized"
                else:
                    category_name = self.translations.get(
                        "uncategorized",
                        "Uncategorized",
                    )
                    category_path = "uncategorized"

            # The same logical category can be reached through different internal
            # paths (for example a curated entry and a filesystem script). Group by
            # the resolved UI name so search never renders duplicate category headers.
            group_key = category_name.strip().casefold()

            if group_key not in category_groups:
                category_groups[group_key] = {
                    "category_name": category_name,
                    "category_path": category_path,
                    "best_match_score": 0,
                    "scripts": [],
                    "is_aur_group": category_path == "aur://catalog",
                    "is_homebrew_group": category_path == "homebrew://catalog",
                    "is_native_group": category_path == "native://catalog",
                    "is_nix_group": category_path == "nix://catalog",
                    "show_header": (
                        category_name
                        != self.translations.get(
                            "uncategorized",
                            "Uncategorized",
                        )
                    ),
                }

            if result.match_score > category_groups[group_key]["best_match_score"]:
                category_groups[group_key]["best_match_score"] = result.match_score

            category_groups[group_key]["scripts"].append(result)

        for group in category_groups.values():
            group['scripts'].sort()
            group['scripts'] = group['scripts'][:max_results_per_category]

        grouped_list = list(category_groups.values())
        grouped_list.sort(
            key=lambda g: (
                4 if g.get("is_native_group") else 3 if g.get("is_nix_group") else 2 if g.get("is_aur_group") else 1 if g.get("is_homebrew_group") else 0,
                -g["best_match_score"],
            )
        )

        return grouped_list

    def _search_linuxtoys_entries(self, results):
        """Return LinuxToys-curated entries and developer-selected popular apps."""
        if not self.script_cache.is_populated:
            return

        for script_info in self.script_cache.get_all_scripts():
            if (
                popularity.is_linuxtoys_curated(script_info)
                or popularity.is_known_popular(script_info)
            ):
                results.append(SearchResult(script_info, "script", 100))

    def _search_cached_scripts(
        self,
        query,
        results,
        max_per_category=DEFAULT_MAX_RESULTS_PER_CATEGORY,
        other_sources=False,
    ):
        """Search cached scripts through the prebuilt Rust index."""
        if not self.script_cache.is_populated:
            return  # Cache not ready

        self._ensure_rust_search_index()
        translated_new = self.translations.get("new_spec_key", "new").casefold()
        translated_official = self.translations.get(
            "official_spec_key", "official"
        ).casefold()
        word_pattern = re.compile(r"\b" + re.escape(query) + r"\b")

        for index, base_score in _catalog_rs.search_index(
            self._rust_search_index,
            query,
            translated_new,
            translated_official,
        ):
            script_info = self._rust_search_items[index]
            if self._is_other_package_source(script_info) != bool(other_sources):
                continue
            score = base_score

            # Preserve Python re's Unicode word-boundary semantics exactly while
            # keeping the full-catalog scan and substring scoring in Rust.
            name = str(script_info.get("name", "") or "").casefold()
            developer = str(script_info.get("developer", "") or "").casefold()
            description = str(script_info.get("description", "") or "").casefold()
            if word_pattern.search(name):
                score += 20
            elif word_pattern.search(developer):
                score += 15
            elif word_pattern.search(description):
                score += 10

            results.append(SearchResult(script_info, "script", score))

        # AppStream stays in its Rust-owned catalog and only matching dictionaries
        # cross PyO3. With no active filters, Rust ranks each category bucket and
        # decodes only the rows the result groups can keep, applying the same
        # word-boundary bonus in place. Filtered queries keep the complete scan so
        # filtering after ranking can never drop a valid lower-ranked match.
        source_filter = (
            {"included_sources": tuple(OTHER_PACKAGE_SOURCES)}
            if other_sources
            else {"excluded_sources": tuple(OTHER_PACKAGE_SOURCES)}
        )
        for script_info, base_score in parser.search_appstream_entries(
            query,
            self.translations,
            translated_new,
            translated_official,
            max_per_category=max_per_category,
            **source_filter,
        ):
            score = base_score
            if not max_per_category:
                name = str(script_info.get("name", "") or "").casefold()
                developer = str(script_info.get("developer", "") or "").casefold()
                description = str(script_info.get("description", "") or "").casefold()
                if word_pattern.search(name):
                    score += 20
                elif word_pattern.search(developer):
                    score += 15
                elif word_pattern.search(description):
                    score += 10
            results.append(SearchResult(script_info, "script", score))

        # AUR is strictly opt-in and belongs to Other Packages: it only
        # participates in the fallback pass when standard sources had no match.
        if other_sources:
            for script_info, base_score in parser.search_aur_entries(query):
                results.append(
                    SearchResult(script_info, "script", int(base_score))
                )
            for script_info, base_score in native_catalog.search_entries(query):
                results.append(
                    SearchResult(script_info, "script", int(base_score))
                )

    def _search_cached_scripts_fuzzy(self, query, results, other_sources=False):
        """Typo-tolerant fallback across scripts, AppStream and AUR.

        Only called when the direct pass produced no results, so weak matches
        never displace exact or partial ones.
        """
        if not self.script_cache.is_populated:
            return
        prepared = fuzzy_search.FuzzyQuery(query)
        if not prepared.eligible:
            return

        self._ensure_rust_search_index()
        translated_new = self.translations.get("new_spec_key", "new").casefold()
        translated_official = self.translations.get(
            "official_spec_key", "official"
        ).casefold()

        for index, base_score in _catalog_rs.search_index_fuzzy(
            self._rust_search_index,
            query,
            translated_new,
            translated_official,
        ):
            script_info = self._rust_search_items[index]
            if self._is_other_package_source(script_info) != bool(other_sources):
                continue
            results.append(SearchResult(script_info, "script", int(base_score)))

        source_filter = (
            {"included_sources": tuple(OTHER_PACKAGE_SOURCES)}
            if other_sources
            else {"excluded_sources": tuple(OTHER_PACKAGE_SOURCES)}
        )
        for script_info, base_score in parser.search_appstream_entries(
            query,
            self.translations,
            translated_new,
            translated_official,
            fuzzy=True,
            **source_filter,
        ):
            results.append(SearchResult(script_info, "script", int(base_score)))

        if other_sources:
            for script_info, base_score in parser.search_aur_entries(
                query, fuzzy=True
            ):
                results.append(
                    SearchResult(script_info, "script", int(base_score))
                )
            for script_info, base_score in native_catalog.search_entries(
                query, fuzzy=True
            ):
                results.append(
                    SearchResult(script_info, "script", int(base_score))
                )

    @staticmethod
    def _searchable_package_names(item_info):
        """Return package/application IDs that should participate in search."""
        names = []
        seen = set()

        def add(value):
            if isinstance(value, str):
                value = value.strip().lower()
                if value and value not in seen:
                    seen.add(value)
                    names.append(value)
            elif isinstance(value, (list, tuple, set)):
                for item in value:
                    add(item)
            elif isinstance(value, dict):
                for item in value.values():
                    add(item)

        # The selected AppStream source.
        add(item_info.get("package-name"))

        # Source selection can preserve a discarded native/Flathub alternative.
        # Search both so e.g. native "0ad" still finds "0 A.D." even when the
        # displayed/default entry is the Flathub application ID, and vice versa.
        for option in item_info.get("source_options") or ():
            if isinstance(option, dict):
                add(option.get("package-name"))

        return names


def create_search_engine(translations=None, script_cache=None):
    """
    Factory function to create a search engine instance.

    Args:
        translations: Dictionary of translations
        script_cache: Optional ScriptCache instance (creates one if not provided)

    Returns:
        SearchEngine instance configured with the cache
    """
    if script_cache is None:
        script_cache = ScriptCache()
    return SearchEngine(translations, script_cache)
