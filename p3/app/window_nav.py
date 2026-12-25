import logging
import threading

from .gtk_common import Gtk, GLib
from .window_items import ItemWidgetFactory
from .window_search import SearchCtl
from .featured_scripts import FeaturedCtl
from .local_scripts import LocalScriptsCtl
from .updater.update_dialog import scripts_blocked_by_version
from . import (
    adult_content,
    app_page,
    appstream_parser,
    category_slider,
    gtk_dialogs,
    nix_extensions,
    nix_hardware,
    nix_metadata,
    nix_queue,
    nix_services,
    repo_parser,
    term_view,
    skills_view,
    get_icon_path,
    header,
    gui_rs,
    search_filters,
)

logger = logging.getLogger(__name__)

class NavCtl:
    def _set_header_actions_sensitive(self, sensitive):
        """Lock/unlock header actions that can change the active application view."""
        for widget_name in (
            "menu_button",
            "installed_features_button",
            "appstream_queue_button",
        ):
            widget = getattr(self, widget_name, None)
            if widget is not None:
                widget.set_sensitive(bool(sensitive))

    @staticmethod
    def _category_view_key(category_info):
        """Return a stable key for a parser-backed category view."""
        if not category_info:
            return None
        path = category_info.get("path")
        if not path:
            return None
        import os
        return path if "://" in path else os.path.abspath(path)

    def _create_category_prefetch(self, category_info):
        """Resolve a category's items and Available/Installed split off GTK.

        Category clicks and Back reconstruction used to call
        _category_items_for_display()/Rust catalog materialization on the GTK
        main loop (and _category_has_installed_items() even before the slide
        started). Building the exact same lists on a worker lets the page appear
        and animate immediately; the flowboxes consume the finished snapshot as
        soon as it lands. Synthetic lazy sources keep their existing dedicated
        paths.
        """
        if not isinstance(category_info, dict):
            return None
        if any(category_info.get(flag) for flag in (
            "is_aur_category",
            "is_homebrew_category",
            "is_nix_category",
        )):
            return None
        cache = (
            self._active_category_cache()
            if hasattr(self, "_active_category_cache")
            else getattr(self, "category_cache", None)
        )
        if category_info.get("is_linuxtoys_specials") and not (
            cache is not None and getattr(cache, "is_populated", False)
        ):
            # Specials waits for the recursive cache through its readiness timer.
            return None

        state = {
            "event": threading.Event(),
            "items": None,
            "available": None,
            "installed": None,
            "has_installed": False,
            "error": None,
            "views": [],
            "visibility_published": False,
            "category_cache": cache,
            "script_cache": getattr(self, "script_cache", None),
            "category_info": category_info,
        }

        def worker():
            try:
                items = self._category_items_for_display(
                    category_info, category_cache=cache
                )
                state["items"] = items
                state["available"] = items
                state["installed"] = []
                checklist = category_info.get("display_mode", "menu") == "checklist"
                is_other = bool(category_info.get("is_other_packages_category"))
                if (
                    not checklist
                    and not is_other
                    and not category_info.get("is_native_category")
                ):
                    available, installed = self._partition_category_items(
                        category_info,
                        items,
                        script_cache=state["script_cache"],
                    )
                    state["available"] = available
                    state["installed"] = installed
                    state["has_installed"] = bool(installed)
            except Exception as error:
                state["error"] = error
                if state["items"] is None:
                    state["items"] = []
                try:
                    state["has_installed"] = bool(
                        self._category_has_installed_items(category_info)
                    )
                except Exception:
                    state["has_installed"] = False
            finally:
                state["event"].set()

        threading.Thread(
            target=worker, daemon=True, name="linuxtoys-category-resolve"
        ).start()
        return state

    def _publish_category_prefetch_visibility(self, prefetch, category_info):
        """Show/hide a category's Available/Installed switcher from prefetched data."""
        if prefetch is None or prefetch.get("visibility_published"):
            return
        prefetch["visibility_published"] = True
        views = list(prefetch.get("views", ()))
        prefetch["views"] = []
        has_installed = bool(prefetch.get("has_installed"))
        for view in views:
            try:
                if view.get_parent() is self.main_stack:
                    self._update_category_tabs_visibility(
                        view, category_info, has_installed=has_installed
                    )
            except Exception:
                logger.debug(
                    "Could not publish category tab visibility",
                    exc_info=True,
                )

    def _retain_current_category_view(self):
        """Keep the current category view alive for zero-rebuild Back navigation."""
        key = self._category_view_key(self.current_category_info)
        if not key or not getattr(self, "scripts_view", None):
            return

        cache = getattr(self, "_category_view_cache", None)
        if cache is None:
            cache = {}
            self._category_view_cache = cache

        previous = cache.get(key)
        previous_view = (previous or {}).get("view")
        if (
            previous_view is not None
            and previous_view is not self.scripts_view
            and previous_view.get_parent() is self.main_stack
        ):
            gui_rs.stack_remove_child(self.main_stack, previous_view, destroy=True)

        cache[key] = {
            "view": self.scripts_view,
            "flowbox": self.scripts_flowbox,
        }

    def _pop_retained_category_view(self, category_info):
        """Take a retained parent view out of the cache as it becomes current again."""
        key = self._category_view_key(category_info)
        if not key:
            return None
        cache = getattr(self, "_category_view_cache", None)
        if not cache:
            return None
        return cache.pop(key, None)

    def _discard_retained_category_views(self):
        """Remove hidden retained views after parser/UI data becomes stale."""
        self._prune_retained_category_views(set())

    def _prune_retained_category_views(self, keep_keys):
        """Destroy retained views whose category is no longer in Back history.

        Sidebar navigation replaces navigation_stack with the destination's
        ancestor chain, and direct main-menu navigation starts a new chain.
        Without pruning, old retained pages stayed attached to the hidden stack
        and accumulated their full card and image trees for the session.
        """
        cache = getattr(self, "_category_view_cache", None)
        if cache is None:
            self._category_view_cache = {}
            return

        keep_keys = set(keep_keys or ())
        current_view = getattr(self, "scripts_view", None)
        for key, retained in tuple(cache.items()):
            if key in keep_keys:
                continue
            cache.pop(key, None)
            view = (retained or {}).get("view")
            if view is None or view is current_view:
                continue
            if view.get_parent() is self.main_stack:
                gui_rs.stack_remove_child(
                    self.main_stack, view, destroy=True
                )

    def _forget_retained_view(self, view):
        """Drop any cache entry that still points at a view being destroyed."""
        cache = getattr(self, "_category_view_cache", None)
        if not cache or view is None:
            return
        for key, retained in tuple(cache.items()):
            if retained.get("view") is view:
                cache.pop(key, None)

    @staticmethod
    def _category_view_initial_population_ready(view):
        """Return True once the hidden category has its first viewport materialized."""
        flowboxes = []
        available = getattr(view, "_linuxtoys_available_flowbox", None)
        installed = getattr(view, "_linuxtoys_installed_flowbox", None)
        if available is not None:
            flowboxes.append(available)
        if installed is not None:
            flowboxes.append(installed)

        # Checklist pages expose only the primary flowbox through the retained entry,
        # so callers may attach it explicitly for the readiness check.
        primary = getattr(view, "_linuxtoys_primary_flowbox", None)
        if primary is not None and primary not in flowboxes:
            flowboxes.append(primary)

        if not flowboxes:
            return True

        for flowbox in flowboxes:
            state = getattr(flowbox, "_linuxtoys_lazy_state", None)
            if state is None or not state.get("initial_complete", False):
                return False
        return True

    def _prewarm_retained_navigation_views(self, generation):
        """Rebuild hidden Back targets for the final settled window geometry.

        The old retained widgets stay authoritative until each replacement has
        materialized its initial viewport. If Back wins the race, its normal
        retained/fallback path remains unchanged and the prewarm is discarded.
        """
        if generation != getattr(self, "_navigation_prewarm_generation", 0):
            return False

        cache = getattr(self, "_category_view_cache", None) or {}
        history = list(getattr(self, "navigation_stack", ()) or ())
        if not history or not cache:
            return False

        jobs = []
        seen = set()
        # Warm nearest Back targets first.
        for category_info in reversed(history):
            key = self._category_view_key(category_info)
            if not key or key in seen:
                continue
            seen.add(key)
            retained = cache.get(key)
            if retained is not None:
                jobs.append((key, category_info, retained))

        def discard_candidate(view):
            if view is not None and view.get_parent() is self.main_stack:
                gui_rs.stack_remove_child(self.main_stack, view, destroy=True)

        def start_next_job():
            if generation != getattr(self, "_navigation_prewarm_generation", 0):
                return False
            if not jobs:
                return False

            key, category_info, old_retained = jobs.pop(0)

            # Back may already have consumed/replaced this entry.
            current_entry = (getattr(self, "_category_view_cache", None) or {}).get(key)
            if current_entry is not old_retained:
                if jobs:
                    GLib.idle_add(start_next_job, priority=GLib.PRIORITY_LOW)
                return False

            self.view_counter += 1
            view_name = f"scripts_prewarm_{generation}_{self.view_counter}"
            prefetch = self._create_category_prefetch(category_info)
            fresh_view, fresh_flowbox = self._create_category_browser_view(
                category_info, view_name, prefetch=prefetch
            )
            fresh_view._linuxtoys_primary_flowbox = fresh_flowbox

            # Force the hidden page through the settled Stack allocation before its
            # lazy loader estimates viewport capacity.
            allocation = self.main_stack.get_allocation()
            if allocation.width > 1 and allocation.height > 1:
                fresh_view.size_allocate(allocation)

            self._load_scripts_into_flowbox(
                fresh_flowbox,
                category_info,
                defer_initial=False,
                animate_initial=False,
                prefetch=prefetch,
            )
            installed_flowbox = getattr(
                fresh_view, "_linuxtoys_installed_flowbox", None
            )
            if installed_flowbox is not None:
                self._load_scripts_into_flowbox(
                    installed_flowbox,
                    category_info,
                    defer_initial=False,
                    animate_initial=False,
                    prefetch=prefetch,
                )

            def publish_when_ready():
                if generation != getattr(self, "_navigation_prewarm_generation", 0):
                    discard_candidate(fresh_view)
                    return False

                live_cache = getattr(self, "_category_view_cache", None) or {}
                # Back/navigation/source refresh won the race: preserve its normal
                # behavior and throw away this speculative replacement.
                if live_cache.get(key) is not old_retained:
                    discard_candidate(fresh_view)
                    return False

                if not self._category_view_initial_population_ready(fresh_view):
                    return True

                gui_rs.flush_category_watermarks(fresh_view)
                live_cache[key] = {
                    "view": fresh_view,
                    "flowbox": fresh_flowbox,
                }

                old_view = old_retained.get("view")
                if (
                    old_view is not None
                    and old_view is not getattr(self, "scripts_view", None)
                    and old_view.get_parent() is self.main_stack
                ):
                    gui_rs.stack_remove_child(
                        self.main_stack, old_view, destroy=True
                    )

                if jobs:
                    GLib.idle_add(start_next_job, priority=GLib.PRIORITY_LOW)
                return False

            GLib.timeout_add(
                25, publish_when_ready, priority=GLib.PRIORITY_LOW
            )
            return False

        GLib.idle_add(start_next_job, priority=GLib.PRIORITY_LOW)
        return False

    def _refresh_category_tab_translations(self, view):
        """Re-translate a category browser's Available/Installed footer tabs.

        Tab labels are GtkStack page titles captured at build time; the
        StackSwitcher buttons bind their labels to those titles, so updating
        the two page titles re-translates the footer in place. Views without
        a tab stack (checklist mode, plain scrolled views) are ignored.
        """
        if view is None:
            return
        top_tabs = getattr(view, "_linuxtoys_nix_top_tabs", None)
        if top_tabs is not None:
            for name, key, fallback in (
                ("packages", "nix_tab_packages", "Packages"),
                ("services", "nix_tab_services", "Services"),
                ("hardware", "nix_tab_hardware", "Hardware"),
            ):
                child = top_tabs.get_child_by_name(name)
                if child is not None:
                    top_tabs.child_set_property(
                        child, "title", self.translations.get(key, fallback)
                    )
            for inner in getattr(view, "_linuxtoys_nix_views", {}).values():
                self._refresh_category_tab_translations(inner)
            return
        tabs = getattr(view, "_linuxtoys_category_tabs", None)
        if tabs is None:
            return
        for name, key, fallback in (
            ("available", "category_available", "Available"),
            ("installed", "app_page_installed", "Installed"),
        ):
            child = tabs.get_child_by_name(name)
            if child is not None:
                tabs.child_set_property(
                    child, "title", self.translations.get(key, fallback)
                )

    def _reload_category_view_cards(self, view, defer_initial=True, prefetch=False):
        """Reload a category browser's card lists with current state.

        Used when a hidden category view needs its cards refreshed (the
        language transaction flags the Back origin, and the visible browser
        when its warm parse has landed). defer_initial matches
        _open_category_browser's visible-destination population; the
        hidden-phase swap passes False so cards land before the reveal.
        prefetch=True resolves the new generation off GTK (used when a
        background sync/catalog refresh defers the visible reload).
        """
        if view is None or self.current_category_info is None:
            return
        inner_views = getattr(view, "_linuxtoys_nix_views", None)
        if inner_views:
            for inner in inner_views.values():
                self._reload_category_view_cards(
                    inner, defer_initial, prefetch=prefetch
                )
            return
        prefetch_state = None
        if prefetch:
            prefetch_state = self._create_category_prefetch(
                self.current_category_info
            )
            view._linuxtoys_category_prefetch = prefetch_state
        else:
            # A synchronous reload invalidates any older prefetched snapshot;
            # visibility/slider refreshes must not reuse its item list.
            view._linuxtoys_category_prefetch = None
        available_flowbox = getattr(view, "_linuxtoys_available_flowbox", None)
        if available_flowbox is None and self.scripts_view is view:
            available_flowbox = getattr(self, "scripts_flowbox", None)
        installed_flowbox = getattr(view, "_linuxtoys_installed_flowbox", None)
        if available_flowbox is not None:
            self._load_scripts_into_flowbox(
                available_flowbox,
                self.current_category_info,
                defer_initial=defer_initial,
                animate_initial=False,
                prefetch=prefetch_state,
            )
        if installed_flowbox is not None:
            self._load_scripts_into_flowbox(
                installed_flowbox,
                self.current_category_info,
                defer_initial=defer_initial,
                animate_initial=False,
                prefetch=prefetch_state,
            )
        self._refresh_category_slider(
            view,
            getattr(view, "_linuxtoys_category_info", None)
            or self.current_category_info,
            prefetch=prefetch_state,
        )

    def _slider_item_is_installed(self, item_info):
        """Return True when a slider item is already installed."""
        return (
            self._get_appstream_install_state(item_info) == "installed"
            or bool(self._is_script_removable(item_info))
        )

    def _category_slider_enabled(self):
        """Return whether category slider decks are allowed by the preference."""
        return bool(getattr(self, "big_cards_enabled", False))

    def _remove_category_slider(self, view):
        """Tear down a category page's slider deck and stop its timers."""
        if view is None:
            return None
        existing = getattr(view, "_linuxtoys_category_slider", None)
        if existing is not None:
            if existing.get_parent() is view:
                view.remove(existing)
            existing.destroy()
        view._linuxtoys_category_slider = None
        view._linuxtoys_category_slider_items = ()
        return None

    def _apply_category_slider_preference(self):
        """Reconcile active and cached decks with the big-cards preference."""
        if not self._category_slider_enabled():
            for view in self.main_stack.get_children():
                self._remove_category_slider(view)
            return None
        visible = self.main_stack.get_visible_child()
        category_info = getattr(visible, "_linuxtoys_category_info", None)
        if category_info and category_slider.supports_category_slider(category_info):
            self._refresh_category_slider(visible, category_info)
        return None

    def _populate_category_slider(self, view, category_info=None, items=None):
        """Refresh a category page's responsive slider deck in place."""
        if view is None:
            return None
        if not self._category_slider_enabled():
            return self._remove_category_slider(view)
        category_info = (
            category_info
            or getattr(view, "_linuxtoys_category_info", None)
            or self.current_category_info
        )
        if not category_slider.supports_category_slider(category_info):
            return getattr(view, "_linuxtoys_category_slider", None)

        if items is None:
            items = self._category_items_for_display(category_info)
        try:
            chosen = category_slider.select_slider_items(
                items,
                self._slider_item_is_installed,
                limit=category_slider.max_slider_selection_limit(),
            )
        except Exception as exc:
            logger.warning(
                "Category slider selection failed for %s: %s",
                category_info.get("path"),
                exc,
            )
            chosen = []

        existing = getattr(view, "_linuxtoys_category_slider", None)
        stored_ids = getattr(view, "_linuxtoys_category_slider_items", ())
        if not chosen:
            return self._remove_category_slider(view)

        chosen_ids = tuple(
            category_slider.slider_item_identity(item) for item in chosen
        )
        if existing is not None and stored_ids == chosen_ids:
            self._refresh_card_tree_states(existing)
            return existing

        if existing is None:
            existing = category_slider.CategorySliderDeck(
                self.translations,
                lambda item: self.create_category_slider_card(
                    item, category_slider.SLIDER_CARD_HEIGHT
                ),
            )
            view.pack_start(existing, False, False, 0)
            content_view = getattr(view, "_linuxtoys_category_content", None)
            if content_view is not None:
                view.reorder_child(existing, 1)
            view._linuxtoys_category_slider = existing
            existing.set_items(chosen)
            existing.show_all()
        else:
            existing.set_items(chosen)
            existing.show_all()

        view._linuxtoys_category_slider_items = chosen_ids
        return existing

    def _refresh_category_slider(self, view=None, category_info=None, prefetch=None):
        """Refresh the category slider deck after install-state changes."""
        view = view or getattr(self, "scripts_view", None)
        if view is None:
            return None
        category_info = (
            category_info
            or getattr(view, "_linuxtoys_category_info", None)
            or self.current_category_info
        )
        if not self._category_slider_enabled():
            return self._remove_category_slider(view)
        if not category_slider.supports_category_slider(category_info):
            return getattr(view, "_linuxtoys_category_slider", None)
        items = None
        prefetch = prefetch or getattr(view, "_linuxtoys_category_prefetch", None)
        if (
            prefetch is not None
            and prefetch.get("event") is not None
            and prefetch["event"].is_set()
            and prefetch.get("error") is None
        ):
            items = prefetch.get("items")
        if items is None:
            return self._populate_category_slider(view, category_info)
        return self._populate_category_slider(view, category_info, items=items)

    def _schedule_category_slider(self, view, category_info, prefetch=None):
        """Populate the category slider deck after the page transition."""
        if view is None:
            return
        if not self._category_slider_enabled():
            self._remove_category_slider(view)
            return
        if not category_slider.supports_category_slider(category_info):
            return
        generation = getattr(view, "_linuxtoys_slider_generation", 0) + 1
        view._linuxtoys_slider_generation = generation
        try:
            transition_delay = max(
                1, int(self.main_stack.get_transition_duration() or 0)
            )
        except Exception:
            transition_delay = 1

        def populate_after_transition():
            if getattr(view, "_linuxtoys_slider_generation", None) != generation:
                return False
            if (
                prefetch is not None
                and prefetch.get("event") is not None
                and not prefetch["event"].is_set()
            ):
                # Never block the main loop waiting for the background resolver.
                GLib.timeout_add(
                    10, populate_after_transition, priority=GLib.PRIORITY_LOW
                )
                return False
            items = None
            if (
                prefetch is not None
                and prefetch.get("error") is None
                and prefetch.get("items") is not None
            ):
                items = prefetch.get("items")
            self._populate_category_slider(
                view,
                getattr(view, "_linuxtoys_category_info", None) or category_info,
                items=items,
            )
            return False

        GLib.timeout_add(
            transition_delay, populate_after_transition, priority=GLib.PRIORITY_LOW
        )

    def _create_category_browser_view(self, category_info, view_name, prefetch=None):
        """Create one complete animated category page: header plus browser content."""
        available_flowbox = self.create_flowbox()
        content_name = f"{view_name}__content"

        # Let the existing Rust helpers build the browser content exactly as before,
        # then reparent that content into a Python-owned page together with the
        # category header. The wrapper, not the inner browser, becomes the Stack
        # child so Gtk.Stack animates the header and cards as one surface.
        if category_info.get("display_mode", "menu") == "checklist":
            content_view = gui_rs.stack_add_scrolled_flowbox(
                self.main_stack, available_flowbox, content_name
            )
        else:
            available_flowbox._linuxtoys_category_tab = "available"
            installed_flowbox = self.create_flowbox()
            installed_flowbox._linuxtoys_category_tab = "installed"

            content_view = gui_rs.stack_add_category_browser(
                self.main_stack,
                available_flowbox,
                installed_flowbox,
                content_name,
                available_label=self.translations.get("category_available", "Available"),
                installed_label=self.translations.get("app_page_installed", "Installed"),
            )

            if prefetch is not None:
                # Visibility depends on the full category item split, which is
                # resolved off GTK. Start hidden to avoid a wrong-tab flash.
                switcher = getattr(content_view, "_linuxtoys_category_switcher", None)
                tabs = getattr(content_view, "_linuxtoys_category_tabs", None)
                if switcher is not None:
                    switcher.hide()
                    switcher.set_no_show_all(True)
                if tabs is not None:
                    tabs.set_visible_child_name("available")
            else:
                self._update_category_tabs_visibility(content_view, category_info)

        # Detach without destroying: the content is immediately reparented below.
        self.main_stack.remove(content_view)

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        category_header = header.create_header(self.translations, category_info)
        page.pack_start(category_header, False, False, 8)
        page.pack_start(content_view, True, True, 0)

        page._linuxtoys_category_header = category_header
        page._linuxtoys_category_content = content_view
        page._linuxtoys_category_info = category_info
        page._linuxtoys_category_prefetch = prefetch
        if prefetch is not None:
            prefetch.setdefault("views", []).append(page)

        # Preserve the browser attributes consumed elsewhere through scripts_view.
        for attr in (
            "_linuxtoys_available_flowbox",
            "_linuxtoys_installed_flowbox",
            "_linuxtoys_category_switcher",
            "_linuxtoys_category_tabs",
        ):
            if hasattr(content_view, attr):
                setattr(page, attr, getattr(content_view, attr))

        gui_rs.stack_attach_child(
            self.main_stack, page, view_name, make_visible=False
        )
        page.show_all()
        return page, available_flowbox

    def _update_embedded_category_header(self, view, category_info):
        """Refresh a retained category page's in-stack header in place."""
        if view is None or category_info is None:
            return False

        old_header = getattr(view, "_linuxtoys_category_header", None)
        content_view = getattr(view, "_linuxtoys_category_content", None)
        if old_header is None or content_view is None:
            return False

        if old_header.get_parent() is view:
            view.remove(old_header)
        old_header.destroy()

        new_header = header.create_header(self.translations, category_info)
        view.pack_start(new_header, False, False, 8)
        view.reorder_child(new_header, 0)
        view._linuxtoys_category_header = new_header
        view._linuxtoys_category_info = category_info
        new_header.show_all()
        return True

    def on_category_clicked(self, widget, event):
        """Handles category click, subcategory click, or root script click."""
        # Check if reboot is required before proceeding
        if self.reboot_required:
            if not self._show_reboot_warning_dialog():
                return

        info = widget.info

        # Check if this is the "Create New Script" option
        if info.get("is_create_script"):
            self._handle_create_new_script()
            return

        # If this is a root script (shown as a category), execute it directly
        if info.get("is_script"):
            if info.get("is_repo_entry") and info.get("has_app_page"):
                self.open_app_page(info)
            else:
                # Preserve the existing root-script execution behavior.
                self.open_term_view([info], removable_script_info=info, auto_run=True)
        else:
            # This is a category or subcategory - navigate to show its contents.
            self._open_category_browser(info)

    def _open_category_browser(self, info, *, _skip_adult_warning=False):
        """Navigate into a category/subcategory with a fresh browser page.

        Shared by main-menu cards and sidebar rows so both entry points build
        and attach the destination before it becomes visible.
        """
        if (
            adult_content.is_adult_category_info(info)
        ):
            if not adult_content.is_adult_content_enabled():
                self.show_categories_view()
                return
            if (
                not _skip_adult_warning
                and not adult_content.is_adult_warning_acknowledged(info)
            ):
                self._show_adult_content_warning(info)
                return

        # Keep the fully-built parent view alive so Back can return to it
        # immediately without reparsing or rebuilding its cards.
        self._retain_current_category_view()

        # Resolve the destination's items (including AppStream materialization)
        # off GTK so the click only builds an empty page and starts its slide.
        prefetch = self._create_category_prefetch(info)

        # Create a new view for the subcategory to enable proper animation
        self.view_counter += 1
        new_view_name = f"scripts_{self.view_counter}"

        # Rust owns the repetitive GTK container lifecycle for category
        # levels. Python retains the configured FlowBox because card loading,
        # callbacks and navigation policy remain here.
        new_scrolled_view, new_flowbox = self._create_category_browser_view(
            info, new_view_name, prefetch=prefetch
        )

        # The empty destination is attached and shown before the transition.
        # Card construction remains deferred so the initial layout cannot
        # stall the slide animation on larger categories.

        self.main_stack.set_transition_type(
            Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
        )

        self.scripts_flowbox = new_flowbox
        self.scripts_view = new_scrolled_view
        self.show_scripts_view(info)

        self._load_scripts_into_flowbox(
            new_flowbox,
            info,
            defer_initial=True,
            prefetch=prefetch,
        )
        installed_flowbox = getattr(
            new_scrolled_view, "_linuxtoys_installed_flowbox", None
        )
        if installed_flowbox is not None:
            self._load_scripts_into_flowbox(
                installed_flowbox,
                info,
                defer_initial=True,
                prefetch=prefetch,
            )

        self._schedule_category_slider(new_scrolled_view, info, prefetch=prefetch)

    def _show_adult_content_warning(self, info):
        """Replace the active page with a full-window 18+ category warning."""
        existing = self.main_stack.get_child_by_name("adult_content_warning")
        if existing is not None:
            gui_rs.stack_remove_child(self.main_stack, existing, destroy=True)

        # Remember the exact origin; category navigation state stays untouched.
        self._adult_warning_prev = {
            "child": self.main_stack.get_visible_child(),
            "title": self.header_bar.props.title,
            "header_visible": self.header_widget.get_visible(),
            "footer_revealed": self.reveal.get_reveal_child(),
            "back_visible": self.back_button.get_visible(),
        }
        self._adult_warning_info = info

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        page.set_halign(Gtk.Align.CENTER)
        page.set_valign(Gtk.Align.CENTER)
        page.set_margin_start(48)
        page.set_margin_end(48)
        page.set_margin_top(64)
        page.set_margin_bottom(64)

        icon = Gtk.Image.new_from_icon_name(
            "dialog-warning-symbolic", Gtk.IconSize.DIALOG
        )
        icon.set_pixel_size(64)
        page.pack_start(icon, False, False, 0)

        title = Gtk.Label()
        title.set_markup(
            '<b><span size="x-large">{}</span></b>'.format(
                GLib.markup_escape_text(
                    str(
                        self.translations.get(
                            "adult_content_warning_title",
                            "Adult Content Warning",
                        )
                    )
                )
            )
        )
        title.set_line_wrap(True)
        title.set_justify(Gtk.Justification.CENTER)
        page.pack_start(title, False, False, 0)

        message = Gtk.Label(
            label=self.translations.get(
                "adult_content_warning_message",
                "The following category contains applications intended for "
                "adults only (18+). It may include sexually explicit material "
                "or other mature content. Viewer discretion is advised.",
            )
        )
        message.set_line_wrap(True)
        message.set_max_width_chars(72)
        message.set_justify(Gtk.Justification.CENTER)
        page.pack_start(message, False, False, 0)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        buttons.set_halign(Gtk.Align.CENTER)
        back_button = Gtk.Button(
            label=self.translations.get(
                "adult_content_warning_back", "Go Back"
            )
        )
        back_button.connect(
            "clicked", lambda *_args: self._dismiss_adult_content_warning(True)
        )
        continue_button = Gtk.Button(
            label=self.translations.get(
                "adult_content_warning_continue", "Continue"
            )
        )
        continue_button.get_style_context().add_class("suggested-action")
        continue_button.connect(
            "clicked",
            lambda *_args: self._continue_from_adult_content_warning(info),
        )
        buttons.pack_start(back_button, False, False, 0)
        buttons.pack_start(continue_button, False, False, 0)
        page.pack_start(buttons, False, False, 12)

        gui_rs.stack_attach_child(
            self.main_stack,
            page,
            "adult_content_warning",
            make_visible=False,
        )
        page.show_all()

        self.header_widget.hide()
        self.reveal.set_reveal_child(False)
        self.back_button.show()
        self.header_bar.props.title = f"LinuxToys: {info.get('name', 'Adult')}"
        self.main_stack.set_visible_child_name("adult_content_warning")

    def _dismiss_adult_content_warning(self, restore=True):
        """Destroy the warning page and optionally restore its origin view."""
        child = self.main_stack.get_child_by_name("adult_content_warning")
        if child is not None:
            gui_rs.stack_remove_child(self.main_stack, child, destroy=True)

        prev = getattr(self, "_adult_warning_prev", None)
        self._adult_warning_prev = None
        self._adult_warning_info = None
        if not restore:
            return

        previous_child = prev.get("child") if prev else None
        if (
            previous_child is None
            or previous_child.get_parent() is not self.main_stack
        ):
            self.show_categories_view()
            return

        if self.current_category_info and getattr(
            previous_child, "_linuxtoys_category_info", None
        ):
            self._update_header(self.current_category_info)

        self.main_stack.set_transition_type(
            Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
        )
        self.main_stack.set_visible_child(previous_child)
        self.header_bar.props.title = prev.get("title") or "LinuxToys"
        if prev.get("header_visible"):
            self.header_widget.show()
        else:
            self.header_widget.hide()
        self.reveal.set_reveal_child(bool(prev.get("footer_revealed")))
        if prev.get("back_visible"):
            self.back_button.show()
        else:
            self.back_button.hide()

    def _continue_from_adult_content_warning(self, info):
        """Acknowledge the warning and resume the intercepted navigation."""
        adult_content.acknowledge_adult_warning(info)
        self._dismiss_adult_content_warning(restore=False)
        self._open_category_browser(info, _skip_adult_warning=True)

    def on_adult_content_preference_changed(self):
        """Refresh browsing surfaces after the About dialog flips 18+ access."""
        enabled = adult_content.is_adult_content_enabled()
        if not enabled and self.main_stack.get_visible_child_name() == "adult_content_warning":
            self._dismiss_adult_content_warning(restore=False)

        app_page_child = self.main_stack.get_child_by_name("app_page")
        if (
            not enabled
            and app_page_child is not None
            and adult_content.is_adult_app(
                getattr(app_page_child, "script_info", None)
            )
        ):
            gui_rs.stack_remove_child(self.main_stack, app_page_child, destroy=True)
            self._app_page_prev = None
            self.show_categories_view()
            return

        self._discard_retained_category_views()

        # Root Featured cards can include adult entries: recalculate eligibility
        # before any view rebuild below regenerates them.
        invalidate = getattr(self, "_invalidate_featured_eligibility_cache", None)
        if callable(invalidate):
            invalidate()

        if getattr(self, "_sidebar_box", None) is not None:
            refresh_sidebar = getattr(self, "_refresh_sidebar_rows", None)
            if callable(refresh_sidebar):
                refresh_sidebar()

        current_info = getattr(self, "current_category_info", None)
        adult_hidden_now = bool(
            current_info
            and adult_content.is_adult_category_info(current_info)
            and not adult_content.is_adult_content_enabled()
        )
        if adult_hidden_now:
            navigation_stack = getattr(self, "navigation_stack", None)
            if navigation_stack is not None and hasattr(navigation_stack, "clear"):
                navigation_stack.clear()
            self.show_categories_view()
        elif self.main_stack.get_visible_child_name() == "categories":
            self.show_categories_view()
        elif current_info and getattr(self, "scripts_view", None) is not None:
            reload_cards = getattr(self, "_reload_category_view_cards", None)
            if callable(reload_cards):
                reload_cards(self.scripts_view)
            else:
                # Last-resort rebuild that keeps navigation_stack and the
                # current category intact.
                old_view = self.scripts_view
                self.view_counter += 1
                prefetch = self._create_category_prefetch(current_info)
                view, flowbox = self._create_category_browser_view(
                    current_info,
                    f"scripts_{self.view_counter}",
                    prefetch=prefetch,
                )
                self.scripts_view = view
                self.scripts_flowbox = flowbox
                self.main_stack.set_visible_child(view)
                self._load_scripts_into_flowbox(
                    flowbox,
                    current_info,
                    defer_initial=True,
                    prefetch=prefetch,
                )
                self._schedule_category_slider(view, current_info, prefetch=prefetch)
                gui_rs.stack_remove_child(
                    self.main_stack, old_view, destroy=True
                )

        if getattr(self, "search_active", False):
            search_entry = getattr(self, "search_entry", None)
            if search_entry is not None:
                try:
                    search_entry.emit("changed")
                except Exception:
                    logger.debug(
                        "Could not refresh search after adult-content change",
                        exc_info=True,
                    )

    def open_app_page(self, info, preserve_previous=False):
        """Open a repository entry's optional details page without altering checklist state."""
        # A row from the standalone Nix Packages browser only knows its Nix
        # source. Resolve the merged AppStream entry so the page can offer the
        # other sources too, with the Nix source still selected by default.
        info = appstream_parser.nix_entry_with_source_options(info)
        info = appstream_parser.native_entry_with_source_options(info)
        if nix_metadata.entry_has_nix(info):
            info = nix_metadata.enrich(info)
        old_page = self.main_stack.get_child_by_name("app_page")
        visible_child = self.main_stack.get_visible_child()
        chaining_from_app_page = old_page is not None and visible_child is old_page

        # Capture the origin before touching the current app page. When Featured
        # opens another app page, keep the origin of the whole chain (search,
        # category, or root) instead of replacing it with whatever Gtk.Stack makes
        # visible after the old app page is removed.
        if not preserve_previous and not chaining_from_app_page:
            self._app_page_prev = {
                "child": visible_child,
                "header_visible": self.header_widget.get_visible(),
                "title": self.header_bar.props.title,
                "footer_revealed": self.reveal.get_reveal_child(),
                "back_visible": self.back_button.get_visible(),
            }

        if old_page is not None:
            gui_rs.stack_remove_child(self.main_stack, old_page, destroy=True)

        page = app_page.AppPageView(
            info,
            self,
            self.translations,
            on_install_callback=self._install_from_app_page,
        )
        gui_rs.stack_attach_child(
            self.main_stack, page, "app_page", make_visible=False
        )

        # Category headers are part of their Stack child, so no external-header
        # timing workaround is needed. App pages intentionally use no outer header.
        self.header_widget.hide()
        self.reveal.set_reveal_child(False)
        self.back_button.show()
        display_name = adult_content.display_name(info.get("name", "App"), info)
        self.header_bar.props.title = f"LinuxToys: {display_name}"
        self.main_stack.set_visible_child_name("app_page")
        if info.get("appstream_source") == "nix":
            self._request_nix_app_metadata(page, info)
            self._request_nix_extensions(page, info)

    def _request_nix_extensions(self, page, info):
        """Refresh Nix extension discovery in the background for an app page."""
        if not isinstance(info, dict) or info.get("appstream_source") != "nix":
            return
        if not isinstance(page.script_info, dict) or page.script_info.get(
            "appstream_source"
        ) != "nix":
            return
        if not nix_extensions.enabled() and not nix_hardware.enabled():
            return
        if getattr(self, "_nix_extensions_refresh_running", False):
            return
        self._nix_extensions_refresh_running = True

        def worker():
            before = {}
            after = {}
            service_before = {}
            service_after = {}
            hardware_before = {}
            hardware_after = {}
            try:
                before = nix_extensions.cached_capabilities()
                nix_extensions.load_or_refresh()
                after = nix_extensions.cached_capabilities()
            except Exception as error:  # Never break the app page over plugins.
                logger.warning("Nix extension discovery failed: %s", error)
            try:
                service_before = nix_services.cached_services()
                nix_services.load_or_refresh()
                service_after = nix_services.cached_services()
            except Exception as error:  # Never break the app page over services.
                logger.warning("Nix service discovery failed: %s", error)
            try:
                hardware_before = nix_hardware.cached_hardware()
                nix_hardware.load_or_refresh()
                hardware_after = nix_hardware.cached_hardware()
            except Exception as error:  # Never break the app page over hardware.
                logger.warning("Nix hardware discovery failed: %s", error)
            GLib.idle_add(
                self._finish_nix_extensions_request,
                (bool(after) and after != before)
                or service_after != service_before
                or hardware_after != hardware_before,
            )

        threading.Thread(
            target=worker, daemon=True, name="linuxtoys-nix-extensions"
        ).start()

    def _finish_nix_extensions_request(self, needs_sync):
        self._nix_extensions_refresh_running = False
        if not needs_sync:
            return False
        current = self.main_stack.get_child_by_name("app_page")
        if current is None:
            return False
        if not isinstance(current.script_info, dict) or current.script_info.get(
            "appstream_source"
        ) != "nix":
            return False
        sync = getattr(current, "_sync_extensions_tabs", None)
        if callable(sync):
            sync()
        return False

    def _request_nix_app_metadata(self, page, info):
        """Fetch one Nix package's detail metadata in the background."""
        if not isinstance(info, dict) or info.get("appstream_source") != "nix":
            return
        if info.get("nix_hardware"):
            return
        if not isinstance(page.script_info, dict) or page.script_info.get(
            "appstream_source"
        ) != "nix":
            return
        if self.main_stack.get_child_by_name("app_page") is not page:
            return
        if not nix_metadata.has_api_metadata(info):
            return
        if not nix_metadata.detail_needs_refresh(info):
            return
        attr = nix_metadata.nix_attr(info)
        if not attr:
            return
        key = (attr, nix_metadata.api_language())
        pending = getattr(self, "_nix_detail_requests", None)
        if pending is None:
            pending = set()
            self._nix_detail_requests = pending
        if key in pending:
            return
        pending.add(key)

        def worker():
            enriched = None
            try:
                enriched = nix_metadata.fetch_detail(info)
            except Exception as error:  # Never break the app page over metadata.
                logger.warning("Nix metadata request failed: %s", error)
            GLib.idle_add(
                self._apply_nix_app_metadata, page, info, enriched, key
            )

        threading.Thread(
            target=worker, daemon=True, name="linuxtoys-nix-metadata"
        ).start()

    def _apply_nix_app_metadata(self, page, original, enriched, key):
        pending = getattr(self, "_nix_detail_requests", None)
        if pending is not None:
            pending.discard(key)
        if not enriched:
            return False
        current = self.main_stack.get_child_by_name("app_page")
        if current is None:
            return False
        if current.script_info.get("appstream_source") != "nix":
            return False
        if nix_metadata.nix_attr(current.script_info) != nix_metadata.nix_attr(original):
            return False

        enriched_current = nix_metadata.enrich(current.script_info)
        if enriched_current == current.script_info:
            return False

        selected = getattr(current, "_selected_install_info", {}) or {}
        selected_key = (
            current._source_key(selected)
            if isinstance(selected, dict) and hasattr(current, "_source_key")
            else ""
        )
        self.open_app_page(enriched_current, preserve_previous=True)
        new_page = self.main_stack.get_child_by_name("app_page")
        if new_page is not None and selected_key:
            for option in new_page.script_info.get("source_options") or ():
                if (
                    isinstance(option, dict)
                    and new_page._source_key(option) == selected_key
                ):
                    new_page._on_source_selected(None, option)
                    break
        return False

    def close_app_page_for_install(self):
        """Remove the app page immediately before entering the terminal flow."""
        # The app page already remembers the exact GTK child it was opened from.
        # Preserve that state for the terminal so Back can return to the same
        # already-built menu/category instead of reconstructing it.
        self._term_prev_override = getattr(self, "_app_page_prev", None)

        child = self.main_stack.get_child_by_name("app_page")
        if child is not None:
            gui_rs.stack_remove_child(self.main_stack, child, destroy=True)
        self._app_page_prev = None

    def open_term_view(self, infos, removable_script_info=None, auto_run=True, on_finished=None):
        # Check if any script has auto_run flag set in its info dict
        if not auto_run and infos:
            auto_run = any(script.get("auto_run", False) for script in infos)

        # Repository entries arrive from several activation paths with their
        # ``repo://`` virtual path; materialize every queued entry so the
        # terminal runner only ever sees file-backed script paths.
        resolved_infos, failed_names = repo_parser.materialize_queue_infos(infos)
        if failed_names:
            gtk_dialogs.run_message_dialog(
                self,
                title=self.translations.get(
                    "repo_prepare_error_title", "Could Not Prepare Repository Entry"
                ),
                secondary_text=self.translations.get(
                    "repo_prepare_error_message",
                    "The following repository features could not be prepared "
                    "for installation:\n\n{names}",
                ).format(names="\n".join(f"• {name}" for name in failed_names)),
                message_type=Gtk.MessageType.ERROR,
                buttons=[("OK", Gtk.ButtonsType.OK)],
                default_response=Gtk.ResponseType.OK,
            )
            return

        infos = resolved_infos

        # Refuse to open a run entirely when LinuxToys is too far behind the
        # newest release: script runs (including auto-runs launched from menu
        # actions and links) are blocked until the app is updated. Self-update
        # runs and AppStream-only transactions stay allowed.
        if scripts_blocked_by_version(
            self,
            self.translations,
            infos=infos,
            removable_script_info=removable_script_info,
        ):
            return

        run_box = term_view.TermRunScripts(
            infos, self, self.translations, removable_script_info=removable_script_info, auto_run=auto_run,
            on_finished=on_finished,
        )

        # Header-menu actions can mutate global UI/application state in ways that
        # are unsafe or confusing while the terminal workflow owns navigation.
        self._set_header_actions_sensitive(False)

        # Defensive restore for any non-standard path that destroys the terminal
        # widget without going through on_back_button_clicked().
        run_box.connect(
            "destroy",
            lambda *_args: self._set_header_actions_sensitive(True),
        )

        # Keep the exact previous view alive, just like app-page/category
        # navigation does. App-page installs provide an override pointing to the
        # page's own parent because the app page itself is destroyed before the
        # terminal is opened.
        prev = getattr(self, "_term_prev_override", None)
        self._term_prev_override = None
        if prev is None:
            prev = {
                "child": self.main_stack.get_visible_child(),
                "header_visible": self.header_widget.get_visible(),
                "title": self.header_bar.props.title,
                "footer_revealed": self.reveal.get_reveal_child(),
            }
        else:
            prev = dict(prev)

        prev.update(
            {
                "scripts_view": self.scripts_view,
                "scripts_flowbox": self.scripts_flowbox,
                "category_info": self.current_category_info,
            }
        )
        prev.setdefault("back_visible", self.back_button.get_visible())
        self._term_prev = prev

        self.header_widget.hide()
        self.reveal.set_reveal_child(False)
        self.check_buttons.clear()
        self.back_button.show()

        child = self.main_stack.get_child_by_name("running_scripts")
        if child is not None:
            gui_rs.stack_remove_child(self.main_stack, child, destroy=True)

        gui_rs.stack_attach_child(
            self.main_stack, run_box, "running_scripts", make_visible=True
        )
        return run_box

    def open_skills_seeker_view(self):
        self.search_entry.set_text("")
        self._search_entry_prev_placeholder = self.search_entry.get_placeholder_text()
        self.search_entry.set_placeholder_text(
            self.translations.get("skills_search_placeholder", "Search skills...")
        )
        self._clear_search_results()
        self.header_widget.hide()
        self.reveal.set_reveal_child(False)
        self.check_buttons.clear()
        self.back_button.show()

        prev = {
            "scripts_view": self.scripts_view,
            "scripts_flowbox": self.scripts_flowbox,
            "category_info": self.current_category_info,
        }
        self._skills_prev = prev

        skills_view_widget = skills_view.SkillsSeekerView(
            self.translations, on_install_callback=self._install_skill_from_seeker
        )

        child = self.main_stack.get_child_by_name("skills_seeker")
        if child is not None:
            gui_rs.stack_remove_child(self.main_stack, child, destroy=True)
        gui_rs.stack_attach_child(
            self.main_stack, skills_view_widget, "skills_seeker", make_visible=False
        )

        if self.current_category_info and not self.search_active:
            self.navigation_stack.append(self.current_category_info)

        self.scripts_view = skills_view_widget
        self.scripts_flowbox = skills_view_widget.get_flowbox()

        self.header_bar.props.title = self.translations.get(
            "notranslate", "LinuxToys: Skills Seeker"
        )

        icon_path = get_icon_path("skill.svg")
        self._set_window_icon_from_file(icon_path)

        skills_view_widget.show_all()
        self.header_widget.hide()
        self.main_stack.set_visible_child_name("skills_seeker")

    @staticmethod
    def _terminal_prev_without_empty_queue(
        prev, queue_child, queue_origin, queue_empty
    ):
        """Skip a queue view that became empty while the terminal was open.

        Returning to an empty queue leaves the user on a dead-end screen. When
        the terminal was opened from the queue and the queue has drained to
        no records, use the view that opened the queue as the Back target.
        Returns ``(prev, stale_queue_child)`` so the caller can retire the
        empty queue child after the transition.
        """
        if (
            not queue_empty
            or prev is None
            or queue_child is None
            or prev.get("child") is not queue_child
        ):
            return prev, None
        if not queue_origin or queue_origin.get("child") is None:
            return prev, None
        merged = dict(prev)
        merged.update(queue_origin)
        return merged, queue_child

    def on_back_button_clicked(self, widget):
        """Handles the back button click."""

        if self.main_stack.get_visible_child_name() == "adult_content_warning":
            self._dismiss_adult_content_warning(restore=True)
            return

        if self.main_stack.get_visible_child_name() in ("package_view", "package_loading"):
            # A local package view always returns to the exact view that opened it.
            # Cold-start package activation records Categories as that origin.
            self.close_package_view()
            return

        if getattr(self, "_utility_sidebar_is_open", lambda: False)():
            self._close_utility_sidebar_with_search()
            return

        # Header utility views preserve the exact view they were opened from.
        utility_name = self.main_stack.get_visible_child_name()
        if utility_name in ("installed_features", "appstream_queue"):
            attr = (
                "_installed_features_prev"
                if utility_name == "installed_features"
                else "_appstream_queue_prev"
            )
            prev = getattr(self, attr, None)
            child = self.main_stack.get_child_by_name(utility_name)
            if utility_name == "installed_features":
                self._end_installed_features_search()
            if prev and prev.get("child") is not None:
                self.main_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
                self.main_stack.set_visible_child(prev["child"])
                self.header_bar.props.title = prev.get("title") or "LinuxToys"
                if prev.get("header_visible"):
                    self.header_widget.show()
                else:
                    self.header_widget.hide()
                self.reveal.set_reveal_child(bool(prev.get("footer_revealed")))
                if prev.get("back_visible"):
                    self.back_button.show()
                else:
                    self.back_button.hide()
            else:
                self.show_categories_view()

            if utility_name == "installed_features":
                self._sync_search_placeholder()
            setattr(self, attr, None)
            if child is not None:
                gui_rs.stack_remove_child_after_transition(
                    self.main_stack, child, destroy=True
                )
            return

        if self.main_stack.get_visible_child_name() == "app_page":
            child = self.main_stack.get_child_by_name("app_page")
            prev = getattr(self, "_app_page_prev", None)

            # App pages remember the exact view from which the app-page chain
            # started. This includes generated search results, category views and
            # the main menu. Opening another app from an app page's Featured
            # section replaces the page but leaves that root origin intact.
            if prev and prev.get("child") is not None:
                self.main_stack.set_transition_type(
                    Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
                )
                self.main_stack.set_visible_child(prev["child"])
                self.header_bar.props.title = prev.get("title") or "LinuxToys"

                if prev.get("header_visible"):
                    self.header_widget.show()
                else:
                    self.header_widget.hide()
                self.reveal.set_reveal_child(bool(prev.get("footer_revealed")))

                if prev.get("back_visible"):
                    self.back_button.show()
                else:
                    self.back_button.hide()

                if self.current_category_info and self._is_local_scripts_category(
                    self.current_category_info
                ):
                    self._enable_drag_and_drop()
                else:
                    self._disable_drag_and_drop()

                # The language transaction flagged this origin's cards while the
                # view was hidden. Reload now that it is visible and has a real
                # allocation, mirroring how _open_category_browser populates a
                # destination after starting its transition.
                if getattr(
                    prev["child"], "_linuxtoys_language_cards_pending", False
                ):
                    prev["child"]._linuxtoys_language_cards_pending = False
                    self._reload_category_view_cards(prev["child"])
            elif self.current_category_info and self.scripts_view is not None:
                # Defensive fallback for app pages created before origin state was
                # captured or for callers that deliberately omit it.
                self.main_stack.set_transition_type(
                    Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
                )
                self.main_stack.set_visible_child(self.scripts_view)
                self.header_widget.show()
                self._update_header(self.current_category_info)
                category_name = self.current_category_info.get("name", "Unknown")
                self.header_bar.props.title = f"LinuxToys: {category_name}"
                self.back_button.show()

                if self._is_local_scripts_category(self.current_category_info):
                    self._enable_drag_and_drop()
                else:
                    self._disable_drag_and_drop()

                if (
                    self.current_category_info.get("display_mode", "menu")
                    == "checklist"
                ):
                    self.reveal.set_reveal_child(len(self.check_buttons) >= 2)
                else:
                    self.reveal.set_reveal_child(False)
            else:
                self.show_categories_view()

            self._app_page_prev = None

            # Keep the departing app page alive for the reverse stack transition.
            if child is not None:
                gui_rs.stack_remove_child_after_transition(
                    self.main_stack, child, destroy=True
                )
            return

        # Handle leaving the terminal before normal search navigation.
        if self.main_stack.get_visible_child_name() == "running_scripts":
            # Package transactions explicitly lock navigation because interrupting a
            # native package manager can leave the system package database inconsistent.
            if getattr(self, "_runner_navigation_locked", False):
                return

            child = self.main_stack.get_child_by_name("running_scripts")

            # This branch returns before the generic running-script check below,
            # so cancellation must be confirmed here before destroying the VTE view.
            if self._script_running:
                if not self._show_cancel_script_warning_dialog():
                    return

                # Send Ctrl+C to the foreground process before removing the terminal.
                # Destroying the VTE alone is not a reliable cancellation mechanism.
                if child is not None and hasattr(child, "terminal"):
                    try:
                        child.terminal.feed_child(b"\x03")
                    except (TypeError, AttributeError):
                        pass

                self._script_running = False

            returning_to_search = self.search_active
            search_query = self.search_entry.get_text().strip()
            prev = getattr(self, "_term_prev", None)

            # Applying the Nix queue clears its records while the terminal is
            # open. Back must then return to the view that opened the queue,
            # not to the now-empty queue screen.
            queue_child = self.main_stack.get_child_by_name("appstream_queue")
            queue_empty = False
            if prev and queue_child is not None and prev.get("child") is queue_child:
                try:
                    queue_empty = (
                        not self._appstream_runner.snapshot()
                        and not nix_queue.snapshot()
                    )
                except Exception:
                    queue_empty = False
            prev, stale_queue_child = self._terminal_prev_without_empty_queue(
                prev,
                queue_child,
                getattr(self, "_appstream_queue_prev", None),
                queue_empty,
            )
            if stale_queue_child is not None:
                self._appstream_queue_prev = None

            transition_delay = max(
                1, int(self.main_stack.get_transition_duration())
            )

            # Installation/removal may have changed removable state. Cards keep a
            # hidden removal control permanently, so this is now an in-place state
            # update rather than a category/FlowBox rebuild.
            self._refresh_removable_scripts()

            def cleanup_terminal_view():
                # Search refresh paths still decide *when* cleanup starts; Rust owns
                # the actual Stack detach/destroy operation.
                if child is not None:
                    gui_rs.stack_remove_child(
                        self.main_stack, child, destroy=True
                    )
                if stale_queue_child is not None:
                    gui_rs.stack_remove_child(
                        self.main_stack, stale_queue_child, destroy=True
                    )
                return False

            # Search results are generated views whose removable buttons also need
            # refreshing, so preserve their existing dedicated refresh path. Keep
            # the terminal child attached until that transition has completed too.
            if returning_to_search and search_query:
                self.search_results = self.search_engine.search(
                    search_query,
                    filters=search_filters.filters_for_scope(
                        self.search_filters, self._search_filter_scope()
                    ),
                )
                self._display_search_results()
                GLib.timeout_add(transition_delay, cleanup_terminal_view)
                self._term_prev = None
                return

            if prev and prev.get("child") is not None:
                self.scripts_view = prev.get("scripts_view", self.scripts_view)
                self.scripts_flowbox = prev.get("scripts_flowbox", self.scripts_flowbox)
                self.current_category_info = prev.get("category_info")

                self.main_stack.set_transition_type(
                    Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
                )
                self.main_stack.set_visible_child(prev["child"])
                self.header_bar.props.title = prev.get("title") or "LinuxToys"
                if hasattr(prev["child"], "refresh"):
                    prev["child"].refresh()

                if prev.get("header_visible"):
                    self.header_widget.show()
                else:
                    self.header_widget.hide()
                self.reveal.set_reveal_child(bool(prev.get("footer_revealed")))

                if prev.get("back_visible"):
                    self.back_button.show()
                else:
                    self.back_button.hide()

                if self.current_category_info and self._is_local_scripts_category(
                    self.current_category_info
                ):
                    self._enable_drag_and_drop()
                else:
                    self._disable_drag_and_drop()

                # Installation/removal may have changed which scripts are eligible
                # for Featured. Returning to the root must therefore recalculate the
                # set immediately instead of waiting for the next periodic rotation.
                if self.current_category_info is None:
                    self._prepare_random_scripts_display()

                GLib.timeout_add(transition_delay, cleanup_terminal_view)
                self._term_prev = None
                return

            # Defensive fallback for older/invalid state. This should only be
            # reached if the original child disappeared while the terminal was open.
            self._term_prev = None
            if self.current_category_info:
                self.header_widget.show()
                self._update_header(self.current_category_info)
                self.main_stack.set_visible_child(self.scripts_view)
                self.back_button.show()
            else:
                self.show_categories_view()
            GLib.timeout_add(transition_delay, cleanup_terminal_view)
            return

        # This now applies only when Back is pressed directly from search results.
        if self.search_active:
            self.search_entry.set_text("")
            self._clear_search_results()
            return

        # Check if we're in skills seeker view
        if self.main_stack.get_visible_child_name() == "skills_seeker":
            if self._search_timer_id:
                GLib.source_remove(self._search_timer_id)
                self._search_timer_id = None
            prev = getattr(self, "_skills_prev", None)
            if prev:
                self.scripts_view = prev["scripts_view"]
                self.scripts_flowbox = prev["scripts_flowbox"]
                self.current_category_info = prev["category_info"]

            prev_placeholder = getattr(self, "_search_entry_prev_placeholder", None)
            if prev_placeholder:
                self.search_entry.set_placeholder_text(prev_placeholder)
                self._search_entry_prev_placeholder = None

            child = self.main_stack.get_child_by_name("skills_seeker")
            if child is not None:
                gui_rs.stack_remove_child(
                    self.main_stack, child, destroy=True
                )

            self.header_widget.show()
            self._update_header(self.current_category_info)
            if self.current_category_info:
                self.header_bar.props.title = (
                    f"LinuxToys: {self.current_category_info.get('name', 'LinuxToys')}"
                )
                self.main_stack.set_visible_child(self.scripts_view)
                self.back_button.show()
                if self._is_local_scripts_category(self.current_category_info):
                    self._enable_drag_and_drop()
                else:
                    self._disable_drag_and_drop()
                if self.current_category_info.get("display_mode", "menu") == "checklist":
                    self.reveal.set_reveal_child(len(self.check_buttons) >= 2)
                else:
                    self.reveal.set_reveal_child(False)
            else:
                self.show_categories_view()

            if self.navigation_stack:
                self.navigation_stack.pop()
            return

        # Check if a script is currently running
        if self._script_running:
            # Show warning dialog before cancelling the running script
            if not self._show_cancel_script_warning_dialog():
                return  # User cancelled the operation

        self.check_buttons.clear()

        if self.navigation_stack:
            current_view = self.scripts_view

            # Go back to the previous category/subcategory. Prefer its retained,
            # already-built GTK view; reconstruct only when the cache was
            # deliberately invalidated (language/source/data refresh) or absent.
            previous_category = self.navigation_stack.pop()
            self.current_category_info = previous_category
            retained = self._pop_retained_category_view(previous_category)

            self.main_stack.set_transition_type(
                Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
            )

            if retained is not None:
                previous_view = retained["view"]
                previous_flowbox = retained["flowbox"]
                self.scripts_view = previous_view
                self.scripts_flowbox = previous_flowbox
                self.main_stack.set_visible_child(previous_view)
            else:
                # Safe fallback for invalidated/missing retained views. Keep the
                # transition-first behavior so reconstruction cannot stall it.
                self.view_counter += 1
                new_view_name = f"scripts_{self.view_counter}"

                prefetch = self._create_category_prefetch(previous_category)
                new_scrolled_view, new_flowbox = self._create_category_browser_view(
                    previous_category, new_view_name, prefetch=prefetch
                )

                self.scripts_flowbox = new_flowbox
                self.scripts_view = new_scrolled_view
                self.main_stack.set_visible_child(new_scrolled_view)

                self._load_scripts_into_flowbox(
                    new_flowbox,
                    previous_category,
                    defer_initial=True,
                    prefetch=prefetch,
                )
                installed_flowbox = getattr(
                    new_scrolled_view, "_linuxtoys_installed_flowbox", None
                )
                if installed_flowbox is not None:
                    self._load_scripts_into_flowbox(
                        installed_flowbox,
                        previous_category,
                        defer_initial=True,
                        prefetch=prefetch,
                    )

            category_name = previous_category.get("name", "Unknown")
            self.header_bar.props.title = f"LinuxToys: {category_name}"
            self._update_header(previous_category)

            if self._is_local_scripts_category(previous_category):
                self._enable_drag_and_drop()
            else:
                self._disable_drag_and_drop()

            if previous_category.get("display_mode", "menu") == "checklist":
                self.reveal.set_reveal_child(len(self.check_buttons) >= 2)
            else:
                self.reveal.set_reveal_child(False)

            # The child we are leaving is no longer part of history. Rust keeps
            # it alive through the Stack transition and then detaches/destroys it.
            self._forget_retained_view(current_view)
            gui_rs.stack_remove_child_after_transition(
                self.main_stack, current_view, destroy=True
            )

        else:
            # No more items in stack, go to main categories view.
            current_view = self.scripts_view
            self.main_stack.set_transition_type(
                Gtk.StackTransitionType.SLIDE_LEFT_RIGHT
            )
            self.show_categories_view()

            self._forget_retained_view(current_view)
            gui_rs.stack_remove_child_after_transition(
                self.main_stack, current_view, destroy=True
            )

    def show_categories_view(self):
        """Switches to the main categories view."""
        # Any retained category views are only useful while their history is
        # reachable. Returning to the root discards that history and its widgets.
        self._discard_retained_category_views()
        self.current_category_info = None
        self.navigation_stack.clear()  # Clear navigation history

        # Returning to the root resets the sidebar tree as well. No category is
        # active there, so keeping manually opened cascades serves no navigation
        # purpose and makes the root menu look stateful after Back.
        self._sidebar_expanded_keys.clear()
        self._sidebar_deferred_collapses.clear()
        if getattr(self, "_sidebar_ready", True):
            deferred_refresh = getattr(self, "_sidebar_refresh_deferred", None)
            if callable(deferred_refresh):
                deferred_refresh()
            else:
                self._refresh_sidebar_rows()

        self.main_stack.set_visible_child_name("categories")

        # If the window was restored while a category page was visible, the hidden
        # root menu still carries its maximized allocation. Reuse the normal
        # unmaximize reflow now that Categories is visible instead of permanently
        # constraining the root scroller's horizontal policy.
        if getattr(self, "_categories_geometry_stale", False):
            self._start_categories_unmaximize_reflow()

        self.back_button.hide()
        self.header_bar.props.title = "LinuxToys"
        self._update_header()  # Reset to default header
        self.reveal.set_reveal_child(True)
        self.reveal.button_box.hide()
        self.reveal.support.show_all()

        # Disable drag-and-drop when viewing main categories
        self._disable_drag_and_drop()

        # Prepare random scripts display (deferred loading)
        self._prepare_random_scripts_display()

    def show_scripts_view(self, category_info):
        """Switches to the view showing scripts in a category."""
        # Stop random scripts timer when leaving main menu
        self.should_start_random_timer = False
        self._stop_random_scripts_refresh_timer()

        # Ordinary card navigation retains the existing history behavior.
        # Sidebar navigation supplies the canonical menu-tree ancestry instead,
        # so Back follows parent categories rather than the sequence of sidebar
        # destinations the user happened to visit.
        sidebar_path = getattr(self, "_sidebar_navigation_path", None)
        if sidebar_path is not None:
            self.navigation_stack[:] = sidebar_path
            keep_keys = {
                key
                for item in sidebar_path
                if (key := self._category_view_key(item)) is not None
            }
            self._prune_retained_category_views(keep_keys)
        elif self.current_category_info:
            self.navigation_stack.append(self.current_category_info)

        self.current_category_info = category_info
        # Specials is a virtual curated browser, not part of the user's normal
        # category-browsing history used to bias main-menu Featured suggestions.
        if not (
            category_info.get("is_linuxtoys_specials")
            or category_info.get("is_linuxtoys_specials_category")
        ):
            self._record_featured_category(category_info)

        # Switch to the current scripts view (which may be a new one created for subcategories)
        current_child = self.main_stack.get_visible_child()
        if current_child != self.scripts_view:
            self.main_stack.set_visible_child(self.scripts_view)

        self.back_button.show()

        # Get the category name for the title
        category_name = (
            category_info.get("name", "Unknown") if category_info else "Unknown"
        )
        self.header_bar.props.title = f"LinuxToys: {category_name}"

        # Category headers live inside scripts_view so they participate in the
        # same Gtk.Stack transition as the category cards.
        self.header_widget.hide()
        if category_info:
            self._update_embedded_category_header(self.scripts_view, category_info)

        # Enable drag-and-drop only for Local Scripts category
        if self._is_local_scripts_category(category_info):
            self._enable_drag_and_drop()
        else:
            self._disable_drag_and_drop()

        # Show footer only if checklist mode
        if category_info and category_info.get("display_mode", "menu") == "checklist":
            self.reveal.set_reveal_child(len(self.check_buttons) >= 2)
        else:
            self.reveal.set_reveal_child(False)

    def _update_header(self, category_info=None):
        """Update root/external header state or the current in-stack category header."""
        if category_info is not None:
            # Category pages own their header. Keep the legacy outer header hidden
            # so it contributes no allocation outside the animated Stack child.
            self.header_widget.hide()
            self._update_embedded_category_header(
                getattr(self, "scripts_view", None), category_info
            )
            return

        # Root Categories retains the historical external header object (which
        # create_header hides for the main menu). Utility/search code can continue
        # to manage this object independently.
        main_vbox = self.get_child()
        if (
            getattr(self, "_root_header_translations", None) is self.translations
            and getattr(self, "header_widget", None) is not None
            and self.header_widget.get_parent() is main_vbox
        ):
            # Same locale and parent: the header was created in this state.
            # Rebuilding it on every return to the main menu is pure GTK churn.
            self.header_widget.hide()
            return
        if self.header_widget.get_parent() is main_vbox:
            main_vbox.remove(self.header_widget)
        self.header_widget.destroy()

        self.header_widget = header.create_header(self.translations)
        self._root_header_translations = self.translations
        # Root Categories intentionally has no external header. Keep this widget
        # available for legacy callers without allowing recursive show_all() to
        # resurrect it and reserve a strip above the main menu.
        self.header_widget.set_no_show_all(True)
        self.header_widget.hide()
        main_vbox.pack_start(self.header_widget, False, False, 0)
        main_vbox.reorder_child(self.header_widget, 0)
