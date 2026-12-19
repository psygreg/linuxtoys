import json
import os
import random
import threading

from .gtk_common import Gdk, GLib, Gtk
from . import parser, popularity, category_affinity, installed_packages, _catalog_rs
from .featured_big_card import is_big_card_eligible
from .debug_bridge import (
    featured_debug_enabled,
    featured_debug_snapshot,
    log_featured_debug,
)
from .revert_helper import _get_executed_script_names

class FeaturedCtl:
    FEATURED_REFRESH_MIN_SECONDS = 8
    FEATURED_REFRESH_MAX_SECONDS = 15
    FEATURED_REFRESH_MIN_ITEMS = 10
    FEATURED_REFRESH_MAX_ITEMS = 25
    FEATURED_MAX_ROWS = 10
    FEATURED_RESIZE_DEBOUNCE_MS = 300
    FEATURED_SWAP_ANIMATION_MS = 180

    SENSE_HISTORY_LIMIT = 2
    SENSE_PERSONALIZED_PERCENT = 80

    def _invalidate_featured_eligibility_cache(self):
        """Discard Featured eligibility after installed/registry state changes."""
        self._featured_eligibility_cache = None
        self._featured_personalization_generation = getattr(self, "_featured_personalization_generation", 0) + 1
        self._schedule_featured_personalization()

    @staticmethod
    def _sense_file_path():
        return os.path.expanduser("~/.cache/linuxtoys/sense")

    def _load_featured_sense(self):
        """Load the previous session's most recently entered categories."""
        self._featured_sensed_categories = []
        try:
            with open(self._sense_file_path(), "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, TypeError):
            return

        if not isinstance(data, list):
            return

        seen = set()
        for value in data:
            value = str(value or "").strip()
            if not value or value in seen:
                continue
            seen.add(value)
            self._featured_sensed_categories.append(value)
            if len(self._featured_sensed_categories) >= self.SENSE_HISTORY_LIMIT:
                break

    def _record_featured_category(self, category_info):
        """Remember a category in RAM; persistence happens only during shutdown."""
        if not category_info or category_info.get("is_script"):
            return
        category_path = str(category_info.get("path", "") or "").strip()
        if not category_path:
            return
        category_path = os.path.abspath(category_path)

        history = list(getattr(self, "_featured_sensed_categories", ()))
        history = [path for path in history if path != category_path]
        history.insert(0, category_path)
        self._featured_sensed_categories = history[: self.SENSE_HISTORY_LIMIT]

    def _save_featured_sense(self):
        """Persist category sense once, when LinuxToys is closing."""
        history = list(getattr(self, "_featured_sensed_categories", ()))[: self.SENSE_HISTORY_LIMIT]
        path = self._sense_file_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(history, handle, ensure_ascii=False)
                handle.write("\n")
        except OSError as error:
            print(f"Warning: Could not save Featured sense data: {error}")

    def _personalized_featured_category_paths(self):
        """Return recent + strongest installed categories, without materializing them."""
        category_cache = getattr(self, "category_cache", None)
        if category_cache is None:
            return []

        paths = []
        seen = set()

        # Recency contributes at most the last two categories entered.
        for category_path in getattr(self, "_featured_sensed_categories", ()):
            category_path = os.path.abspath(str(category_path or "").strip())
            if not category_path or category_path in seen:
                continue
            seen.add(category_path)
            paths.append(category_path)
            if len(paths) >= self.SENSE_HISTORY_LIMIT:
                break

        if not hasattr(self, "_featured_installed_category_paths"):
            self._schedule_featured_personalization()
        for category_path in getattr(self, "_featured_installed_category_paths", ()):
            if category_path not in seen:
                seen.add(category_path)
                paths.append(category_path)
        return paths

    def _schedule_featured_personalization(self):
        category_cache = getattr(self, "category_cache", None)
        if category_cache is None or getattr(self, "_featured_personalization_running", False):
            return
        self._featured_personalization_running = True
        generation = getattr(self, "_featured_personalization_generation", 0)

        def worker():
            try:
                paths = self._compute_installed_featured_categories(category_cache)
            except Exception as error:
                print(f"Error preparing Featured personalization: {error}")
                paths = ()
            GLib.idle_add(finish, paths)

        def finish(paths):
            self._featured_personalization_running = False
            if (generation != getattr(self, "_featured_personalization_generation", 0)
                    or category_cache is not self.category_cache):
                self._schedule_featured_personalization()
                return False
            self._featured_installed_category_paths = tuple(paths)
            # The next normal selection uses the new weights; no startup reroll.
            return False

        threading.Thread(target=worker, daemon=True,
                         name="linuxtoys-featured-personalization").start()

    def _compute_installed_featured_categories(self, category_cache):
        # Count installed LinuxToys entries directly from the structural cache.
        # Crucially, do not call get_scripts_for_category(): that would lazily
        # materialize every AppStream entry in every category just to count the
        # handful that are installed.
        installed_by_category = {}
        try:
            categories = category_cache.get_categories()
        except Exception:
            categories = ()

        category_paths = []
        for category in categories or ():
            if category.get("is_script"):
                continue
            category_path = str(category.get("path", "") or "").strip()
            if not category_path:
                continue
            category_path = os.path.abspath(category_path)
            category_paths.append(category_path)

            structural = category_cache.scripts_by_category.get(category_path, ())
            count = sum(
                1
                for script in structural
                if script.get("is_script", False)
                and not script.get("is_create_script", False)
                and self._is_script_removable(script)
            )
            if count:
                installed_by_category[category_path] = count

        # AppStream already has package/name indexes in Rust. Ask it only for the
        # entries matching the installed snapshot, then count those few entries by
        # category in Python. This preserves Registry-managed AppStream installs too.
        try:
            snapshot = installed_packages.snapshot()
            if snapshot.get("loaded"):
                appstream_installed = parser.get_installed_appstream_entries(
                    snapshot.get("native", ()),
                    snapshot.get("flatpak", {}).keys(),
                    executed_names=_get_executed_script_names(),
                    translations=self.translations,
                )
            else:
                appstream_installed = ()
        except Exception:
            appstream_installed = ()

        scripts_root = os.path.abspath(parser.SCRIPTS_DIR)
        valid_paths = set(category_paths)
        for script in appstream_installed or ():
            category = str(script.get("category", "") or "").strip().strip("/")
            if not category:
                continue
            category_path = os.path.abspath(os.path.join(scripts_root, *category.split("/")))
            if category_path not in valid_paths:
                continue
            installed_by_category[category_path] = installed_by_category.get(category_path, 0) + 1

        installed_counts = [
            (count, category_path)
            for category_path, count in installed_by_category.items()
            if count > 0
        ]

        # Stable path tie-break makes equal-count ordering deterministic. Categories
        # already supplied by recency simply consume one of the possible categories;
        # do not backfill with a third/fourth installed category when they coincide.
        installed_counts.sort(key=lambda item: (-item[0], item[1]))
        return [path for _count, path in installed_counts[:2]]

    def _sensed_featured_keys(self):
        """Return eligible identities from the main menu's personalized categories."""
        category_cache = getattr(self, "category_cache", None)
        if category_cache is None:
            return set()

        keys = set()
        for category_path in self._personalized_featured_category_paths():
            try:
                scripts = category_cache.get_scripts_for_category(category_path)
            except Exception:
                continue
            for script in scripts or ():
                if script.get("is_script", False) and not script.get("is_create_script", False):
                    keys.add(self._featured_script_key(script))
        return keys

    def _collect_all_scripts(self):
        """Collect direct top-level scripts, preferring already parsed cache data."""
        all_scripts = []
        seen = set()

        def add_scripts(scripts):
            for script in scripts:
                if (
                    not script.get("is_script", False)
                    or script.get("is_create_script", False)
                ):
                    continue
                key = script.get("path") or (
                    script.get("name", ""),
                    script.get("repo", ""),
                )
                if key in seen:
                    continue
                seen.add(key)
                all_scripts.append(script)

        try:
            category_cache = getattr(self, "category_cache", None)
            if category_cache is not None and category_cache.scripts_by_category:
                categories = category_cache.get_categories()
                for category in categories:
                    if category.get("is_script"):
                        continue
                    category_path = category.get("path", "")
                    if category_path:
                        # Featured startup already owns the structural category
                        # snapshot. Do not trigger lazy AppStream materialization merely
                        # to discard those entries again below.
                        add_scripts(
                            category_cache.scripts_by_category.get(
                                os.path.abspath(category_path), ()
                            )
                        )
                add_scripts(parser.get_appstream_featured_descriptors(self.translations))
                return all_scripts

            # Compatibility fallback for callers that do not own a CategoryCache.
            categories = parser.get_categories(self.translations)
            for category in categories:
                if category.get("is_script"):
                    continue
                category_path = category.get("path", "")
                if not category_path:
                    continue
                try:
                    add_scripts(
                        script for script in parser.get_scripts_for_category(
                            category_path,
                            self.translations,
                        )
                        if not script.get("is_appstream_entry", False)
                    )
                except Exception:
                    continue
            add_scripts(parser.get_appstream_featured_descriptors(self.translations))

        except Exception as error:
            print(f"Error collecting all scripts: {error}")

        return all_scripts

    @staticmethod
    def _preferred_height(widget):
        """Return a widget's natural preferred height."""
        if widget is None:
            return 0

        try:
            _minimum, natural = widget.get_preferred_height()
            return natural
        except (AttributeError, TypeError):
            return widget.get_allocated_height()

    @staticmethod
    def _preferred_width(widget):
        """Return a widget's natural preferred width."""
        if widget is None:
            return 0

        try:
            _minimum, natural = widget.get_preferred_width()
            return natural
        except (AttributeError, TypeError):
            return widget.get_allocated_width()

    def _get_featured_card_size(self):
        """Return the stable representative Featured card measurement."""
        cached = getattr(self, "_featured_card_size_cache", None)
        if cached is not None:
            return cached

        sample = None
        temporary_sample = False

        category_children = self.categories_flowbox.get_children()
        if category_children:
            sample = category_children[0].get_child()

        if sample is None and self.all_scripts:
            sample = self.create_item_widget(self.all_scripts[0])
            temporary_sample = True

        card_width = self._preferred_width(sample)
        card_height = self._preferred_height(sample)

        if temporary_sample:
            sample.destroy()

        # Safe fallbacks for the first allocation cycle. Cache only a real
        # measurement; fallback geometry is intentionally retried later.
        result = (max(1, card_width or 120), max(1, card_height or 64))
        if card_width > 0 and card_height > 0:
            self._featured_card_size_cache = result
        return result

    def _invalidate_featured_measurements(self):
        """Invalidate stable measurements after content/theme/language rebuilds."""
        self._featured_card_size_cache = None

    def _calculate_featured_columns(self):
        """Mirror the main menu's *actual* currently allocated column count."""
        category_children = self.categories_flowbox.get_children()
        columns = 0

        # FlowBox does not expose its current effective column count directly.
        # Once allocated, however, every child in the same row has the same Y
        # coordinate. Count the fullest allocated row so this follows GTK's real
        # layout decision instead of trying to reproduce it from preferred widths.
        row_counts = {}
        for child in category_children:
            allocation = child.get_allocation()
            if allocation.width <= 1 or allocation.height <= 1:
                continue
            row_counts[allocation.y] = row_counts.get(allocation.y, 0) + 1

        if row_counts:
            columns = max(row_counts.values())

        # During the first allocation cycle there may not be usable child geometry
        # yet. Be conservative; the size-allocate callback will recalculate this as
        # soon as GTK has laid out the main menu. This avoids ever over-populating
        # the featured section during startup.
        if columns <= 0:
            columns = 1

        main_max_columns = self.categories_flowbox.get_max_children_per_line()
        if main_max_columns > 0:
            columns = min(columns, main_max_columns)

        columns = max(1, int(columns))

        return columns

    def calculate_featured_capacity(
        self,
        viewport_height,
        used_height,
        *,
        fixed_height=0,
        row_spacing=None,
        bottom_padding=0,
        max_rows=None,
    ):
        """
        Calculate Featured rows/columns from the same geometry used by the main menu.

        ``used_height`` is the bottom edge already occupied by normal content in
        the viewport. Callers supply only their context-specific fixed section
        overhead; card size and effective columns remain shared with the main menu.
        """
        viewport_height = int(viewport_height or 0)
        used_height = int(used_height or 0)
        fixed_height = max(0, int(fixed_height or 0))
        bottom_padding = max(0, int(bottom_padding or 0))

        if viewport_height <= 1 or used_height < 0:
            return None

        _card_width, card_height = self._get_featured_card_size()
        if row_spacing is None:
            row_spacing = self.random_scripts_flowbox.get_row_spacing()
        row_spacing = max(0, int(row_spacing or 0))

        available_rows_height = (
            viewport_height - used_height - fixed_height - bottom_padding
        )
        if available_rows_height < card_height:
            return None

        rows = 1 + (
            available_rows_height - card_height
        ) // (card_height + row_spacing)

        if max_rows is not None:
            rows = min(int(max_rows), int(rows))
        rows = max(0, int(rows))
        if rows <= 0:
            return None

        columns = self._calculate_featured_columns()
        if columns <= 0:
            return None

        return {
            "rows": rows,
            "columns": columns,
            "card_height": card_height,
            "row_spacing": row_spacing,
            "available_rows_height": available_rows_height,
        }

    @staticmethod
    def _calculate_featured_large_count(rows, columns, eligible_count):
        """Return the large-card allowance shared by main-menu and app-page Featured."""
        return int(_catalog_rs.featured_large_count(
            int(rows or 0),
            int(columns or 0),
            max(0, int(eligible_count or 0)),
        ))

    def _calculate_featured_big_count(self, rows, columns):
        """Return the big-card count for the given grid geometry."""
        if not getattr(self, "big_cards_enabled", True):
            return 0
        return int(_catalog_rs.featured_big_count(int(rows or 0), int(columns or 0)))

    @staticmethod
    def _featured_big_reserved_cells(columns, big_count):
        """Return the set of (column,row) cells occupied by big cards (5x2).

        Big cards are 5 rows by 2 columns placed side by side at the top:
        first at cols 0-1 rows 0-4, second at cols 2-3 when columns >= 4,
        third at cols 4-5 when big_count >= 3 and columns >= 6.
        """
        cells = set()
        if big_count >= 1:
            for c in range(2):
                for r in range(5):
                    cells.add((c, r))
        if big_count >= 2 and columns >= 4:
            for c in range(2, 4):
                for r in range(5):
                    cells.add((c, r))
        if big_count >= 3 and columns >= 6:
            for c in range(4, 6):
                for r in range(5):
                    cells.add((c, r))
        return cells

    @staticmethod
    def _max_featured_large_slots(rows, columns, blocked_cells):
        """Maximum number of non-overlapping vertical 1x2 large spans that fit in rows x columns
        while avoiding blocked_cells. Each large span lives in one column; we count contiguous
        free-row runs per column and add run_len // 2."""
        if rows < 2 or columns <= 0:
            return 0
        total = 0
        for col in range(columns):
            run_len = 0
            for row in range(rows):
                if (col, row) not in blocked_cells:
                    run_len += 1
                else:
                    if run_len >= 2:
                        total += run_len // 2
                    run_len = 0
            if run_len >= 2:
                total += run_len // 2
        return total

    def _calculate_random_scripts_count(self):
        """Calculate Featured geometry and the number of actual app cards shown."""
        debug = featured_debug_enabled()
        if (
            not self.all_scripts
            or self.current_category_info is not None
            or self.main_stack.get_visible_child_name() != "categories"
        ):
            self._featured_layout_metrics = None
            if debug:
                log_featured_debug(
                    "COUNT_SKIP",
                    reason="not-main-menu-or-empty-pool",
                    snapshot=featured_debug_snapshot(self),
                )
            return 0

        viewport_height = self.categories_view.get_allocated_height()
        categories_height_raw = self.categories_flowbox.get_allocated_height()
        category_margins = (
            self.categories_flowbox.get_margin_top()
            + self.categories_flowbox.get_margin_bottom()
        )
        # Allocations exclude widget margins, but the menu's margins occupy real
        # viewport height above Featured. Include them in the used bottom edge.
        categories_height = categories_height_raw + category_margins

        if viewport_height <= 1 or categories_height <= 1:
            self._featured_layout_metrics = None
            if debug:
                log_featured_debug(
                    "COUNT_SKIP",
                    reason="unallocated-view-or-menu",
                    viewport_height=viewport_height,
                    menu_height_raw=categories_height_raw,
                    menu_margins=category_margins,
                    snapshot=featured_debug_snapshot(self),
                )
            return 0

        container = self.featured_scripts_container
        vertical_margins = (
            container.get_margin_top() + container.get_margin_bottom()
        )

        separator = None
        children = container.get_children()
        if children:
            separator = children[0]

        separator_height = self._preferred_height(separator)
        label_height = self._preferred_height(self.random_scripts_label)
        section_spacing = container.get_spacing() * 2
        fixed_featured_height = (
            vertical_margins
            + separator_height
            + label_height
            + section_spacing
        )
        capacity = self.calculate_featured_capacity(
            viewport_height,
            categories_height,
            fixed_height=fixed_featured_height,
            row_spacing=self.random_scripts_flowbox.get_row_spacing(),
            max_rows=self.FEATURED_MAX_ROWS,
        )
        if capacity is None:
            self._featured_layout_metrics = None
            if debug:
                log_featured_debug(
                    "COUNT_SKIP",
                    reason="capacity-none",
                    viewport_height=viewport_height,
                    menu_height_raw=categories_height_raw,
                    menu_margins=category_margins,
                    menu_height_used=categories_height,
                    vertical_margins=vertical_margins,
                    separator_height=separator_height,
                    label_height=label_height,
                    section_spacing=section_spacing,
                    fixed_featured_height=fixed_featured_height,
                    snapshot=featured_debug_snapshot(self),
                )
            return 0

        max_rows = capacity["rows"]
        columns = capacity["columns"]
        card_height = capacity["card_height"]
        row_spacing = capacity["row_spacing"]

        eligible_count = len(self._eligible_featured_scripts())
        if eligible_count <= 0:
            self._featured_layout_metrics = None
            if debug:
                log_featured_debug(
                    "COUNT_SKIP",
                    reason="no-eligible-scripts",
                    viewport_height=viewport_height,
                    menu_height_raw=categories_height_raw,
                    menu_margins=category_margins,
                    menu_height_used=categories_height,
                    fixed_featured_height=fixed_featured_height,
                    max_rows=max_rows,
                    columns=columns,
                    eligible_count=eligible_count,
                    snapshot=featured_debug_snapshot(self),
                )
            return 0

        # ``calculate_featured_capacity`` returns how many rows *could* fit in the
        # viewport. That is an upper bound, not the logical height of the grid.
        # Passing all of those rows to the layout planner when the eligible pool is
        # smaller than rows*columns gives it a large sparse canvas and allows cards
        # to be scattered across otherwise empty rows (most visible when maximized).
        #
        # Compact the logical grid to the fewest rows needed by the available apps.
        # Large cards consume one extra cell each because they span two rows, so the
        # calculation is iterated until the row count and large-card allowance agree.
        rows = min(
            max_rows,
            max(1, (eligible_count + columns - 1) // columns),
        )
        # A geometry reconcile that measured the settled section taller than
        # its viewport budget clamps the plan here so rotations keep the
        # fitted row count instead of re-inflating it every rotation.
        row_budget_override = getattr(self, "_featured_row_budget_override", None)
        window_rows = max_rows
        if row_budget_override is not None:
            window_rows = min(window_rows, max(1, int(row_budget_override)))
        rows = min(rows, window_rows)

        # The big-card allowance depends on whether the current window has at
        # least a 5x4 grid for one card, 7x5 for two, or 9x7 for three, not on
        # how many candidates happen to be eligible.
        target_big = self._calculate_featured_big_count(window_rows, columns)
        target_big = min(target_big, max(0, (eligible_count - 1) // 2))
        min_rows_for_big = (
            9 if target_big >= 3 else 7 if target_big >= 2 else 5 if target_big > 0 else 1
        )
        initial_rows = rows
        compact_trace = []

        for _ in range(8):
            slot_count = rows * columns
            blocked = self._featured_big_reserved_cells(columns, target_big)
            large_count = min(
                self._calculate_featured_large_count(
                    rows, columns, eligible_count
                ),
                self._max_featured_large_slots(rows, columns, blocked),
                max(0, eligible_count - target_big),
            )
            item_capacity = max(0, slot_count - large_count - 9 * target_big)
            item_count = min(eligible_count, item_capacity)
            step = {
                "rows": rows,
                "slots": slot_count,
                "target_big": target_big,
                "large_count": large_count,
                "item_capacity": item_capacity,
                "item_count": item_count,
            }
            if item_count < target_big:
                target_big = item_count
                min_rows_for_big = 1
                step["compact_rows"] = "retry-target-big"
                compact_trace.append(step)
                continue
            large_count = min(large_count, max(0, item_count - target_big))

            required_slots = item_count + large_count + 9 * target_big
            compact_rows = min(
                window_rows,
                max(1, (required_slots + columns - 1) // columns),
            )
            if min_rows_for_big > 1:
                compact_rows = min(
                    window_rows,
                    max(compact_rows, min_rows_for_big),
                )
            step["required_slots"] = required_slots
            step["compact_rows"] = compact_rows
            compact_trace.append(step)
            if compact_rows == rows:
                break
            rows = compact_rows

        big_count = target_big
        blocked = self._featured_big_reserved_cells(columns, big_count)
        large_count = min(
            self._calculate_featured_large_count(rows, columns, eligible_count),
            self._max_featured_large_slots(rows, columns, blocked),
            max(0, eligible_count - big_count),
        )
        slot_count = rows * columns
        item_capacity = max(0, slot_count - large_count - 9 * big_count)
        item_count = min(eligible_count, item_capacity)
        large_count = min(large_count, max(0, item_count - big_count))
        item_capacity = max(0, slot_count - large_count - 9 * big_count)
        item_count = min(eligible_count, item_capacity)
        large_count = min(large_count, max(0, item_count - big_count))

        self._featured_layout_metrics = {
            "rows": rows,
            "columns": columns,
            "card_height": card_height,
            "row_spacing": row_spacing,
            "large_count": large_count,
            "item_count": item_count,
            "big_count": big_count,
        }
        if debug:
            log_featured_debug(
                "COUNT_RESULT",
                snapshot=featured_debug_snapshot(self),
                viewport_height=viewport_height,
                menu_height_raw=categories_height_raw,
                menu_margins=category_margins,
                menu_height_used=categories_height,
                vertical_margins=vertical_margins,
                separator_height=separator_height,
                label_height=label_height,
                section_spacing=section_spacing,
                fixed_featured_height=fixed_featured_height,
                capacity=capacity,
                max_rows=max_rows,
                columns=columns,
                row_spacing=row_spacing,
                card_height=card_height,
                eligible_count=eligible_count,
                row_budget_override=row_budget_override,
                window_rows=window_rows,
                initial_rows=initial_rows,
                min_rows_for_big=min_rows_for_big,
                compact_trace=compact_trace,
                metrics=self._featured_layout_metrics,
                result_count=item_count,
            )
        return item_count

    @staticmethod
    def _featured_script_key(script):
        """Return a stable identity for Featured history/exclusion checks."""
        return script.get("path") or (
            script.get("name", ""),
            script.get("repo", ""),
        )

    @staticmethod
    def _featured_nix_category(script):
        """Return the normal LinuxToys category of a Nix Featured candidate.

        Nixpkgs has no review feed, so Nix packages qualify through the API
        category distribution instead. Only packages mapped onto a normal
        category participate; the fallback ``nix`` pseudo-category is ordered
        separately and never contributes Featured cards.
        """
        if str(script.get("appstream_source", "") or "") != "nix":
            return ""
        category = str(script.get("category", "") or "").strip().strip("/")
        return category if category and category != "nix" else ""

    @classmethod
    def _featured_rating_weight(cls, script):
        """Eligibility gate: AppStream entries must have at least 3.5 stars.

        The raw star average no longer affects Featured odds. Once eligible, the
        Bayesian ODRS score is the sole review-quality weight. Nix packages are
        eligible by category placement because nixpkgs has no review source.
        """
        if script.get("appstream_source") == "homebrew":
            return 0.0
        if str(script.get("appstream_source", "") or "") == "nix":
            return 1.0 if cls._featured_nix_category(script) else 0.0
        if not script.get("is_appstream_entry", False):
            return 1.0

        try:
            rating = float(script.get("review_rating"))
        except (TypeError, ValueError):
            return 0.0
        return 1.0 if rating >= 70.0 else 0.0

    @staticmethod
    def _featured_bayesian_weight(script):
        """Return a bounded 1..2 multiplier from the Bayesian ODRS score."""
        if str(script.get("appstream_source", "") or "") == "nix":
            # Nixpkgs has no ODRS population, so it must not inherit a review
            # multiplier from a merged AppStream source.
            return 1.0
        if not script.get("is_appstream_entry", False):
            return 1.0
        try:
            score = float(script.get("review_subscore"))
        except (TypeError, ValueError):
            return 1.0
        score = max(popularity.SCORE_MIN, min(popularity.SCORE_MAX, score))
        return 1.0 + (score / popularity.SCORE_MAX)

    @classmethod
    def _weighted_featured_sample(cls, candidates, count, extra_weight=None):
        """Sample without replacement with one weight pass and one Rust call."""
        pool = list(candidates)
        count = min(max(0, int(count or 0)), len(pool))
        if count <= 0:
            return []

        # These weights are invariant during this selection. Compute each exactly
        # once instead of recomputing the whole shrinking pool for every draw.
        weights = []
        for script in pool:
            weight = (
                cls._featured_rating_weight(script)
                * cls._featured_bayesian_weight(script)
            )
            if extra_weight is not None:
                try:
                    weight *= max(0.0, float(extra_weight(script)))
                except (TypeError, ValueError):
                    pass
            weights.append(weight)

        if not any(weight > 0.0 for weight in weights):
            return []

        # Keep Python's RNG as the entropy source; Rust only executes the weighted
        # sequential removals. This avoids adding an RNG dependency to the extension.
        draws = [random.random() for _ in range(count)]
        indices = _catalog_rs.featured_weighted_sample(weights, draws, count)
        return [pool[index] for index in indices]

    def _eligible_featured_scripts(self):
        """Return Featured eligibility from one installed/registry-state snapshot."""
        cached = getattr(self, "_featured_eligibility_cache", None)
        if cached is not None:
            cached_source, cached_items = cached
            if cached_source is self.all_scripts:
                return cached_items

        eligible = self._compute_eligible_featured_scripts(self.all_scripts)
        self._featured_eligibility_cache = (self.all_scripts, eligible)
        return eligible

    def _compute_eligible_featured_scripts(self, scripts_pool):
        """Eligibility scan for one candidate pool.

        Pure data work (registry names, installed-state lookups, rating
        weights) with no GTK access, so a parser worker can pre-warm the
        cache and the main thread never pays the full-pool scan.
        """
        # Registry and installed-package state are shared by the entire candidate
        # pool. Read each once instead of making every AppStream descriptor repeat
        # the same registry parse / installed-state lookup.
        try:
            executed_names = _get_executed_script_names()
        except Exception:
            executed_names = set()

        try:
            installed_snapshot = installed_packages.snapshot()
        except Exception:
            installed_snapshot = {
                "manager": None,
                "native": set(),
                "flatpak": {},
                "loaded": False,
            }

        nix_installed = installed_snapshot.get("nix", set())
        flatpak_installed = installed_snapshot.get("flatpak", {})
        native_installed = installed_snapshot.get("native", set())
        snap_installed = installed_snapshot.get("snap", set())
        homebrew_installed = installed_snapshot.get("homebrew", set())

        def package_values(value):
            values = value if isinstance(value, (list, tuple, set)) else (value,)
            for item in values:
                text = str(item or "").strip()
                if text:
                    yield text

        def source_candidates(entry):
            yield entry
            for option in entry.get("source_options") or ():
                if isinstance(option, dict):
                    yield option

        def appstream_is_removable(script):
            # Merged cards carry several sources: an executed identity wins for all.
            for candidate in source_candidates(script):
                for key in ("registry_name", "appstream_id", "id", "name"):
                    name = str(candidate.get(key) or "").strip()
                    if name and name in executed_names:
                        return True

            for candidate in source_candidates(script):
                source = str(candidate.get("appstream_source", "") or "").strip()
                packages = list(package_values(candidate.get("package-name")))

                if source == "nix":
                    attrs = list(packages)
                    attr = str(candidate.get("nix_name") or "").strip()
                    if attr:
                        attrs.append(attr)
                    appstream_id = str(candidate.get("appstream_id") or "").strip()
                    if appstream_id.casefold().startswith("nix:"):
                        attrs.append(appstream_id[4:])
                    if any(value.casefold() in nix_installed for value in attrs):
                        return True
                    # Hardware profiles resolve outside the flat attr snapshot.
                    if candidate.get("nix_hardware"):
                        try:
                            if installed_packages.match(candidate) is not None:
                                return True
                        except Exception:
                            pass

                elif source == "flatpak":
                    ids = packages
                    if not ids:
                        ids = list(package_values(candidate.get("appstream_id")))
                        ids += list(package_values(candidate.get("id")))
                    if any(app_id.casefold() in flatpak_installed for app_id in ids):
                        return True

                elif source in ("native", "aur"):
                    if any(package in native_installed for package in packages):
                        return True

                elif source == "snap":
                    snaps = list(packages)
                    snap_name = str(candidate.get("snap_name") or "").strip()
                    if snap_name:
                        snaps.append(snap_name)
                    if any(snap.casefold() in snap_installed for snap in snaps):
                        return True

                elif source == "homebrew":
                    brews = list(packages)
                    brew_name = str(candidate.get("homebrew_name") or "").strip()
                    if brew_name:
                        brews.append(brew_name)
                    for brew in brews:
                        folded = brew.casefold()
                        matched = folded in homebrew_installed
                        if not matched and "/" in folded:
                            matched = folded.rsplit("/", 1)[-1] in homebrew_installed
                        if matched:
                            return True

            return False

        eligible = []
        for script in scripts_pool:
            if script.get("appstream_source") == "homebrew":
                continue
            if script.get("is_appstream_entry"):
                removable = appstream_is_removable(script)
            else:
                # Structural/repository entries are already represented in
                # ScriptCache's removable cache, so this is normally a dict lookup.
                removable = self._is_script_removable(script)

            if not removable and self._featured_rating_weight(script) > 0:
                eligible.append(script)

        return eligible

    @staticmethod
    def _featured_history_limit(count):
        """How many previous Featured sets must remain excluded."""
        if count < 10:
            return 3
        if count < 20:
            return 2
        return 1

    @staticmethod
    def _is_linuxtoys_curated_featured(script):
        """Return whether a Featured candidate comes from LinuxToys itself."""
        return not script.get("is_appstream_entry", False)

    def _materialize_featured_selection(self, selected):
        """Replace AppStream descriptors with full payloads from the current catalog.

        Numeric Featured indices are deliberately not used here: they identify a
        position only inside the Rust catalog generation that produced the
        descriptor. Language changes can rebuild/swap that catalog while
        ``self.all_scripts`` still contains descriptors from the previous generation.
        AppStream component IDs remain stable across that boundary.
        """
        selected = list(selected or ())
        appstream_ids = [
            str(script.get("appstream_id") or "").strip()
            for script in selected
            if script.get("is_appstream_entry", False)
        ]
        appstream_ids = [value for value in appstream_ids if value]
        if not appstream_ids:
            return selected

        try:
            full_entries = parser.materialize_appstream_featured_entries_by_ids(
                appstream_ids, self.translations
            )
        except Exception as error:
            print(f"Error materializing selected AppStream Featured entries: {error}")
            full_entries = ()

        full_by_id = {
            str(script.get("appstream_id") or "").strip().casefold(): script
            for script in full_entries or ()
            if str(script.get("appstream_id") or "").strip()
        }
        result = []
        for script in selected:
            if not script.get("is_appstream_entry", False):
                result.append(script)
                continue
            appstream_id = str(script.get("appstream_id") or "").strip().casefold()
            full = full_by_id.get(appstream_id)
            if full is not None:
                result.append(full)
        return result

    def _select_random_scripts(self, count):
        """Select Featured cards, biasing 80% toward personalized categories."""
        if not self.all_scripts or count <= 0:
            return []

        eligible = self._eligible_featured_scripts()
        if not eligible:
            return []

        count = min(count, len(eligible))
        history = list(getattr(self, "_featured_history", ()))
        history_limit = self._featured_history_limit(count)
        history = history[-history_limit:]

        # Preserve the existing no-repeat window, relaxing only as much as needed
        # to keep the current Featured layout full.
        while True:
            excluded = set().union(*history) if history else set()
            candidates = [
                script for script in eligible
                if self._featured_script_key(script) not in excluded
            ]
            if len(candidates) >= count or not history:
                break
            history.pop(0)

        self._featured_history = history

        sensed_categories = self._personalized_featured_category_paths()

        def sensed_affinity(script):
            return category_affinity.affinity_from_sources(
                sensed_categories, script.get("category")
            )

        # The personalized share is no longer a binary exact-category pool. Myket's
        # offline co-installation prior expands it to statistically related areas.
        # Its multiplier tops out at 1.5x, deliberately below both the 2x review
        # and 2x popularity multipliers used by the base Featured sampler.
        sensed_candidates = [script for script in candidates if sensed_affinity(script) > 0.0]
        sensed_target = (count * self.SENSE_PERSONALIZED_PERCENT) // 100
        sensed_count = min(sensed_target, len(sensed_candidates), count)
        selected = self._weighted_featured_sample(
            sensed_candidates, sensed_count,
            extra_weight=lambda script: 1.0 + (0.50 * sensed_affinity(script)),
        )
        sensed_keys = {self._featured_script_key(script) for script in sensed_candidates}
        selected_keys = {self._featured_script_key(script) for script in selected}

        # The remaining share keeps the previous global random discovery behavior.
        remaining_candidates = [
            script for script in candidates
            if self._featured_script_key(script) not in selected_keys
        ]
        remaining_count = count - len(selected)
        if remaining_count > 0:
            selected.extend(
                self._weighted_featured_sample(
                    remaining_candidates,
                    min(remaining_count, len(remaining_candidates)),
                )
            )

        # Preserve the existing LinuxToys-curated minimum. Prefer satisfying it by
        # replacing globally-random cards so the personalized 80% remains intact
        # whenever the candidate pool allows it.
        curated_required = min(
            max(1, count // 5),
            sum(self._is_linuxtoys_curated_featured(script) for script in candidates),
            count,
        )
        curated_have = sum(self._is_linuxtoys_curated_featured(script) for script in selected)
        if curated_have < curated_required:
            selected_keys = {self._featured_script_key(script) for script in selected}
            curated_pool = [
                script for script in candidates
                if self._is_linuxtoys_curated_featured(script)
                and self._featured_script_key(script) not in selected_keys
            ]
            random.shuffle(curated_pool)
            replacements_needed = min(curated_required - curated_have, len(curated_pool))

            replaceable = [
                index for index, script in enumerate(selected)
                if not self._is_linuxtoys_curated_featured(script)
                and self._featured_script_key(script) not in sensed_keys
            ]
            replaceable += [
                index for index, script in enumerate(selected)
                if not self._is_linuxtoys_curated_featured(script)
                and self._featured_script_key(script) in sensed_keys
                and index not in replaceable
            ]
            for index, replacement in zip(replaceable, curated_pool[:replacements_needed]):
                selected[index] = replacement

        random.shuffle(selected)
        return self._materialize_featured_selection(selected)

    def select_featured_scripts_for_app_page(
        self, count, exclude_keys=(), category=None
    ):
        """Select app-page Featured with Myket affinity as the master criterion.

        The ordinary Featured eligibility gate still applies (including the 3.5-star
        ODRS minimum for AppStream entries). Among eligible candidates, category
        affinity to the current app is authoritative; reviews and popularity break
        ties/near-equivalent relationships, followed by stable session randomness.
        """
        if count <= 0:
            return []

        excluded = set(exclude_keys or ())
        category = str(category or "").strip().replace("\\", "/").strip("/")
        eligible = [
            script
            for script in self._eligible_featured_scripts()
            if self._featured_script_key(script) not in excluded
        ]
        if not eligible:
            return []

        count = min(int(count), len(eligible))

        # Myket affinity remains the master criterion. The secondary quality
        # criterion is now the Bayesian ODRS score; the raw star average is used
        # only by _eligible_featured_scripts() for the >= 3.5-star gate.
        ranking_inputs = []
        for script in eligible:
            try:
                bayesian_score = float(script.get("review_subscore"))
            except (TypeError, ValueError):
                bayesian_score = 0.0
            ranking_inputs.append((
                str(script.get("category") or ""),
                bayesian_score,
            ))

        ranked_indices = _catalog_rs.app_page_featured_rank(
            category,
            ranking_inputs,
            count,
            random.getrandbits(64),
            os.path.join(os.path.dirname(__file__), "myket_affinity.json"),
        )
        selected = [
            eligible[index]
            for index in ranked_indices
            if 0 <= index < len(eligible)
        ]
        return self._materialize_featured_selection(selected)


    def _choose_featured_large_positions(self, rows, columns, count):
        """Pick moved large spans while minimizing ordinary-card replacement."""
        if count <= 0 or rows < 2 or columns <= 0:
            self._featured_large_positions = set()
            return []

        previous = set(getattr(self, "_featured_large_positions", set()))
        all_positions = [
            (column, row)
            for column in range(columns)
            for row in range(rows - 1)
        ]

        def find_layout(candidates):
            candidates = list(candidates)
            random.shuffle(candidates)

            def overlaps(position, chosen):
                column, row = position
                return any(
                    column == other_column
                    and not (row + 1 < other_row or other_row + 1 < row)
                    for other_column, other_row in chosen
                )

            def search(index, chosen):
                if len(chosen) == count:
                    return list(chosen)
                if len(candidates) - index < count - len(chosen):
                    return None
                for candidate_index in range(index, len(candidates)):
                    candidate = candidates[candidate_index]
                    if overlaps(candidate, chosen):
                        continue
                    result = search(candidate_index + 1, chosen + [candidate])
                    if result is not None:
                        return result
                return None

            return search(0, [])

        # Preserve the existing rule that large cards should move. Generate several
        # valid moved layouts, then choose the one that changes the fewest occupied
        # cells. This directly maximizes the number of ordinary cards we can rebind.
        fresh_positions = [pos for pos in all_positions if pos not in previous]
        candidates = []
        for _ in range(32):
            layout = find_layout(fresh_positions)
            if layout is not None:
                candidates.append(layout)

        if not candidates:
            # Geometry can make a completely fresh set impossible.
            for _ in range(32):
                layout = find_layout(all_positions)
                if layout is not None:
                    candidates.append(layout)

        if not candidates:
            self._featured_large_positions = set()
            return []

        previous_cells = set()
        for position in previous:
            previous_cells.update(self._featured_occupied_cells(position))

        def changed_cells(layout):
            new_cells = set()
            for position in layout:
                new_cells.update(self._featured_occupied_cells(position))
            return len(previous_cells.symmetric_difference(new_cells))

        best_cost = min(changed_cells(layout) for layout in candidates)
        best = [layout for layout in candidates if changed_cells(layout) == best_cost]
        chosen = random.choice(best)
        self._featured_large_positions = set(chosen)
        return chosen

    @staticmethod
    def _featured_occupied_cells(position):
        column, row = position
        return {(column, row + offset) for offset in range(2)}

    def assign_featured_big_scripts(self, scripts, big_count, exclude_keys=()):
        """Reorder scripts so big cards are first, chosen by popularity eligibility.

        Returns (reordered_scripts, actual_big_count). Does not mutate input list.
        """
        scripts = list(scripts or ())
        if big_count <= 0 or not scripts:
            return scripts, 0

        # Clamp so at least one ordinary/other card remains beside big cards.
        big_count = min(int(big_count), max(0, len(scripts) - 1))
        if big_count == 0:
            return scripts, 0

        excluded = set(exclude_keys or ())

        # Collect candidates with popularity key and eligibility.
        candidates = [
            (popularity.featured_popularity_key(script), index, script)
            for index, script in enumerate(scripts)
            if is_big_card_eligible(script)
            and self._featured_script_key(script) not in excluded
        ]
        # Sort by popularity key ascending (highest popularity first via negative score).
        candidates.sort(key=lambda t: t[0])

        if not candidates:
            return scripts, 0

        chosen = candidates[:big_count]
        chosen_indices = {c[1] for c in chosen}
        if not chosen_indices:
            return scripts, 0

        # Build reordered list: chosen big scripts first (in sorted popularity order),
        # then remaining scripts in original order.
        reordered = [script for _key, _index, script in chosen]
        reordered.extend(
            script for index, script in enumerate(scripts)
            if index not in chosen_indices
        )
        return reordered, len(chosen_indices)

    def _clear_random_scripts(self):
        """Remove every currently displayed featured card."""
        for child in self.random_scripts_flowbox.get_children():
            child.destroy()
        self.random_scripts_flowbox.set_opacity(1.0)

    def _animate_featured_opacity(self, target, on_complete=None):
        """Animate card opacity without changing the grid's GTK allocation."""
        if getattr(self, "_featured_swap_timer", None):
            GLib.source_remove(self._featured_swap_timer)
            self._featured_swap_timer = None

        grid = self.random_scripts_flowbox
        start = float(grid.get_opacity())
        target = float(target)
        began = GLib.get_monotonic_time()
        duration = max(1, int(self.FEATURED_SWAP_ANIMATION_MS)) * 1000

        def frame():
            progress = min(1.0, (GLib.get_monotonic_time() - began) / duration)
            # Smoothstep eases both ends of the fade.
            eased = progress * progress * (3.0 - 2.0 * progress)
            grid.set_opacity(start + (target - start) * eased)
            if progress < 1.0:
                return True
            self._featured_swap_timer = None
            grid.set_opacity(target)
            if on_complete is not None:
                on_complete()
            return False

        self._featured_swap_timer = GLib.timeout_add(16, frame)

    def _crossfade_featured_cards(self, scripts, count, layout):
        """Fade old cards out, rebuild, then stagger-fade the new cards in."""
        def replace():
            widgets = self._populate_random_scripts(scripts, count, layout)
            self.random_scripts_flowbox.set_opacity(1.0)
            if widgets:
                self.animate_item_batch(
                    widgets, duration_ms=self.FEATURED_SWAP_ANIMATION_MS
                )
            else:
                self._animate_featured_opacity(1.0)

        self._animate_featured_opacity(0.0, replace)

    def _hide_featured_section(self, discard=False):
        """Hide Featured Scripts without losing its current state by default."""
        if featured_debug_enabled():
            log_featured_debug(
                "HIDE_FEATURED_SECTION",
                discard=discard,
                snapshot=featured_debug_snapshot(self),
            )
        if getattr(self, "_featured_swap_timer", None):
            GLib.source_remove(self._featured_swap_timer)
            self._featured_swap_timer = None

        # The outer revealer owns section visibility; grid opacity owns card fades.
        self.random_scripts_flowbox.set_opacity(1.0)
        self.featured_scripts_revealer.set_reveal_child(False)

        if discard:
            self._clear_random_scripts()
            self._featured_last_count = 0
            self._featured_last_layout = None
            self._featured_history = []
            self._featured_large_positions = set()

    def _invalidate_featured_scripts(self):
        """Discard Featured state when its backing script data becomes stale."""
        self._stop_random_scripts_refresh_timer()
        self._hide_featured_section(discard=True)

    def _prepare_featured_language_rebuild(self):
        """Reset Featured while the outer language cross-fade already hides the UI.

        Unlike normal invalidation, keep the section revealer logically open. Collapsing
        the SLIDE_DOWN revealer during a language transaction changes the main-menu
        requisition while category geometry is being measured, so repeated rebuilds
        can feed different transient heights back into Featured capacity.
        """
        self._stop_random_scripts_refresh_timer()
        self._clear_random_scripts()
        self._featured_last_count = 0
        self._featured_last_layout = None
        self._featured_history = []
        self._featured_large_positions = set()
        self._featured_first_layout_committed = True

        # main_stack is already fully transparent here. Keeping the revealer open
        # removes an unnecessary animated geometry transition from the hidden rebuild.
        self.featured_scripts_revealer.set_reveal_child(True)
        self.random_scripts_flowbox.set_opacity(1.0)

    def _reveal_initial_featured_layout(self):
        """Reveal Featured after the first grid allocation has settled."""
        debug = featured_debug_enabled()
        if (
            not self.all_scripts
            or self.current_category_info is not None
            or self.main_stack.get_visible_child_name() != "categories"
            or getattr(self, "_language_transition_active", False)
        ):
            if debug:
                log_featured_debug(
                    "REVEAL_INITIAL_SKIP",
                    reason="state-changed",
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        grid = self.random_scripts_flowbox
        grid_preferred = grid.get_preferred_height()
        container_preferred = None
        if grid_preferred[1] > 0:
            container_preferred = (
                self.featured_scripts_container.get_preferred_height()
            )

        if grid_preferred[1] <= 0 or container_preferred[1] <= 0:
            if debug:
                log_featured_debug(
                    "REVEAL_INITIAL_WAIT",
                    grid_preferred_height=grid_preferred,
                    container_preferred_height=container_preferred,
                    snapshot=featured_debug_snapshot(self),
                )
            GLib.timeout_add(16, self._reveal_initial_featured_layout)
            return False

        self.featured_scripts_revealer.set_reveal_child(True)
        grid.set_opacity(1.0)
        if debug:
            log_featured_debug(
                "REVEAL_INITIAL",
                grid_preferred_height=grid_preferred,
                container_preferred_height=container_preferred,
                snapshot=featured_debug_snapshot(self),
            )
        return False

    def _populate_random_scripts(self, scripts, count, layout):
        """
        Replace Featured content.

        Geometry changes deliberately use the original full redraw. When geometry
        is unchanged, ordinary cards whose cells remain ordinary are rebound in
        place; only large cards and cells whose role changes are rebuilt.
        """
        self._featured_swap_timer = None
        self._featured_swap_required_by_layout = False
        debug = featured_debug_enabled()

        on_categories_view = (
            self.current_category_info is None
            and self.main_stack.get_visible_child_name() == "categories"
        )
        if debug:
            log_featured_debug(
                "POPULATE_ENTER",
                requested_count=count,
                requested_scripts=len(scripts or ()),
                layout=dict(layout or {}),
                requested_keys=[
                    self._featured_script_key(script)
                    for script in (scripts or ())
                ],
                snapshot=featured_debug_snapshot(self),
            )
        if not self.all_scripts or not on_categories_view or count <= 0:
            if debug:
                log_featured_debug(
                    "POPULATE_SKIP",
                    reason="empty-or-not-main-menu",
                    on_categories_view=on_categories_view,
                    all_scripts=bool(self.all_scripts),
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        scripts = list(scripts or ())
        count = min(int(count), len(scripts))
        if count <= 0:
            self._hide_featured_section(discard=False)
            return False
        if len(scripts) > count:
            scripts = scripts[:count]
        created_widgets = []

        # Determine big count from layout geometry.
        columns = int(layout.get("columns", 0) or 0)
        rows = int(layout.get("rows", 0) or 0)
        big_count = min(int(layout.get("big_count", 0) or 0), len(scripts))
        blocked = self._featured_big_reserved_cells(columns, big_count)
        # Keep the large-card allowance used by the capacity calculation. Recomputing
        # it from the final item count applies the population cap a second time and
        # downgrades chosen large cards to ordinary ones, leaving trailing grid holes.
        planned_large_count = layout.get("large_count")
        if planned_large_count is None:
            planned_large_count = self._calculate_featured_large_count(
                rows, columns, len(scripts)
            )
        large_count = min(
            int(planned_large_count or 0),
            self._max_featured_large_slots(rows, columns, blocked),
            max(0, len(scripts) - big_count),
        )

        # Materialization should normally preserve the requested count. If a
        # component disappeared during a catalog swap, compact the logical grid
        # around what actually materialized instead of handing Rust phantom rows.
        planned_count = int(layout.get("item_count", count) or count)
        if count < planned_count and rows > 0 and columns > 0:
            rows = min(rows, max(1, (count + columns - 1) // columns))
            blocked = self._featured_big_reserved_cells(columns, big_count)
            for _ in range(4):
                large_count = min(
                    large_count,
                    self._max_featured_large_slots(rows, columns, blocked),
                    max(0, count - big_count),
                )
                required_slots = count + large_count + 9 * big_count
                compact_rows = min(
                    rows,
                    max(1, (required_slots + columns - 1) // columns),
                )
                if compact_rows == rows:
                    break
                rows = compact_rows
            blocked = self._featured_big_reserved_cells(columns, big_count)
            large_count = min(
                large_count,
                self._max_featured_large_slots(rows, columns, blocked),
                max(0, count - big_count),
            )

        # Reorder scripts so big cards are first, chosen by popularity eligibility.
        # If fewer big-eligible cards are available than the grid allowance assumed,
        # refit the selection to the actual big count instead of leaving the cells
        # those big cards would have occupied empty.
        planned_big_count = big_count
        requested_big_count = big_count
        if rows > 0 and columns > 0:
            for _ in range(3):
                scripts, actual_big_count = self.assign_featured_big_scripts(
                    scripts, requested_big_count
                )
                blocked = self._featured_big_reserved_cells(columns, actual_big_count)
                large_count = min(
                    large_count,
                    self._max_featured_large_slots(rows, columns, blocked),
                    max(0, len(scripts) - actual_big_count),
                )
                needed_count = max(
                    0,
                    rows * columns - large_count - 9 * actual_big_count,
                )
                if needed_count > len(scripts):
                    expanded = self._select_random_scripts(needed_count)
                    if len(expanded) <= len(scripts):
                        break
                    scripts = expanded[:needed_count]
                    continue
                if needed_count < len(scripts):
                    scripts = scripts[:needed_count]
                break
        else:
            scripts, actual_big_count = self.assign_featured_big_scripts(
                scripts, requested_big_count
            )
        big_count = actual_big_count
        count = len(scripts)
        if big_count != planned_big_count and rows > 0 and columns > 0:
            min_rows = (
                9 if big_count >= 3 else 7 if big_count >= 2 else 5 if big_count > 0 else 1
            )
            for _ in range(4):
                blocked = self._featured_big_reserved_cells(columns, big_count)
                large_count = min(
                    large_count,
                    self._max_featured_large_slots(rows, columns, blocked),
                    max(0, count - big_count),
                )
                required_slots = count + large_count + 9 * big_count
                compact_rows = max(
                    min_rows,
                    max(1, (required_slots + columns - 1) // columns),
                )
                compact_rows = min(rows, compact_rows)
                if compact_rows == rows:
                    break
                rows = compact_rows
        blocked = self._featured_big_reserved_cells(columns, big_count)
        large_count = min(
            large_count,
            self._max_featured_large_slots(rows, columns, blocked),
            max(0, len(scripts) - big_count),
        )
        if actual_big_count != int(layout.get("big_count", 0) or 0):
            layout = dict(layout)
            layout["big_count"] = actual_big_count
        if isinstance(getattr(self, "_featured_layout_metrics", None), dict):
            self._featured_layout_metrics["item_count"] = count
            self._featured_layout_metrics["big_count"] = big_count
            self._featured_layout_metrics["large_count"] = large_count

        if debug:
            log_featured_debug(
                "POPULATE_RESOLVED",
                planned_item_count=planned_count,
                planned_big_count=planned_big_count,
                requested_big_count=requested_big_count,
                actual_big_count=actual_big_count,
                final_count=count,
                final_big_count=big_count,
                final_large_count=large_count,
                rows=rows,
                columns=columns,
                layout=dict(layout),
                metrics=getattr(self, "_featured_layout_metrics", None),
                selected_keys=[
                    self._featured_script_key(script) for script in scripts
                ],
            )

        card_height = int(layout.get("card_height", 52))
        row_spacing = int(layout.get("row_spacing", 12))
        if rows <= 0 or columns <= 0:
            if debug:
                log_featured_debug(
                    "POPULATE_SKIP",
                    reason="invalid-rows-columns",
                    rows=rows,
                    columns=columns,
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        new_signature = (rows, columns, large_count, big_count, count)
        previous_signature = getattr(self, "_featured_last_layout", None)
        existing_children = list(self.random_scripts_flowbox.get_children())
        same_geometry = bool(existing_children) and previous_signature == new_signature

        # Featured rerolls deliberately move large cards to different cells.  That
        # means a nominally "same geometry" reroll is still a structural Gtk.Grid
        # mutation: some ordinary 1x1 cells become 1x2 spans and the previous 1x2
        # spans become ordinary cells.  Reusing the surviving normal widgets across
        # that mutation proved unsafe after maximize/language/restore allocation
        # cycles: GTK can retain stale child visibility/allocation state, leaving only
        # the freshly-created large cards visible on the next timed reroll.
        #
        # Preserve the previous large positions for Rust's placement diversity, but
        # rebuild the grid contents atomically every time.  Ordinary cards are created
        # by the native Rust batch path, so the small amount of extra construction is
        # bounded and avoids a much more expensive/fragile mixed reuse/reparent pass.
        previous_large_positions = set(
            getattr(self, "_featured_large_positions", set())
        )
        self._clear_random_scripts()
        # Every previous card is destroyed here; a selection pointing at one
        # would otherwise survive as a dangling (never-focusable) reference.
        self._clear_featured_selection()
        existing_children = []
        same_geometry = False

        # Build candidate flags for big (5 rows x 2 columns), large (1x2), and ordinary (1x1) cards.
        # The Rust planner expects first big_count entries to be designated big.
        candidate_flags = [
            (
                bool(script.get("description_localized", False)),
                self._is_linuxtoys_curated_featured(script),
            )
            for script in scripts
        ]

        # Plan using the big-aware layout function.
        plan = _catalog_rs.featured_big_layout_plan(
            candidate_flags,
            rows,
            columns,
            actual_big_count,
            large_count,
            list(previous_large_positions),
            random.getrandbits(64),
        )

        # Split plan entries: big (width==2,height==5), large (width==1,height==2), normal (1x1).
        big_entries = [
            (scripts[index], (column, row, width, height))
            for index, column, row, width, height in plan
            if width > 1
        ]
        large_entries = [
            (scripts[index], (column, row))
            for index, column, row, width, height in plan
            if width == 1 and height == 2
        ]
        normal_entries = [
            (scripts[index], (column, row))
            for index, column, row, width, height in plan
            if width == 1 and height == 1
        ]

        big_scripts = [script for script, _position in big_entries]
        large_positions = [position for _script, position in large_entries]
        large_count = len(large_positions)
        big_count = len(big_entries)
        self._featured_large_positions = set(large_positions)
        new_signature = (rows, columns, large_count, big_count, count)
        if isinstance(getattr(self, "_featured_layout_metrics", None), dict):
            self._featured_layout_metrics["big_count"] = big_count
            self._featured_layout_metrics["large_count"] = large_count
        if debug:
            log_featured_debug(
                "POPULATE_PLAN",
                new_signature=new_signature,
                plan=plan,
                big_entries=[
                    (position, self._featured_script_key(script))
                    for script, position in big_entries
                ],
                large_entries=[
                    (position, self._featured_script_key(script))
                    for script, position in large_entries
                ],
                normal_entries=[
                    (position, self._featured_script_key(script))
                    for script, position in normal_entries
                ],
                previous_large_positions=sorted(previous_large_positions),
            )

        # Track every cell occupied by big and large cards for occupancy checks.
        occupied = set()
        for _script, (column, row, width, height) in big_entries:
            for dr in range(height):
                for dc in range(width):
                    occupied.add((column + dc, row + dr))
        for position in large_positions:
            occupied.update(self._featured_occupied_cells(position))

        previous_occupied = set()
        for position in previous_large_positions:
            previous_occupied.update(self._featured_occupied_cells(position))

        large_height = (2 * card_height) + row_spacing
        big_height = (5 * card_height) + (4 * row_spacing)

        # ---- Create big 5x2 widgets first (lower-grid top-left positions) ----
        for script_info, (column, row, width, height) in big_entries:
            widget = self.create_native_featured_big_widget(
                self.random_scripts_flowbox,
                script_info,
                (column, row),
                featured_height=big_height,
            )
            if widget is None:
                raise RuntimeError("Featured big card creation failed")
            self._bind_featured_card(widget, script_info, large=True)
            created_widgets.append(widget)

        def prepare_widget(script_info, *, large=False):
            widget = self.create_item_widget(
                script_info,
                featured_large=large,
                featured_height=large_height if large else 0,
            )
            return self._bind_featured_card(widget, script_info, large=large)

        reusable_normals = {}
        if same_geometry:
            # Read positions from Gtk.Grid itself. Stable ordinary cells remain
            # parented throughout the swap; large cards and role-changing cells do not.
            for widget in existing_children:
                left = self.random_scripts_flowbox.child_get_property(widget, "left-attach")
                top = self.random_scripts_flowbox.child_get_property(widget, "top-attach")
                width = self.random_scripts_flowbox.child_get_property(widget, "width")
                height = self.random_scripts_flowbox.child_get_property(widget, "height")
                position = (int(left), int(top))

                if int(width) == 1 and int(height) == 1 and position not in occupied:
                    reusable_normals[position] = widget
                else:
                    widget.destroy()

        # Large cards are intentionally cheap structural churn. We do not try to
        # preserve/reparent them; the placement algorithm instead minimizes how many
        # ordinary cells have to be sacrificed when the large spans move.
        for script_info, position in large_entries:
            widget = self.create_native_featured_large_widget(
                self.random_scripts_flowbox,
                script_info,
                position,
                featured_height=large_height,
            )
            if widget is None:
                column, row = position
                widget = prepare_widget(script_info, large=True)
                self.random_scripts_flowbox.attach(widget, column, row, 1, 2)
            else:
                self._bind_featured_card(widget, script_info, large=True)
            created_widgets.append(widget)

        new_normals = []
        for script_info, position in normal_entries:
            widget = reusable_normals.pop(position, None)
            if widget is not None:
                self.update_featured_normal_widget(widget, script_info)
            else:
                new_normals.append((script_info, position))

        if new_normals:
            native_widgets = self.create_native_featured_grid_batch(
                self.random_scripts_flowbox, new_normals, card_height=card_height
            )
            if native_widgets is None:
                native_widgets = []
                for script_info, position in new_normals:
                    widget = prepare_widget(script_info, large=False)
                    column, row = position
                    self.random_scripts_flowbox.attach(widget, column, row, 1, 1)
                    native_widgets.append(widget)
            else:
                for widget, (script_info, _position) in zip(native_widgets, new_normals):
                    self._bind_featured_card(widget, script_info, large=False)
            created_widgets.extend(native_widgets)

        # Defensive cleanup if selection/capacity ever leaves an old normal card
        # without a corresponding new item.
        for widget in reusable_normals.values():
            widget.destroy()

        self._featured_last_count = count
        self._featured_last_layout = new_signature


        displayed_keys = {
            self._featured_script_key(script_info)
            for script_info in scripts
        }
        history_limit = self._featured_history_limit(count)
        history = list(getattr(self, "_featured_history", ()))
        history.append(displayed_keys)
        self._featured_history = history[-history_limit:]

        # The surrounding Featured hierarchy was already shown during window
        # startup. Only cards attached after that point start hidden, so limit the
        # recursive show traversal to the grid instead of the whole revealer tree.
        self.random_scripts_flowbox.show_all()
        # Force a preferred-size measurement after attaching all Featured cards.
        self.random_scripts_flowbox.get_preferred_height()

        # On the very first Featured draw GTK may still be propagating the new
        # Gtk.Grid requisition through the section container hierarchy.
        # This is especially easy to hit on the fast startup path where the
        # AppStream runtime pickle is already available. Revealing immediately
        # can therefore expose one transient allocation with excess space above
        # the grid.
        #
        # Let the newly populated grid request its final geometry first, then
        # reveal it from the next main-loop iteration. Later redraws already have
        # established geometry and can be revealed immediately.
        if not getattr(self, "_featured_first_layout_committed", False):
            self._featured_first_layout_committed = True

            self.random_scripts_flowbox.set_opacity(0.0)
            self.featured_scripts_revealer.set_reveal_child(False)

            # Attaching and showing the new grid children already invalidates GTK's
            # requisition chain. Avoid explicitly invalidating all four ancestors;
            # that only repeats the same size negotiation before the idle reveal.
            GLib.idle_add(self._reveal_initial_featured_layout)
        else:
            self.featured_scripts_revealer.set_reveal_child(True)
            self.random_scripts_flowbox.set_opacity(1.0)

        self._schedule_featured_geometry_reconcile()
        if debug:
            attached_cells = []
            for widget in self.random_scripts_flowbox.get_children():
                attached_cells.append(
                    (
                        int(self.random_scripts_flowbox.child_get_property(
                            widget, "left-attach"
                        )),
                        int(self.random_scripts_flowbox.child_get_property(
                            widget, "top-attach"
                        )),
                        int(self.random_scripts_flowbox.child_get_property(
                            widget, "width"
                        )),
                        int(self.random_scripts_flowbox.child_get_property(
                            widget, "height"
                        )),
                    )
                )
            log_featured_debug(
                "POPULATE_EXIT",
                created_widgets=len(created_widgets),
                attached_cells=sorted(attached_cells),
                attached_max_row=max(
                    (top + height for _left, top, _width, height in attached_cells),
                    default=0,
                ),
                attached_max_column=max(
                    (left + width for left, _top, width, _height in attached_cells),
                    default=0,
                ),
                grid_preferred_height=self.random_scripts_flowbox.get_preferred_height(),
                container_preferred_height=(
                    self.featured_scripts_container.get_preferred_height()
                ),
                last_layout=self._featured_last_layout,
                metrics=getattr(self, "_featured_layout_metrics", None),
                snapshot=featured_debug_snapshot(self),
            )

        return created_widgets

    def _schedule_featured_geometry_reconcile(self):
        """Re-check Featured fit after the main menu settles.

        Two things can leave the spawned section taller than the viewport
        (stray gaps plus scrolling even though the card count is adequate):
        the first capacity pass may measure the main menu mid-population, and
        large cards render taller than the per-row metric the slot planner
        counts. Deferred passes compare the settled section's preferred
        height with the space actually left below the menu and shave one
        planned row per pass while it overflows; the clamp persists so
        rotations keep the fitted plan, and a settled window resize clears it
        for a fresh measurement.
        """
        self._featured_reconcile_generation = (
            getattr(self, "_featured_reconcile_generation", 0) + 1
        )
        generation = self._featured_reconcile_generation
        debug = featured_debug_enabled()
        if debug:
            log_featured_debug(
                "RECONCILE_SCHEDULED",
                generation=generation,
                delays_ms=(350, 900, 1800),
                snapshot=featured_debug_snapshot(self),
            )

        def _reconcile_pass(delay_ms):
            if getattr(self, "_featured_reconcile_generation", 0) != generation:
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="stale-generation",
                        current_generation=getattr(
                            self, "_featured_reconcile_generation", None
                        ),
                    )
                return False  # a newer populate owns reconciliation
            if (
                getattr(self, "_language_transition_active", False)
                or self.main_stack.get_visible_child_name() != "categories"
            ):
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="language-or-not-main-menu",
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            # A pending card swap or a running revealer transition reports
            # transient heights. Measuring during one produced phantom overflow
            # and shaved a planned row on every rotation.
            if getattr(self, "_featured_swap_timer", None):
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="swap-timer-pending",
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            for revealer in (self.featured_scripts_revealer,):
                if (
                    revealer.get_reveal_child() != revealer.get_child_revealed()
                ):
                    if debug:
                        log_featured_debug(
                            "RECONCILE_SKIP",
                            delay_ms=delay_ms,
                            generation=generation,
                            reason="revealer-not-settled",
                            snapshot=featured_debug_snapshot(self),
                        )
                    return False
            view_height = self.categories_view.get_allocated_height()
            menu_height = self.categories_flowbox.get_allocated_height()
            if view_height <= 1 or menu_height <= 1:
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="unallocated",
                        view_height=view_height,
                        menu_height=menu_height,
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            menu_height += (
                self.categories_flowbox.get_margin_top()
                + self.categories_flowbox.get_margin_bottom()
            )
            budget = view_height - menu_height
            container = self.featured_scripts_container
            allocated_height = container.get_allocated_height()
            if allocated_height <= 1:
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="container-unallocated",
                        view_height=view_height,
                        menu_height=menu_height,
                        budget=budget,
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            # Measure the settled section allocation rather than its preferred
            # height. GtkGrid reports a height-for-width preference based on
            # the large cards' minimum column width, which can exceed the row
            # metrics the slot planner uses even though the rendered section
            # fits inside the viewport. Allocation excludes widget margins, so
            # add the container's vertical margins back to get the space it
            # actually occupies below the menu.
            vertical_margins = container.get_margin_top() + container.get_margin_bottom()
            container_height = allocated_height + vertical_margins
            if container_height <= budget:
                self._featured_overflow_pending = None
                if debug:
                    log_featured_debug(
                        "RECONCILE_FIT",
                        delay_ms=delay_ms,
                        view_height=view_height,
                        menu_height=menu_height,
                        budget=budget,
                        container_allocated_height=allocated_height,
                        container_margins=vertical_margins,
                        container_height=container_height,
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            metrics = getattr(self, "_featured_layout_metrics", None) or {}
            rows = int(metrics.get("rows", 0))
            if rows <= 1:
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        generation=generation,
                        reason="only-one-row",
                        view_height=view_height,
                        menu_height=menu_height,
                        budget=budget,
                        container_height=container_height,
                        metrics=metrics,
                    )
                return False

            # Two consecutive identical sightings before shaving. A single
            # transient allocation used to shave one row per rotation; requiring
            # confirmation means only settled overflow clamps the plan.
            state = (rows, container_height, budget)
            if getattr(self, "_featured_overflow_pending", None) != state:
                self._featured_overflow_pending = state
                if debug:
                    log_featured_debug(
                        "RECONCILE_OVERFLOW_PENDING",
                        delay_ms=delay_ms,
                        view_height=view_height,
                        menu_height=menu_height,
                        budget=budget,
                        container_height=container_height,
                        overflow=container_height - budget,
                        state=state,
                        metrics=metrics,
                        snapshot=featured_debug_snapshot(self),
                    )
                return False
            # The row_budget_override already encodes this exact shave: the
            # clamp is applied to every rotation, so re-shaving the same
            # measured overflow would keep removing rows reroll after reroll.
            if getattr(self, "_featured_last_shave_state", None) == state:
                if debug:
                    log_featured_debug(
                        "RECONCILE_SKIP",
                        delay_ms=delay_ms,
                        reason="already-shaved-state",
                        state=state,
                    )
                return False
            self._featured_overflow_pending = None
            self._featured_last_shave_state = state
            previous_override = getattr(self, "_featured_row_budget_override", None)
            self._featured_row_budget_override = rows - 1
            if debug:
                log_featured_debug(
                    "RECONCILE_SHAVE",
                    delay_ms=delay_ms,
                    view_height=view_height,
                    menu_height=menu_height,
                    budget=budget,
                    container_height=container_height,
                    overflow=container_height - budget,
                    previous_override=previous_override,
                    new_override=self._featured_row_budget_override,
                    metrics=metrics,
                    snapshot=featured_debug_snapshot(self),
                )
            self._refresh_random_scripts_display(force=False)
            return False

        for delay_ms in (350, 900, 1800):
            GLib.timeout_add(delay_ms, _reconcile_pass, delay_ms)

    def _refresh_random_scripts_display(self, force=False):
        """
        Recalculate and refresh the featured section.

        The first set reveals the whole section. Later replacements fade the cards
        out, swap them while hidden, then fade the replacement set in.
        """
        debug = featured_debug_enabled()
        if debug:
            log_featured_debug(
                "REFRESH_ENTER",
                force=force,
                snapshot=featured_debug_snapshot(self),
            )
        if not getattr(self, "_featured_pool_complete", False):
            # The bootstrap pool is structural-only (LinuxToys-exclusive
            # entries): spawning from it rolls an appless Featured section.
            # publish_full_featured triggers the spawn with the full pool.
            if debug:
                log_featured_debug(
                    "REFRESH_SKIP",
                    force=force,
                    reason="pool-incomplete",
                    snapshot=featured_debug_snapshot(self),
                )
            return False
        on_categories_view = (
            self.current_category_info is None
            and self.main_stack.get_visible_child_name() == "categories"
        )

        if not self.all_scripts or not on_categories_view:
            # Navigation is not an invalidation event. A queued timer/resize callback
            # can arrive just after the stack changes, so simply stop here and keep
            # the existing cards intact for the next visit to the main menu.
            if debug:
                log_featured_debug(
                    "REFRESH_SKIP",
                    force=force,
                    reason="empty-or-not-main-menu",
                    on_categories_view=on_categories_view,
                    all_scripts=bool(self.all_scripts),
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        count = self._calculate_random_scripts_count()

        if count <= 0:
            # Temporarily hide when no complete row fits, but retain the chosen cards.
            self._hide_featured_section(discard=False)
            if debug:
                log_featured_debug(
                    "REFRESH_HIDE",
                    force=force,
                    reason="count<=0",
                    snapshot=featured_debug_snapshot(self),
                )
            return True

        current_children = self.random_scripts_flowbox.get_children()
        layout = dict(getattr(self, "_featured_layout_metrics", {}) or {})
        layout_signature = (
            int(layout.get("rows", 0)),
            int(layout.get("columns", 0)),
            int(layout.get("large_count", 0)),
            int(layout.get("big_count", 0)),
            count,
        )
        layout_changed = (
            layout_signature != getattr(self, "_featured_last_layout", None)
        )
        if debug:
            log_featured_debug(
                "REFRESH_PLAN",
                force=force,
                count=count,
                layout=layout,
                layout_signature=layout_signature,
                layout_changed=layout_changed,
                current_children=len(current_children),
                snapshot=featured_debug_snapshot(self),
            )

        if not (force or layout_changed or not current_children):
            # Same plan with cards already on screen: nothing to roll, just make
            # sure the section is revealed.
            self.featured_scripts_revealer.show_all()
            self.featured_scripts_revealer.set_reveal_child(True)
            self.random_scripts_flowbox.set_opacity(1.0)
            if debug:
                log_featured_debug(
                    "REFRESH_REVEAL_EXISTING",
                    force=force,
                    snapshot=featured_debug_snapshot(self),
                )
            return True

        scripts = self._select_random_scripts(count)
        if debug:
            log_featured_debug(
                "REFRESH_SELECTED",
                force=force,
                selected_count=len(scripts),
                selected_keys=[
                    self._featured_script_key(script) for script in scripts
                ],
            )

        if getattr(self, "_featured_swap_timer", None):
            GLib.source_remove(self._featured_swap_timer)
            self._featured_swap_timer = None
            if debug:
                log_featured_debug("REFRESH_SWAP_TIMER_CLEARED", force=force)

        if current_children and (force or not layout_changed):
            # Content rotations keep the cosmetic cross-fade. A forced reroll can
            # report a changed geometry signature (for example when the selected
            # pool happens to hold fewer big-card candidates than planned), but
            # it is still a cosmetic rotation and must fade rather than hard-swap.
            # Structural resizes arrive with force=False and still rebuild directly.
            self._featured_swap_required_by_layout = False
            if debug:
                log_featured_debug(
                    "REFRESH_CROSSFADE",
                    count=count,
                    layout=layout,
                    snapshot=featured_debug_snapshot(self),
                )
            self._crossfade_featured_cards(scripts, count, layout)
        else:
            # A settled resize that changes rows/columns is structural, not a
            # cosmetic card swap. Rebuilding through a hidden Gtk.Revealer left its
            # previous allocation in the surrounding vertical box for one layout
            # cycle, which is what produced the one-off title/card gap on the second
            # draw. Apply the final geometry immediately instead.
            self._featured_swap_required_by_layout = False
            if debug:
                log_featured_debug(
                    "REFRESH_POPULATE",
                    count=count,
                    layout=layout,
                    layout_changed=layout_changed,
                    snapshot=featured_debug_snapshot(self),
                )
            self._populate_random_scripts(scripts, count, layout)
            if layout_changed:
                self.random_scripts_flowbox.queue_resize()
                self.featured_scripts_container.queue_resize()
        if debug:
            log_featured_debug(
                "REFRESH_EXIT",
                force=force,
                snapshot=featured_debug_snapshot(self),
            )

        return True

    def _on_featured_size_allocate(self, _widget, _allocation):
        """
        Debounce resize events and update the featured layout after allocation.

        Returning to the main menu deliberately waits for this signal instead of
        measuring geometry from an idle callback. Gtk.Stack transitions can leave
        the categories view reporting its previous allocation for a short time;
        using that stale size caused a wrong Featured set to flash before the real
        allocation arrived.
        """
        debug = featured_debug_enabled()
        allocation_size = (
            max(0, int(getattr(_allocation, "width", 0))),
            max(0, int(getattr(_allocation, "height", 0))),
        )
        allocation_changed = (
            allocation_size != getattr(self, "_featured_viewport_allocation", None)
        )
        if debug:
            log_featured_debug(
                "SIZE_ALLOCATE",
                allocation_size=allocation_size,
                allocation_changed=allocation_changed,
                waiting_for_allocation=bool(
                    getattr(self, "_featured_waiting_for_allocation", False)
                ),
                visible_page=self.main_stack.get_visible_child_name(),
                focused=getattr(self, "_window_focused", True),
                snapshot=featured_debug_snapshot(self),
            )
        if self.main_stack.get_visible_child_name() != "categories":
            return
        if getattr(self, "_language_transition_active", False):
            # The language transaction owns Featured until translated category
            # geometry and native decoration are fully settled.
            if debug:
                log_featured_debug(
                    "SIZE_ALLOCATE_SKIP",
                    reason="language-transition",
                    allocation_size=allocation_size,
                )
            return

        if not getattr(self, "_window_focused", True):
            # Focus changes can emit transient allocations. Compare against the
            # last focused baseline on focus-in instead of treating them as
            # settled geometry, and never rebuild while inactive.
            if allocation_changed:
                self._featured_resize_deferred = True
            if debug:
                log_featured_debug(
                    "SIZE_ALLOCATE_SKIP",
                    reason="unfocused",
                    allocation_size=allocation_size,
                    allocation_changed=allocation_changed,
                    deferred=bool(getattr(self, "_featured_resize_deferred", False)),
                )
            return
        if allocation_changed:
            self._featured_geometry_changed_pending = True
        waiting_for_allocation = bool(
            getattr(self, "_featured_waiting_for_allocation", False)
        )
        if not allocation_changed and not waiting_for_allocation:
            if debug:
                log_featured_debug(
                    "SIZE_ALLOCATE_SKIP",
                    reason="unchanged-and-not-waiting",
                    allocation_size=allocation_size,
                )
            return
        self._featured_viewport_allocation = allocation_size

        # Window owns the only responsive debounce timer. This signal is still
        # important for navigation back to the main menu, where the window itself
        # may not have changed size. A navigation return deliberately bypasses the
        # duplicate-allocation guard once via _featured_waiting_for_allocation.
        request_settle = getattr(self, "_request_window_resize_settle", None)
        if debug:
            log_featured_debug(
                "SIZE_ALLOCATE_SETTLE",
                allocation_size=allocation_size,
                allocation_changed=allocation_changed,
                waiting_for_allocation=waiting_for_allocation,
                has_window_settle=request_settle is not None,
            )
        if request_settle is not None:
            request_settle()
        else:
            self._apply_featured_resize()

    def _apply_featured_resize(self):
        """Apply the resize-triggered featured-section update using settled geometry."""
        debug = featured_debug_enabled()
        self._featured_resize_timer = None
        if debug:
            log_featured_debug(
                "APPLY_RESIZE_ENTER",
                snapshot=featured_debug_snapshot(self),
            )

        if getattr(self, "_language_transition_active", False):
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_SKIP",
                    reason="language-transition",
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        if not getattr(self, "_window_focused", True):
            # Geometry churn around focus transitions must not rebuild or reroll
            # Featured while the window is inactive. Replay it once on focus-in.
            self._featured_resize_deferred = True
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_SKIP",
                    reason="unfocused",
                    snapshot=featured_debug_snapshot(self),
                )
            return False
        self._featured_resize_deferred = False

        geometry_changed = bool(
            getattr(self, "_featured_geometry_changed_pending", False)
        )
        self._featured_geometry_changed_pending = False
        if geometry_changed:
            # New geometry gets a fresh measurement; the geometry reconcile
            # scheduled by the next populate re-clamps if it still overflows.
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_GEOMETRY_CHANGED_CLEAR_OVERRIDE",
                    previous_override=getattr(
                        self, "_featured_row_budget_override", None
                    ),
                    previous_overflow_pending=getattr(
                        self, "_featured_overflow_pending", None
                    ),
                    previous_shave_state=getattr(
                        self, "_featured_last_shave_state", None
                    ),
                    snapshot=featured_debug_snapshot(self),
                )
            self._featured_row_budget_override = None
            self._featured_overflow_pending = None
            self._featured_last_shave_state = None

        if not (
            self.should_start_random_timer
            and self.all_scripts
            and self.main_stack.get_visible_child_name() == "categories"
        ):
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_SKIP",
                    reason="preconditions",
                    should_start_timer=self.should_start_random_timer,
                    has_scripts=bool(self.all_scripts),
                    visible_page=self.main_stack.get_visible_child_name(),
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        # A background catalog publication may land while the main menu is already
        # transitioning in. If it happened before this menu visit, _flush scheduled
        # a forced rebuild for the transition end; keep the prepared revealer hidden
        # until then. If it landed during the visit, simply reveal the existing
        # cards and leave the rotation timer stopped until the next visit.
        catalog_pending = getattr(
            self, "_catalog_featured_refresh_pending", False
        )
        if catalog_pending and getattr(
            self, "_catalog_featured_force_refresh", False
        ):
            self._featured_waiting_for_allocation = False
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_SKIP",
                    reason="catalog-featured-force-refresh-pending",
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        # A language change made on another view leaves Featured pending; the
        # menu return is the moment its cards can be rebuilt with real geometry.
        if getattr(self, "_language_featured_refresh_pending", False):
            self._language_featured_refresh_pending = False
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_LANGUAGE_REFRESH",
                    snapshot=featured_debug_snapshot(self),
                )
            self._refresh_random_scripts_display(force=True)
            self._restart_random_scripts_refresh_timer()
        else:
            if debug:
                log_featured_debug(
                    "APPLY_RESIZE_REFRESH",
                    geometry_changed=geometry_changed,
                    snapshot=featured_debug_snapshot(self),
                )
            self._refresh_random_scripts_display(force=False)

        # A navigation return is complete only after a fresh allocation has been
        # observed. Start the periodic rotation from this settled state rather than
        # from the stale geometry that may still exist immediately after switching
        # Gtk.Stack children.
        if getattr(self, "_featured_waiting_for_allocation", False):
            self._featured_waiting_for_allocation = False
            if not catalog_pending:
                if debug:
                    log_featured_debug(
                        "APPLY_RESIZE_START_TIMER",
                        reason="navigation-return-settled",
                        snapshot=featured_debug_snapshot(self),
                    )
                self._restart_random_scripts_refresh_timer()

        if debug:
            log_featured_debug(
                "APPLY_RESIZE_EXIT",
                geometry_changed=geometry_changed,
                snapshot=featured_debug_snapshot(self),
            )
        return False

    def _on_featured_card_key_press(self, widget, event):
        """Keep keyboard activation available on Featured cards."""
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            self._activate_item(widget, event)
            return True

        if event.keyval == Gdk.KEY_Escape:
            # Escape only resets the Featured selection; when nothing is
            # selected the window-level handler owns the usual Back logic.
            if getattr(self, "_featured_selected_card", None) is not None:
                self._clear_featured_selection()
                return True
            return False

        key_map = {
            Gdk.KEY_Left: "left",
            Gdk.KEY_Right: "right",
            Gdk.KEY_Up: "up",
            Gdk.KEY_Down: "down",
        }
        direction = key_map.get(event.keyval)
        if direction is None:
            return False
        return self._featured_navigate_from(widget, direction)

    # Featured keyboard navigation. Featured cells live in plain containers
    # (a main-menu Gtk.Grid, or an app page's FlowBox row plus lower Grid),
    # so they are driven through the same selection/focus contract GTK gives
    # FlowBoxes: arrows move the highlight, Enter/Space activate, Escape
    # clears. Large cards occupy 1x2 spans and are navigated as whole cells.

    def _featured_card_widget(self, container):
        """Return the native card widget behind a container child, or None."""
        widget = container
        if isinstance(widget, Gtk.FlowBoxChild):
            widget = widget.get_child()
        return widget if getattr(widget, "info", None) is not None else None

    def _featured_card_entries(self):
        """Return (card, col0, row0, col1, row1) spans for the visible Featured."""
        entries = []
        visible = self.main_stack.get_visible_child_name()
        if not self.all_scripts:
            return entries
        if visible == "app_page":
            page = self.main_stack.get_child_by_name("app_page")
            if page is None:
                return entries
            flow_row_count = 1
            flowbox = getattr(page, "_featured_fill_flowbox", None)
            if flowbox is not None:
                index = 0
                for flow_child in flowbox.get_children():
                    card = self._featured_card_widget(flow_child)
                    if card is None:
                        continue
                    entries.append((card, index, 0, index, 0))
                    index += 1
                if index:
                    flow_row_count = index
            grid = getattr(page, "_featured_fill_grid", None)
            if grid is not None:
                # The lower Grid belongs to the row(s) after the FlowBox row.
                entries.extend(
                    self._featured_grid_entries(grid, flow_row_count)
                )
        elif (
            visible == "categories"
            and self.current_category_info is None
            and self.random_scripts_flowbox is not None
        ):
            entries.extend(
                self._featured_grid_entries(self.random_scripts_flowbox, 0)
            )
        return entries

    def _featured_grid_entries(self, grid, row_offset):
        """Spans of the directly attached cards in a Featured Gtk.Grid."""
        entries = []
        for child in grid.get_children():
            card = self._featured_card_widget(child)
            if card is None:
                continue
            try:
                left = grid.child_get_property(child, "left-attach")
                top = grid.child_get_property(child, "top-attach")
                width = grid.child_get_property(child, "width")
                height = grid.child_get_property(child, "height")
            except (AttributeError, TypeError, ValueError):
                continue
            col0 = int(left)
            row0 = int(top) + row_offset
            entries.append((
                card, col0, row0,
                col0 + int(width) - 1,
                row0 + int(height) - 1,
            ))
        return entries

    def _featured_neighbor_in_direction(self, entries, origin, direction):
        """Find the single span adjacent to `origin` along one direction."""
        _widget, c0, r0, c1, r1 = origin
        best = None
        for entry in entries:
            widget, ec0, er0, ec1, er1 = entry
            if widget is origin[0]:
                continue
            if direction == "left":
                if ec1 >= c0 or er1 < r0 or er0 > r1:
                    continue
                if best is None or ec1 > best[3]:
                    best = entry
            elif direction == "right":
                if ec0 <= c1 or er1 < r0 or er0 > r1:
                    continue
                if best is None or ec0 < best[1]:
                    best = entry
            elif direction == "up":
                if er1 >= r0 or ec1 < c0 or ec0 > c1:
                    continue
                if best is None or er1 > best[3]:
                    best = entry
            elif direction == "down":
                if er0 <= r1 or ec1 < c0 or ec0 > c1:
                    continue
                if best is None or er0 < best[2]:
                    best = entry
        return best

    def _featured_navigate_from(self, widget, direction):
        """Move the Featured selection one cell along a direction."""
        if widget is None or not widget.get_visible():
            return False
        entries = self._featured_card_entries()
        origin = next(
            (entry for entry in entries if entry[0] is widget), None
        )
        if origin is None:
            return False
        target = self._featured_neighbor_in_direction(
            entries, origin, direction
        )
        if target is None:
            return False
        target_widget = target[0]
        self._set_featured_selected_card(target_widget)
        if target_widget is not widget:
            target_widget.grab_focus()
        return True

    def _on_featured_card_focus_in(self, widget, _event):
        """Tab focus highlights the card with the same selection indicator."""
        if getattr(widget, "info", None) is not None:
            self._set_featured_selected_card(widget)
        return False

    def _on_featured_card_focus_out(self, widget, _event):
        """Drop the Featured highlight once focus leaves Featured.

        The validation is deferred one idle pass: focus-out on the card
        fires before the receiving widget's focus-in, so checking after
        the move settled distinguishes navigation into another section
        from card-to-card movement inside Featured.
        """
        GLib.idle_add(self._validate_featured_selection_focus)
        return False

    def _validate_featured_selection_focus(self):
        try:
            if getattr(self, "_featured_selected_card", None) is None:
                return False
            entries = self._featured_card_entries()
            cards = {entry[0] for entry in entries}
            if not cards:
                # The section itself is gone (view navigation or rebuild).
                self._clear_featured_selection()
                return False
            focus = self.get_focus()
            if focus is None or focus is self._featured_selected_card:
                # The window lost activation, or focus is mid-transfer.
                return False
            if not self._focus_within_featured_card(focus, cards):
                self._clear_featured_selection()
        except (AttributeError, RuntimeError):
            # The page went away mid-transition; nothing left to hold.
            self._clear_featured_selection()
        return False

    @staticmethod
    def _focus_within_featured_card(widget, cards):
        """Whether a widget (or its parent chain) belongs to a Featured card."""
        node = widget
        while node is not None:
            if node in cards:
                return True
            try:
                node = node.get_parent()
            except (AttributeError, RuntimeError):
                node = None
        return False

    def _clear_featured_selection(self):
        card = getattr(self, "_featured_selected_card", None)
        self._featured_selected_card = None
        if card is None:
            return
        surface = getattr(card, "card_surface", None) or card
        try:
            surface.get_style_context().remove_class("script-item-selected")
        except (AttributeError, RuntimeError):
            pass

    def _set_featured_selected_card(self, card):
        if card is getattr(self, "_featured_selected_card", None):
            return
        self._clear_featured_selection()
        self._featured_selected_card = card
        surface = getattr(card, "card_surface", None) or card
        try:
            surface.get_style_context().add_class("script-item-selected")
        except (AttributeError, RuntimeError):
            pass

    def _bind_featured_card(self, widget, script_info=None, *, large=False):
        """One owner for the full Featured card interaction contract."""
        widget._featured_grid_large = bool(large)
        tooltip = (script_info or {}).get("description", "") or None
        widget.set_tooltip_text(tooltip)
        widget.set_can_focus(True)
        widget.connect("key-press-event", self._on_featured_card_key_press)
        widget.add_events(
            Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        widget.connect("enter-notify-event", self._on_featured_card_enter)
        widget.connect("leave-notify-event", self._on_featured_card_leave)
        widget.connect("focus-in-event", self._on_featured_card_focus_in)
        widget.connect("focus-out-event", self._on_featured_card_focus_out)
        return widget

    def _on_featured_card_enter(self, _widget, _event):
        """Pause Featured rotation while the pointer is over a card."""
        debug = featured_debug_enabled()
        if debug:
            log_featured_debug(
                "CARD_ENTER",
                had_refresh_timer=bool(self.random_scripts_refresh_timer),
                had_swap_timer=bool(getattr(self, "_featured_swap_timer", None)),
                swap_required_by_layout=bool(
                    getattr(self, "_featured_swap_required_by_layout", False)
                ),
                snapshot=featured_debug_snapshot(self),
            )
        self._featured_hovered = True

        if self.random_scripts_refresh_timer:
            GLib.source_remove(self.random_scripts_refresh_timer)
            self.random_scripts_refresh_timer = None

        # If the periodic timeout fired just before the pointer entered, cancel
        # that cosmetic replacement and keep the cards the user is reading. A
        # resize-driven swap is different: it is required to make the cards match
        # the newly available rows/columns, and maximizing/restoring the window can
        # itself generate enter events during GTK reallocation. Never cancel those.
        if (
            getattr(self, "_featured_swap_timer", None)
            and not getattr(self, "_featured_swap_required_by_layout", False)
        ):
            GLib.source_remove(self._featured_swap_timer)
            self._featured_swap_timer = None
            self._featured_swap_required_by_layout = False
            self.random_scripts_flowbox.set_opacity(1.0)
            if debug:
                log_featured_debug(
                    "CARD_ENTER_CANCELLED_SWAP",
                    snapshot=featured_debug_snapshot(self),
                )

        return False

    def _on_featured_card_leave(self, _widget, _event):
        """Resume Featured rotation with a fresh interval after hover ends."""
        debug = featured_debug_enabled()
        self._featured_hovered = False
        if debug:
            log_featured_debug(
                "CARD_LEAVE",
                snapshot=featured_debug_snapshot(self),
            )

        if (
            self.should_start_random_timer
            and self.all_scripts
            and self.current_category_info is None
            and self.main_stack.get_visible_child_name() == "categories"
            and not getattr(self, "_featured_waiting_for_allocation", False)
            and getattr(self, "_window_focused", True)
        ):
            self._restart_random_scripts_refresh_timer()
        elif debug:
            log_featured_debug(
                "CARD_LEAVE_NO_RESTART",
                should_start_timer=self.should_start_random_timer,
                has_scripts=bool(self.all_scripts),
                visible_page=self.main_stack.get_visible_child_name(),
                waiting_for_allocation=bool(
                    getattr(self, "_featured_waiting_for_allocation", False)
                ),
                focused=getattr(self, "_window_focused", True),
                snapshot=featured_debug_snapshot(self),
            )

        return False

    def _get_featured_refresh_seconds(self):
        """Scale Featured rotation from 8s at <=10 cards to 15s at >=25 cards."""
        count = self._calculate_random_scripts_count()

        if count <= self.FEATURED_REFRESH_MIN_ITEMS:
            return self.FEATURED_REFRESH_MIN_SECONDS

        if count >= self.FEATURED_REFRESH_MAX_ITEMS:
            return self.FEATURED_REFRESH_MAX_SECONDS

        item_span = (
            self.FEATURED_REFRESH_MAX_ITEMS
            - self.FEATURED_REFRESH_MIN_ITEMS
        )
        time_span = (
            self.FEATURED_REFRESH_MAX_SECONDS
            - self.FEATURED_REFRESH_MIN_SECONDS
        )
        progress = (
            count - self.FEATURED_REFRESH_MIN_ITEMS
        ) / item_span

        return round(
            self.FEATURED_REFRESH_MIN_SECONDS
            + progress * time_span
        )

    def _periodic_random_scripts_refresh(self):
        """Rotate Featured once, then schedule the next dynamic interval."""
        debug = featured_debug_enabled()
        self.random_scripts_refresh_timer = None
        if debug:
            log_featured_debug(
                "PERIODIC_TIMER_FIRED",
                snapshot=featured_debug_snapshot(self),
            )
        # Focus loss drops the one-shot; focus-in arms a fresh interval.
        if not getattr(self, "_window_focused", True):
            if debug:
                log_featured_debug(
                    "PERIODIC_TIMER_SKIP",
                    reason="unfocused",
                    snapshot=featured_debug_snapshot(self),
                )
            return False
        if (
            getattr(self, "_language_transition_active", False)
            or getattr(self, "_utility_sidebar_content_paused", False)
        ):
            # Re-arm instead of dropping the beat: this timeout is one-shot, so
            # returning here without rescheduling killed rerolls for the rest
            # of the session whenever a rotation landed mid-transition or while
            # the utility sidebar held content generation paused. Restarting is
            # a no-op while the sidebar is paused and resumes on close.
            if debug:
                log_featured_debug(
                    "PERIODIC_TIMER_RESCHEDULE",
                    reason="language-or-sidebar-paused",
                    language_transition=bool(
                        getattr(self, "_language_transition_active", False)
                    ),
                    sidebar_paused=bool(
                        getattr(self, "_utility_sidebar_content_paused", False)
                    ),
                    snapshot=featured_debug_snapshot(self),
                )
            self._restart_random_scripts_refresh_timer()
            return False
        if debug:
            log_featured_debug(
                "PERIODIC_TIMER_ROTATE",
                snapshot=featured_debug_snapshot(self),
            )
        self._refresh_random_scripts_display(force=True)

        if (
            self.should_start_random_timer
            and self.all_scripts
            and self.current_category_info is None
            and self.main_stack.get_visible_child_name() == "categories"
            and not getattr(self, "_featured_hovered", False)
            and not getattr(self, "_featured_waiting_for_allocation", False)
        ):
            self._restart_random_scripts_refresh_timer()
        elif debug:
            log_featured_debug(
                "PERIODIC_TIMER_NO_RESTART",
                should_start_timer=self.should_start_random_timer,
                has_scripts=bool(self.all_scripts),
                visible_page=self.main_stack.get_visible_child_name(),
                hovered=bool(getattr(self, "_featured_hovered", False)),
                waiting_for_allocation=bool(
                    getattr(self, "_featured_waiting_for_allocation", False)
                ),
                snapshot=featured_debug_snapshot(self),
            )

        # This timeout is intentionally one-shot. Recreating it after every
        # rotation lets the interval follow the current Featured item count.
        return False

    def _pause_random_scripts_refresh_timer(self):
        """Cancel rotation only; leave cards, swaps and resize callbacks alone."""
        if self.random_scripts_refresh_timer:
            GLib.source_remove(self.random_scripts_refresh_timer)
            self.random_scripts_refresh_timer = None
            if featured_debug_enabled():
                log_featured_debug(
                    "TIMER_PAUSED",
                    snapshot=featured_debug_snapshot(self),
                )

    def _restart_random_scripts_refresh_timer(self):
        """Restart Featured rotation using the interval for the current card count."""
        debug = featured_debug_enabled()
        if self.random_scripts_refresh_timer:
            GLib.source_remove(self.random_scripts_refresh_timer)
            self.random_scripts_refresh_timer = None

        if getattr(self, "_utility_sidebar_content_paused", False):
            if debug:
                log_featured_debug(
                    "TIMER_RESTART_SKIP",
                    reason="utility-sidebar-paused",
                )
            return

        # An unfocused window owns the pause; focus-in restarts the rotation.
        if not getattr(self, "_window_focused", True):
            if debug:
                log_featured_debug(
                    "TIMER_RESTART_SKIP",
                    reason="unfocused",
                    snapshot=featured_debug_snapshot(self),
                )
            return

        # Hover owns the pause. The leave handler will start a completely fresh
        # interval, giving the user the full reading time after moving away.
        if getattr(self, "_featured_hovered", False):
            if debug:
                log_featured_debug(
                    "TIMER_RESTART_SKIP",
                    reason="hovered",
                    snapshot=featured_debug_snapshot(self),
                )
            return

        refresh_seconds = self._get_featured_refresh_seconds()

        self.random_scripts_refresh_timer = GLib.timeout_add_seconds(
            refresh_seconds,
            self._periodic_random_scripts_refresh,
        )
        if debug:
            log_featured_debug(
                "TIMER_RESTARTED",
                refresh_seconds=refresh_seconds,
                snapshot=featured_debug_snapshot(self),
            )

    def _deferred_start_random_scripts_refresh_timer(self):
        """Populate Featured on initial startup once usable geometry exists."""
        debug = featured_debug_enabled()
        if debug:
            log_featured_debug(
                "DEFERRED_START_ENTER",
                snapshot=featured_debug_snapshot(self),
            )
        if getattr(self, "_language_transition_active", False):
            if debug:
                log_featured_debug(
                    "DEFERRED_START_SKIP",
                    reason="language-transition",
                    snapshot=featured_debug_snapshot(self),
                )
            return False
        if not self.featured_scripts_container or not self.all_scripts:
            if debug:
                log_featured_debug(
                    "DEFERRED_START_SKIP",
                    reason="no-container-or-scripts",
                    has_container=bool(self.featured_scripts_container),
                    has_scripts=bool(self.all_scripts),
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        if self.main_stack.get_visible_child_name() != "categories":
            if debug:
                log_featured_debug(
                    "DEFERRED_START_SKIP",
                    reason="not-categories",
                    visible_page=self.main_stack.get_visible_child_name(),
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        # This path is for initial startup/data publication only. Navigation back to
        # the main menu is handled by _prepare_random_scripts_display(), which waits
        # for a fresh size-allocate signal before measuring anything.
        if getattr(self, "_featured_waiting_for_allocation", False):
            if debug:
                log_featured_debug(
                    "DEFERRED_START_SKIP",
                    reason="waiting-for-allocation",
                    snapshot=featured_debug_snapshot(self),
                )
            return False

        view_alloc = (
            self.categories_view.get_allocated_width(),
            self.categories_view.get_allocated_height(),
        )
        menu_alloc = (
            self.categories_flowbox.get_allocated_width(),
            self.categories_flowbox.get_allocated_height(),
        )
        if view_alloc[1] <= 1 or menu_alloc[1] <= 1:
            if debug:
                log_featured_debug(
                    "DEFERRED_START_RESCHEDULE",
                    reason="unallocated",
                    view_alloc=view_alloc,
                    menu_alloc=menu_alloc,
                    delay_ms=self.FEATURED_RESIZE_DEBOUNCE_MS,
                    snapshot=featured_debug_snapshot(self),
                )
            GLib.timeout_add(
                self.FEATURED_RESIZE_DEBOUNCE_MS,
                self._deferred_start_random_scripts_refresh_timer,
            )
            return False

        has_existing_cards = bool(self.random_scripts_flowbox.get_children())
        if debug:
            log_featured_debug(
                "DEFERRED_START_REFRESH",
                view_alloc=view_alloc,
                menu_alloc=menu_alloc,
                has_existing_cards=has_existing_cards,
                snapshot=featured_debug_snapshot(self),
            )
        self._refresh_random_scripts_display(force=not has_existing_cards)
        self._restart_random_scripts_refresh_timer()
        return False

    def _prepare_random_scripts_display(self):
        """Resume Featured after navigation using the next real GTK allocation."""
        debug = featured_debug_enabled()
        self.should_start_random_timer = True
        if debug:
            log_featured_debug(
                "PREPARE_DISPLAY",
                has_scripts=bool(self.all_scripts),
                snapshot=featured_debug_snapshot(self),
            )

        if not self.all_scripts:
            self.featured_scripts_revealer.set_reveal_child(False)
            return

        # Keep the previous cards alive, but do not reveal or recalculate them yet.
        # Gtk.Stack can briefly expose stale allocation values immediately after the
        # visible child changes. The next size-allocate callback is the first safe
        # point at which to calculate rows/columns for the returned main menu.
        self._featured_waiting_for_allocation = True
        self.random_scripts_flowbox.set_opacity(1.0)
        self.featured_scripts_revealer.set_reveal_child(False)

        # Ensure GTK schedules a fresh allocation even when the window itself did
        # not change size while the category view was hidden in the stack.
        self.categories_view.queue_resize()
        self.categories_flowbox.queue_resize()

    def _stop_random_scripts_refresh_timer(self):
        """Stop featured-script refresh, resize and animation callbacks."""
        if self.random_scripts_refresh_timer:
            GLib.source_remove(self.random_scripts_refresh_timer)
            self.random_scripts_refresh_timer = None

        if getattr(self, "_featured_resize_timer", None):
            GLib.source_remove(self._featured_resize_timer)
            self._featured_resize_timer = None

        if getattr(self, "_featured_swap_timer", None):
            GLib.source_remove(self._featured_swap_timer)
            self._featured_swap_timer = None
        self._featured_swap_required_by_layout = False
