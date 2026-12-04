from .gtk_common import Gdk, Gtk, GLib, resolve_symbolic_icon
from .window_items import ItemWidgetFactory
from . import gui_rs

class SearchCtl:
    def _aur_search_mode_active(self):
        """Return whether the search field is scoped to the AUR category."""
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_aur_category"))

    def _homebrew_search_mode_active(self):
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_homebrew_category"))

    def _nix_search_mode_active(self):
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_nix_category"))

    def _nix_search_kind(self):
        """Return the Nix Packages top tab currently in use, if any."""
        view = getattr(self, "scripts_view", None)
        tabs = getattr(view, "_linuxtoys_nix_top_tabs", None)
        if tabs is None:
            return None
        name = str(tabs.get_visible_child_name() or "")
        if name == "services":
            return "service"
        if name == "hardware":
            return "hardware"
        if name == "packages":
            return "package"
        return None

    def _appimage_search_mode_active(self):
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_appimage_category"))

    def _installed_features_search_mode_active(self):
        """Return whether the search field is scoped to Installed Features."""
        return self.main_stack.get_visible_child_name() == "installed_features"

    def _filter_installed_features(self, query):
        """Apply the search text to the visible Installed Features list."""
        view = self.main_stack.get_child_by_name("installed_features")
        if view is not None and hasattr(view, "set_search_query"):
            view.set_search_query(query)

    def _begin_installed_features_search(self):
        """Scope the header search to Installed Features and start unfiltered."""
        self._installed_features_search_prev_text = self.search_entry.get_text()
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = None
        self.search_entry.set_placeholder_text(
            self.translations.get(
                "installed_features_search_placeholder",
                "Search installed features",
            )
        )
        self.search_entry.set_text("")

    def _end_installed_features_search(self):
        """Restore the query that belonged to the view behind Installed Features."""
        previous_text = getattr(
            self, "_installed_features_search_prev_text", None
        )
        if previous_text is None:
            return
        self._installed_features_search_prev_text = None
        if self.search_entry.get_text() != previous_text:
            # The Installed Features view is still visible here, so this text
            # change is consumed by its in-place filter and cannot start a
            # second global search behind the utility view.
            self.search_entry.set_text(previous_text)

    def _sync_search_placeholder(self):
        """Match the placeholder to the currently visible search scope."""
        if self.main_stack.get_visible_child_name() == "skills_seeker":
            placeholder = self.translations.get(
                "skills_search_placeholder", "Search skills..."
            )
        else:
            placeholder = self.translations.get(
                "search_placeholder", "Search features"
            )
        self.search_entry.set_placeholder_text(placeholder)

    def _create_search_ui(self):
        """Create the search UI components for the header bar."""
        # Create search entry
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            self.translations.get("search_placeholder", "Search features")
        )
        self.search_entry.set_size_request(250, -1)  # Set minimum width
        self._search_timer_id = None
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activate)
        self.search_entry.connect("key-press-event", self._on_search_key_press)

        # Pack the search entry directly to the left side of the header (after back button)
        self.header_bar.pack_start(self.search_entry)

    def _on_search_changed(self, search_entry):
        """Handle search text changes."""
        query = search_entry.get_text().strip()

        if self._installed_features_search_mode_active():
            # Installed Features filters its own rows in place; it must never
            # replace the view or disturb the generated search-results state
            # that may be waiting behind it.
            if self._search_timer_id:
                GLib.source_remove(self._search_timer_id)
                self._search_timer_id = None
            self._filter_installed_features(query)
            return

        if self.main_stack.get_visible_child_name() == "skills_seeker":
            if hasattr(self, "scripts_view") and hasattr(self.scripts_view, "do_search"):
                if self._search_timer_id:
                    GLib.source_remove(self._search_timer_id)
                    self._search_timer_id = None
                if not query:
                    self.scripts_view.do_search(query)
                    if self.search_active:
                        self._clear_search_results()
                    return
                self._search_timer_id = GLib.timeout_add(
                    300, self._do_delayed_skills_search, search_entry
                )
                return
            
        # Normal searches can change on every keystroke. Rebuilding grouped GTK
        # results immediately for each character repeatedly cancels/restarts the
        # progressive population animation and makes typing feel like a monolithic
        # redraw. Debounce the regular search path just like Skills Seeker.
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = None

        if len(query) >= 2:
            self._search_timer_id = GLib.timeout_add(
                140, self._do_delayed_search, search_entry
            )
        elif len(query) == 0 and self.search_active:
            # If search is completely emptied, return to normal mode and remove focus
            self._clear_search_results()
            # Deselect the search entry (remove focus) using GLib.idle_add for deferred execution

            def remove_focus():
                # Try to focus on the current visible child or the main container
                current_child = self.main_stack.get_visible_child()
                if current_child:
                    current_child.grab_focus()
                else:
                    # Fallback: try to focus on the main window itself
                    self.grab_focus()
                return False  # Don't repeat this idle callback

            GLib.idle_add(remove_focus)
            # Also reset the header if we were in search mode
            if self.current_category_info:
                self._update_header(self.current_category_info)
                category_name = self.current_category_info.get("name", "Unknown")
                self.header_bar.props.title = f"LinuxToys: {category_name}"
            else:
                self._update_header()  # Reset to default header
                self.header_bar.props.title = "LinuxToys"

    def _do_delayed_skills_search(self, search_entry):
        self._search_timer_id = None
        query = search_entry.get_text().strip()
        if hasattr(self, "scripts_view") and hasattr(self.scripts_view, "do_search"):
            self.scripts_view.do_search(query)
        return False

    def _do_delayed_search(self, search_entry):
        """Run a normal search once typing has briefly settled."""
        self._search_timer_id = None
        query = search_entry.get_text().strip()
        if len(query) >= 2:
            self._perform_search(query)
        return False

    def _on_search_activate(self, search_entry):
        if self._installed_features_search_mode_active():
            # Enter only confirms the in-place filter; it must not trigger
            # smart navigation or activate the first installed row.
            return
        query = search_entry.get_text().strip()
        if not (self._aur_search_mode_active() or self._homebrew_search_mode_active() or self._nix_search_mode_active() or self._appimage_search_mode_active()):
            if self._try_smart_search_navigation(query):
                return

        # Pressing Enter in the search box must never start an installation:
        # the results are already on screen, and auto-running the first match
        # executed software the user never asked for. Mirror a click only
        # where it navigates to a detail page; plain scripts stay click-to-run.
        for category_group in self.search_results:
            scripts = category_group.get("scripts", [])
            if not scripts:
                continue
            info = scripts[0].item_info
            if info.get("is_create_script"):
                self._handle_create_new_script()
            elif info.get("is_repo_entry") and info.get("has_app_page"):
                self.open_app_page(info)
            return

    def _on_search_key_press(self, widget, event):
        """Handle key presses in search entry."""
        if event.keyval == Gdk.KEY_Escape:
            if self._installed_features_search_mode_active():
                # Clear the in-place filter but stay on Installed Features.
                widget.set_text("")
                return True
            # Clear search on Escape
            widget.set_text("")
            # Deselect the search entry (remove focus) using GLib.idle_add for deferred execution

            def remove_focus():
                # Try to focus on the current visible child or the main container
                current_child = self.main_stack.get_visible_child()
                if current_child:
                    current_child.grab_focus()
                else:
                    # Fallback: try to focus on the main window itself
                    self.grab_focus()
                return False  # Don't repeat this idle callback

            GLib.idle_add(remove_focus)
            if self.search_active:
                self._clear_search_results()
                # Reset header appropriately
                if self.current_category_info:
                    self._update_header(self.current_category_info)
                    category_name = self.current_category_info.get("name", "Unknown")
                    self.header_bar.props.title = f"LinuxToys: {category_name}"
                else:
                    self._update_header()  # Reset to default header
                    self.header_bar.props.title = "LinuxToys"
            return True
        return False

    def _smart_search_categories(self):
        """Yield every parser-backed category currently available to the UI."""
        seen = set()

        for category in self.category_cache.get_categories():
            path = category.get("path", "")
            if path and path not in seen:
                seen.add(path)
                yield category

        for items in self.category_cache.scripts_by_category.values():
            for item in items:
                if not item.get("is_subcategory"):
                    continue
                path = item.get("path", "")
                if path and path not in seen:
                    seen.add(path)
                    yield item

    def _try_smart_search_navigation(self, query):
        """Open an exact localized category or special utility search target."""
        normalized = query.strip().casefold()
        if not normalized:
            return False

        queue_alias = self.translations.get("search_queue_alias", "queue").strip().casefold()
        installed_alias = self.translations.get(
            "search_installed_alias", "installed"
        ).strip().casefold()

        if normalized == queue_alias:
            self.search_entry.set_text("")
            self._open_appstream_queue()
            return True

        if normalized == installed_alias:
            self.search_entry.set_text("")
            self._open_installed_features()
            return True

        if not self.category_cache.is_populated:
            return False

        for category in self._smart_search_categories():
            pretty_name = str(category.get("name", "") or "").strip()
            if pretty_name and normalized == pretty_name.casefold():
                # Smart category navigation is absolute rather than relative to the
                # current browse/search history. Start at root, then reuse the normal
                # category-click path so view creation and deferred card loading stay
                # identical to a mouse click.
                self.search_entry.set_text("")
                self.show_categories_view()

                class _CategoryTarget:
                    pass

                target = _CategoryTarget()
                target.info = category
                if category.get("is_aur_category"):
                    self._activate_aur_category(category)
                elif category.get("is_nix_category"):
                    self._activate_nix_category(category)
                else:
                    self.on_category_clicked(target, None)
                return True

        return False

    def _perform_search(self, query):
        """Search in the scope implied by the current browser context."""
        if self._installed_features_search_mode_active():
            self._filter_installed_features(query)
            return
        if self._aur_search_mode_active():
            # AUR browsing has its own search scope. Do not allow smart-navigation
            # aliases/categories or results from scripts/AppStream to leak into it.
            self.search_results = self.search_engine.search_aur_only(query)
        elif self._homebrew_search_mode_active():
            self.search_results = self.search_engine.search_homebrew_only(query)
        elif self._nix_search_mode_active():
            self.search_results = self.search_engine.search_nix_only(
                query, kind=self._nix_search_kind()
            )
        elif self._appimage_search_mode_active():
            self.search_results = self.search_engine.search_appimage_only(query)
        else:
            if self._try_smart_search_navigation(query):
                return
            self.search_results = self.search_engine.search(query)
        self._display_search_results()

    def _get_selected_search_result_children(self):
        """Return selected children from the nested search-result FlowBoxes."""
        return [
            child
            for flowbox in self._search_result_flowboxes
            for child in flowbox.get_selected_children()
        ]

    def _clear_search_result_selections(self):
        """Clear selected search results and report whether anything changed."""
        selected_children = self._get_selected_search_result_children()
        for flowbox in self._search_result_flowboxes:
            flowbox.unselect_all()
        return bool(selected_children)

    def _on_search_result_selection_changed(self, selected_flowbox):
        """Ensure only the active category group keeps a visible selection."""
        if not selected_flowbox.get_selected_children():
            return

        for flowbox in self._search_result_flowboxes:
            if flowbox is not selected_flowbox:
                flowbox.unselect_all()

    def _display_search_results(self):
        """Display grouped search results with native GTK presentation."""
        self.search_active = True
        self._search_result_flowboxes = []
        generation = getattr(self, "_search_population_generation", 0) + 1
        self._search_population_generation = generation

        entering_search = self.main_stack.get_visible_child_name() != "search"
        self.main_stack.set_visible_child_name("search")
        self.back_button.show()
        self.reveal.set_reveal_child(False)
        self._disable_drag_and_drop()
        self._update_search_header()

        def begin_population():
            if getattr(self, "_search_population_generation", None) != generation:
                return False
            if not gui_rs.begin_search_results(self.search_flowbox):
                raise RuntimeError("Native GTK search results surface is unavailable")

            population_queue = [
                (group_index, result)
                for group_index, group in enumerate(self.search_results)
                for result in group.get("scripts", [])
            ]
            group_flowboxes = {}
            state = {"next": 0, "target": 0, "timer": None, "ready": False}
            self._search_lazy_state = state

            def current():
                return (getattr(self, "_search_population_generation", None) == generation
                        and getattr(self, "_search_lazy_state", None) is state)

            def ensure_group(group_index):
                if group_index in group_flowboxes:
                    return group_flowboxes[group_index]
                group = self.search_results[group_index]
                width = max(1, self.search_view.get_allocated_width())
                fb = gui_rs.ensure_search_group(
                    self.search_flowbox,
                    group_index,
                    category_name=group.get("category_name", "Other"),
                    show_header=group.get("show_header", True),
                    result_count=len(group.get("scripts", [])),
                    viewport_width=width,
                )
                if fb is None:
                    raise RuntimeError("Native GTK search group is unavailable")
                fb.connect("key-press-event", self._on_flowbox_key_press)
                fb.connect(
                    "selected-children-changed",
                    self._on_search_result_selection_changed,
                )
                fb.connect(
                    "selected-children-changed",
                    self._on_flowbox_selection_changed,
                )
                self._keyboard_selection_flowboxes.append(fb)
                self._search_result_flowboxes.append(fb)
                group_flowboxes[group_index] = fb
                return fb

            def add_card_batch(group_index, results):
                results = list(results)
                if not results:
                    return []
                fb = ensure_group(group_index)
                infos = [result.item_info for result in results]
                widgets = self.create_native_item_batch(fb, infos)
                if widgets is None:
                    raise RuntimeError("Native GTK search card creation failed")
                for widget, info in zip(widgets, infos):
                    widget.set_tooltip_text(info.get("description", "") or None)
                    widget.set_opacity(0.0)
                    widget.show_all()
                return widgets

            def capacity():
                alloc = self.search_view.get_allocation()
                return gui_rs.search_viewport_capacity(
                    max(1, alloc.width), max(1, alloc.height)
                )

            def tick():
                if not current():
                    state["timer"] = None
                    return False
                target = min(state["target"], len(population_queue))
                if state["next"] >= target:
                    state["timer"] = None
                    return False
                widgets = []
                end = min(target, state["next"] + 2)
                while state["next"] < end:
                    group_index = population_queue[state["next"]][0]
                    batch = []
                    while (
                        state["next"] < end
                        and population_queue[state["next"]][0] == group_index
                    ):
                        batch.append(population_queue[state["next"]][1])
                        state["next"] += 1
                    widgets.extend(add_card_batch(group_index, batch))
                self.animate_item_batch(widgets, duration_ms=110, stagger_ms=5)
                if state["next"] >= target:
                    state["timer"] = None

                    # During initial filling, wait for GTK to allocate this batch
                    # before deciding whether the first viewport still needs more.
                    # Otherwise the adjustment can contain stale geometry and make
                    # Search materialize far too many cards up front.
                    if state["ready"]:
                        def fill_initial_viewport():
                            if not current():
                                return False
                            adj = self.search_view.get_vadjustment()
                            if (
                                float(adj.get_upper())
                                <= max(1.0, float(adj.get_page_size()))
                                and state["next"] < len(population_queue)
                            ):
                                state["target"] = min(
                                    len(population_queue), state["next"] + 2
                                )
                                start_timer()
                            return False

                        GLib.idle_add(
                            fill_initial_viewport,
                            priority=GLib.PRIORITY_LOW,
                        )
                    return False
                return True

            def start_timer():
                if (not current() or state["next"] >= state["target"]
                        or state["timer"] is not None):
                    return
                state["timer"] = GLib.timeout_add(
                    20, tick, priority=GLib.PRIORITY_LOW
                )

            def request_more():
                if not current() or state["target"] >= len(population_queue):
                    return
                amount = capacity()
                state["target"] = min(
                    len(population_queue),
                    max(state["target"], state["next"] + amount),
                )
                start_timer()

            def on_scroll(adj):
                if not current() or not state["ready"]:
                    return
                if state["target"] >= len(population_queue):
                    return
                upper = float(adj.get_upper())
                if upper > 0 and (
                    float(adj.get_value()) + float(adj.get_page_size())
                ) / upper >= 0.75:
                    request_more()

            adj = self.search_view.get_vadjustment()
            if not getattr(self, "_search_lazy_scroll_connected", False):
                def dispatch(adjustment):
                    cb = getattr(self, "_search_lazy_scroll_callback", None)
                    if cb:
                        cb(adjustment)
                adj.connect("value-changed", dispatch)
                self._search_lazy_scroll_connected = True
            self._search_lazy_scroll_callback = on_scroll

            seed_widgets = []
            seed_end = min(6, len(population_queue))
            while state["next"] < seed_end:
                group_index = population_queue[state["next"]][0]
                batch = []
                while (
                    state["next"] < seed_end
                    and population_queue[state["next"]][0] == group_index
                ):
                    batch.append(population_queue[state["next"]][1])
                    state["next"] += 1
                seed_widgets.extend(add_card_batch(group_index, batch))
            self.animate_item_batch(seed_widgets, duration_ms=90, stagger_ms=5)

            def finish_initial():
                if not current():
                    return False

                # The six-card seed has now had a chance to enter GTK's layout.
                # Only extend the initial result set while it still does not make
                # the Search viewport scrollable. Each completed two-card batch
                # rechecks the real adjustment in tick() after GTK reallocates it.
                state["ready"] = True
                adj = self.search_view.get_vadjustment()
                if (
                    float(adj.get_upper())
                    <= max(1.0, float(adj.get_page_size()))
                    and state["next"] < len(population_queue)
                ):
                    state["target"] = min(
                        len(population_queue), state["next"] + 2
                    )
                    start_timer()
                return False

            GLib.idle_add(finish_initial, priority=GLib.PRIORITY_LOW)
            return False

        if entering_search:
            GLib.idle_add(begin_population, priority=GLib.PRIORITY_DEFAULT_IDLE)
        else:
            begin_population()


    def _clear_search_results(self):
        """Clear search results and return to previous view."""
        # Cancel any low-priority card population still targeting the previous
        # result set before its FlowBoxes are detached.
        self._search_population_generation = (
            getattr(self, "_search_population_generation", 0) + 1
        )
        self.search_active = False
        self.search_results = []

        # Return to appropriate view
        if self.current_category_info:
            self.main_stack.set_visible_child(self.scripts_view)
            if getattr(self, "_search_origin_needs_language_refresh", False):
                self._search_origin_needs_language_refresh = False
                self.load_scripts(self.current_category_info)
                self._update_header(self.current_category_info)
                category_name = self.current_category_info.get("name", "Unknown")
                self.header_bar.props.title = f"LinuxToys: {category_name}"

            # Ensure back button is visible for category views
            self.back_button.show()

            if self.current_category_info.get("display_mode", "menu") == "checklist":
                self.reveal.set_reveal_child(len(self.check_buttons) >= 2)

            # Restore drag-and-drop state based on current category
            if self._is_local_scripts_category(self.current_category_info):
                self._enable_drag_and_drop()
            else:
                self._disable_drag_and_drop()
        else:
            self._search_origin_needs_language_refresh = False
            self.show_categories_view()

    def _update_search_header(self):
        """Update header for search results view."""
        search_query = self.search_entry.get_text().strip()
        # The icon already identifies this as search, so keep the header compact
        # and show only the active query beside it.
        search_info = {
            "name": "",
            "description": "",
            "icon": resolve_symbolic_icon("system-search-symbolic"),
            "is_search_header": True,
        }

        self._update_header(search_info)
        self.header_bar.props.title = (
            f"LinuxToys: {self.translations.get('search', 'Search')}"
        )
        self.back_button.show()