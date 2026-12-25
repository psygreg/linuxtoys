import threading

from .gtk_common import Gdk, Gtk, GLib, resolve_symbolic_icon
from .window_items import ItemWidgetFactory
from . import adult_content, gui_rs, search_filters

SEARCH_ENTRY_MIN_CHARS = 1
SEARCH_ENTRY_MAX_CHARS = 29
SEARCH_ENTRY_PADDING_CHARS = 2
# Gtk.SearchEntry's icon area is not included in width-chars, so active text
# needs this extra allowance to remain fully visible next to the icons.
SEARCH_ENTRY_ICON_ALLOWANCE_CHARS = 4
SEARCH_DEBOUNCE_MS = 500

class SearchCtl:
    def _adult_search_mode_active(self) -> bool:
        """Return whether the current category is an adult subcategory."""
        info = getattr(self, "current_category_info", None)
        if not info or not hasattr(info, "get"):
            return False
        key = (
            info.get("path")
            or info.get("category")
            or adult_content.relative_category_key(info)
        )
        return bool(
            adult_content.is_adult_category_key(key)
            or adult_content.is_adult_category_info(info)
        )

    def _adult_search_category_key(self) -> str:
        """Return the relative category key used to scope an adult search."""
        info = getattr(self, "current_category_info", None)
        if not info or not hasattr(info, "get"):
            return ""
        fallback = ""
        for value in (info.get("path"), info.get("category"), info):
            key = adult_content.relative_category_key(value)
            if not key:
                continue
            fallback = fallback or key
            if adult_content.is_adult_category_key(key):
                return key
        return fallback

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

    def _native_search_mode_active(self):
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_native_category"))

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

    def _other_packages_search_mode_active(self):
        category = getattr(self, "current_category_info", None)
        return bool(category and category.get("is_other_packages_category"))

    def _installed_features_search_mode_active(self):
        """Return whether the search field is scoped to Installed Features."""
        return (
            self.main_stack.get_visible_child_name() == "installed_features"
            or getattr(self, "_utility_sidebar_active_kind", lambda: None)()
            == "installed_features"
        )

    def _filter_installed_features(self, query):
        """Apply the search text to the visible Installed Features list."""
        if (
            getattr(self, "_utility_sidebar_active_kind", lambda: None)()
            == "installed_features"
        ):
            view = self._utility_sidebar_get_view()
        else:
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
        self._sync_search_filter_button()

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
        sidebar_installed = (
            getattr(self, "_utility_sidebar_active_kind", lambda: None)()
            == "installed_features"
        )
        if self.main_stack.get_visible_child_name() == "skills_seeker":
            placeholder = self.translations.get(
                "skills_search_placeholder", "Search skills..."
            )
        elif (
            sidebar_installed
            or self.main_stack.get_visible_child_name() == "installed_features"
        ):
            placeholder = self.translations.get(
                "installed_features_search_placeholder",
                "Search installed features",
            )
        else:
            placeholder = self.translations.get(
                "search_placeholder", "Search features"
            )
        self.search_entry.set_placeholder_text(placeholder)
        self._sync_search_filter_button()

    def _create_search_ui(self):
        """Create the search UI components for the header bar."""
        # Create search entry
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            self.translations.get("search_placeholder", "Search features")
        )
        # GtkEntry's natural width follows max-width-chars when it is set, so
        # leave that at -1 and drive the request through width-chars instead.
        self.search_entry.set_max_width_chars(-1)
        self._search_timer_id = None
        # GtkSearchEntry's search-changed signal is itself delayed and can miss
        # intermediate deletions while Backspace is held. GtkEntry's changed
        # signal fires for every edit, so the debounce can be reset reliably.
        self.search_entry.connect("changed", self._on_search_changed)
        self.search_entry.connect("activate", self._on_search_activate)
        self.search_entry.connect("key-press-event", self._on_search_key_press)
        self.search_entry.connect(
            "notify::placeholder-text", self._update_search_entry_width
        )
        self.search_filters = search_filters.empty_filters()
        self._update_search_entry_width()

        # The filter icon opens the category/source/installation tree. It is
        # hidden until a search result view is on screen.
        self.search_filter_button = Gtk.Button()
        self.search_filter_button.set_relief(Gtk.ReliefStyle.NONE)
        self.search_filter_button.set_no_show_all(True)
        self.search_filter_button.set_image(
            Gtk.Image.new_from_icon_name(
                self._search_filter_icon_name(), Gtk.IconSize.BUTTON
            )
        )
        self.search_filter_button.set_tooltip_text(
            self.translations.get(
                "search_filter_title", "Filter search results"
            )
        )
        self.search_filter_button.connect(
            "clicked", self._on_search_filter_button_clicked
        )
        self.search_filter_button.hide()

        # Pack the search entry directly to the left side of the header (after back button)
        self.header_bar.pack_start(self.search_entry)
        self.header_bar.pack_start(self.search_filter_button)

        # Building the filter inventory needs the runtime AppStream catalog.
        # Warm it once, after startup, so the first dropdown opened in a session
        # is already populated without competing with window construction.
        self._search_filter_warmed = False
        self._warm_search_filter_options(defer=True)

    def _search_filter_icon_name(self):
        """Prefer GNOME's filter symbol, falling back to the disclosed arrow."""
        try:
            theme = Gtk.IconTheme.get_default()
        except Exception:
            return "pan-down-symbolic"
        for name in ("filter-symbolic", "view-filter-symbolic"):
            resolved = resolve_symbolic_icon(name)
            try:
                if theme.has_icon(resolved):
                    return resolved
            except Exception:
                break
        return resolve_symbolic_icon("pan-down-symbolic")

    def _update_search_entry_width(self, *_args):
        """Fit the search entry to its text or placeholder up to a fixed cap."""
        entry = getattr(self, "search_entry", None)
        if entry is None:
            return
        text = entry.get_text()
        if text:
            chars = (
                len(text)
                + SEARCH_ENTRY_PADDING_CHARS
                + SEARCH_ENTRY_ICON_ALLOWANCE_CHARS
            )
        else:
            placeholder = entry.get_placeholder_text() or ""
            chars = len(placeholder) + SEARCH_ENTRY_PADDING_CHARS
        width = max(
            SEARCH_ENTRY_MIN_CHARS,
            min(SEARCH_ENTRY_MAX_CHARS, chars),
        )
        entry.set_width_chars(width)
        entry.queue_resize()
        header_bar = getattr(self, "header_bar", None)
        if header_bar is not None:
            header_bar.queue_resize()

    def _warm_search_filter_options(self, defer=False):
        """Prepare category/source filter data before the first menu opens."""
        if self._search_filter_warmed:
            return False
        self._search_filter_warmed = True
        if defer:
            GLib.timeout_add(700, self._start_search_filter_options_warmup)
            return False
        return self._start_search_filter_options_warmup()

    def _start_search_filter_options_warmup(self):
        """Launch the off-GTK filter-option warmup thread."""
        category_cache = getattr(self, "category_cache", None)
        translations = self.translations

        def worker():
            try:
                search_filters.available_category_options(
                    category_cache, translations
                )
            except Exception:
                pass
            try:
                search_filters.available_source_options(translations)
            except Exception:
                pass

        threading.Thread(
            target=worker,
            daemon=True,
            name="linuxtoys-search-filter-prewarm",
        ).start()
        return False

    def _search_filter_scope(self):
        """Return the filter scope implied by the visible view."""
        stack = getattr(self, "main_stack", None)
        visible = stack.get_visible_child_name() if stack is not None else ""
        if visible in (
            "installed_features",
            "skills_seeker",
            "appstream_queue",
            "package_view",
            "package_loading",
        ):
            return search_filters.SCOPE_NONE
        return search_filters.scope_from_category_info(
            getattr(self, "current_category_info", None)
        )

    def _search_filter_allowed(self):
        return search_filters.availability(self._search_filter_scope())

    def _reset_search_filters(self):
        """Forget the active filter set when leaving the search view."""
        self.search_filters = search_filters.empty_filters()
        self._sync_search_filter_button()

    def _sync_search_filter_button(self):
        """Show the filter button only for active search results."""
        button = getattr(self, "search_filter_button", None)
        if button is None:
            return
        allowed = self._search_filter_allowed()
        stack = getattr(self, "main_stack", None)
        on_search = bool(
            stack is not None
            and stack.get_visible_child_name() == "search"
            and getattr(self, "search_active", False)
        )
        visible = on_search and any(allowed.values())
        button.set_visible(visible)
        button.set_sensitive(visible)
        button.set_tooltip_text(
            self.translations.get(
                "search_filter_title", "Filter search results"
            )
            if visible
            else self.translations.get(
                "search_filter_unavailable", "Filters are unavailable here"
            )
        )

    def _filter_menu_radio(
        self,
        menu,
        label,
        group,
        value,
        active,
        radio_group,
    ):
        """Append one radio choice and return the group anchor widget."""
        if radio_group is None:
            item = Gtk.RadioMenuItem(label=label)
        else:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(
                radio_group, label
            )
        item.set_active(bool(active))

        def on_toggled(widget):
            if widget.get_active():
                self._set_search_filter(group, value)

        item.connect("toggled", on_toggled)
        menu.append(item)
        return radio_group or item

    def _filter_group_menu(self, label):
        menu = Gtk.Menu()
        item = Gtk.MenuItem(label=label)
        item.set_submenu(menu)
        return item, menu

    def _empty_filter_menu(self, label):
        item = Gtk.MenuItem(label=label)
        item.set_sensitive(False)
        return item

    def _category_filter_menu(self):
        menu = Gtk.Menu()
        try:
            options = search_filters.available_category_options(
                self.category_cache, self.translations
            )
        except Exception:
            options = []

        radio_group = self._filter_menu_radio(
            menu,
            self.translations.get(
                "search_filter_all_categories", "All categories"
            ),
            "category",
            "",
            not self.search_filters.get("category"),
            None,
        )

        for node in options:
            children = node.get("children") or ()
            label = str(node.get("label") or node.get("key") or "")
            key = str(node.get("key") or "")
            if adult_content.is_adult_category_key(key):
                continue
            if not children:
                radio_group = self._filter_menu_radio(
                    menu,
                    label,
                    "category",
                    key,
                    self.search_filters.get("category") == key,
                    radio_group,
                )
                continue

            top_item, top_menu = self._filter_group_menu(label)
            top_radio = self._filter_menu_radio(
                top_menu,
                self.translations.get(
                    "search_filter_all_in", "All in {name}"
                ).format(name=label),
                "category",
                key,
                self.search_filters.get("category") == key,
                radio_group,
            )
            radio_group = radio_group or top_radio
            for child in children:
                child_label = str(
                    child.get("label") or child.get("key") or ""
                )
                child_key = str(child.get("key") or "")
                if adult_content.is_adult_category_key(child_key):
                    continue
                radio_group = self._filter_menu_radio(
                    top_menu,
                    child_label,
                    "category",
                    child_key,
                    self.search_filters.get("category") == child_key,
                    radio_group,
                )
            menu.append(top_item)
        return menu

    def _source_filter_menu(self):
        menu = Gtk.Menu()
        try:
            options = search_filters.available_source_options(
                self.translations
            )
        except Exception:
            options = []

        radio_group = self._filter_menu_radio(
            menu,
            self.translations.get("search_filter_all_sources", "All sources"),
            "source",
            "",
            not self.search_filters.get("source"),
            None,
        )
        for option in options:
            key = str(option.get("key") or "")
            radio_group = self._filter_menu_radio(
                menu,
                str(option.get("label") or key),
                "source",
                key,
                self.search_filters.get("source") == key,
                radio_group,
            )
        return menu

    def _installation_filter_menu(self):
        menu = Gtk.Menu()
        radio_group = self._filter_menu_radio(
            menu,
            self.translations.get(
                "search_filter_all_installation", "Any installation state"
            ),
            "installation",
            "",
            not self.search_filters.get("installation"),
            None,
        )
        for value, key, fallback in (
            (
                search_filters.INSTALLATION_INSTALLED,
                "search_filter_installed",
                "Installed",
            ),
            (
                search_filters.INSTALLATION_AVAILABLE,
                "search_filter_available",
                "Available",
            ),
        ):
            self._filter_menu_radio(
                menu,
                self.translations.get(key, fallback),
                "installation",
                value,
                self.search_filters.get("installation") == value,
                radio_group,
            )
        return menu

    def _build_search_filter_menu(self):
        allowed = self._search_filter_allowed()
        menu = Gtk.Menu()
        groups = (
            (
                "category",
                "search_filter_category",
                "Category",
                self._category_filter_menu,
            ),
            (
                "source",
                "search_filter_source",
                "Source",
                self._source_filter_menu,
            ),
            (
                "installation",
                "search_filter_installation",
                "Installation",
                self._installation_filter_menu,
            ),
        )
        for group, key, fallback, builder in groups:
            if not allowed.get(group, False):
                menu.append(
                    self._empty_filter_menu(
                        self.translations.get(
                            "search_filter_locked_group",
                            "{name} (locked)",
                        ).format(
                            name=self.translations.get(key, fallback)
                        )
                    )
                )
                continue
            item = Gtk.MenuItem(
                label=self.translations.get(key, fallback)
            )
            item.set_submenu(builder())
            menu.append(item)
        return menu

    def _on_search_filter_button_clicked(self, button):
        if not button.get_sensitive():
            return
        menu = self._build_search_filter_menu()
        menu.attach_to_widget(button, None)
        menu.show_all()
        menu.popup_at_widget(
            button,
            Gdk.Gravity.SOUTH_WEST,
            Gdk.Gravity.NORTH_WEST,
            None,
        )

    def _set_search_filter(self, group, value):
        if self.search_filters.get(group, "") == value:
            return
        self.search_filters[group] = value
        self._sync_search_filter_button()
        if not self.search_active:
            return
        query = self.search_entry.get_text().strip()
        if len(query) < 2:
            return
        if self._search_timer_id:
            GLib.source_remove(self._search_timer_id)
            self._search_timer_id = None
        self._perform_search(query)

    def _on_search_changed(self, search_entry):
        """Handle search text changes."""
        self._update_search_entry_width()
        query = search_entry.get_text().strip()

        if self._installed_features_search_mode_active():
            # Installed Features filters its own rows in place; it must never
            # replace the view or disturb the generated search-results state
            # that may be waiting behind it.
            if self._search_timer_id:
                GLib.source_remove(self._search_timer_id)
                self._search_timer_id = None
            if not query:
                self._filter_installed_features(query)
            else:
                self._search_timer_id = GLib.timeout_add(
                    SEARCH_DEBOUNCE_MS,
                    self._do_delayed_installed_features_filter,
                    query,
                )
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
                    SEARCH_DEBOUNCE_MS,
                    self._do_delayed_skills_search,
                    search_entry,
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
                SEARCH_DEBOUNCE_MS,
                self._do_delayed_search,
                search_entry,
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

    def _do_delayed_installed_features_filter(self, query):
        self._search_timer_id = None
        if self._installed_features_search_mode_active():
            self._filter_installed_features(query)
        return False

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
        if not (self._aur_search_mode_active() or self._homebrew_search_mode_active() or self._nix_search_mode_active() or self._native_search_mode_active() or self._other_packages_search_mode_active()):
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
            if adult_content.is_adult_entry(category):
                continue
            path = category.get("path", "")
            if path and path not in seen:
                seen.add(path)
                yield category

        for items in self.category_cache.scripts_by_category.values():
            for item in items:
                if not item.get("is_subcategory"):
                    continue
                if adult_content.is_adult_entry(item):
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
                elif category.get("is_native_category"):
                    self._open_category_browser(category)
                else:
                    self.on_category_clicked(target, None)
                return True

        return False

    def _perform_search(self, query):
        """Search in the scope implied by the current browser context."""
        if self._installed_features_search_mode_active():
            self._filter_installed_features(query)
            return
        adult_mode = self._adult_search_mode_active()
        filters = search_filters.filters_for_scope(
            self.search_filters, self._search_filter_scope()
        )
        if adult_mode and not adult_content.is_adult_content_enabled():
            # An adult category should be unreachable while disabled; keep the
            # guard here so no adult result can leak through a stale view.
            self.search_results = []
            self._display_search_results()
            self._sync_search_filter_button()
            return
        if adult_mode:
            # Adult subcategories are ordinary browse categories: pin the
            # relative key into standard-scoped filters and use global search.
            # Package-specific scopes must not hijack this search. The filter
            # copy is local so self.search_filters is never mutated.
            adult_filters = search_filters.filters_for_scope(
                dict(self.search_filters), search_filters.SCOPE_STANDARD
            )
            adult_filters["category"] = self._adult_search_category_key()
            self.search_results = self.search_engine.search(
                query, filters=adult_filters
            )
            self._display_search_results()
            self._sync_search_filter_button()
            return
        if self._aur_search_mode_active():
            # AUR browsing has its own search scope. Do not allow smart-navigation
            # aliases/categories or results from scripts/AppStream to leak into it.
            self.search_results = self.search_engine.search_aur_only(
                query, filters=filters
            )
        elif self._homebrew_search_mode_active():
            self.search_results = self.search_engine.search_homebrew_only(
                query, filters=filters
            )
        elif self._nix_search_mode_active():
            self.search_results = self.search_engine.search_nix_only(
                query, kind=self._nix_search_kind(), filters=filters
            )
        elif self._native_search_mode_active():
            self.search_results = self.search_engine.search_native_only(
                query, filters=filters
            )
        elif self._other_packages_search_mode_active():
            self.search_results = self.search_engine.search_other_packages_only(
                query, filters=filters
            )
        else:
            if self._try_smart_search_navigation(query):
                return
            self.search_results = self.search_engine.search(
                query, filters=filters
            )
        # Defense in depth for common/global searches: SearchEngine drops adult
        # entries, but custom providers must not reintroduce them in result cards.
        self.search_results = [
            {
                **group,
                "scripts": [
                    result
                    for result in group.get("scripts", [])
                    if not adult_content.is_adult_entry(
                        getattr(result, "item_info", None)
                    )
                ],
            }
            for group in self.search_results
        ]
        self._display_search_results()
        self._sync_search_filter_button()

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
                if not current() or getattr(
                    self, "_utility_sidebar_content_paused", False
                ):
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
                        or state["timer"] is not None
                        or getattr(self, "_utility_sidebar_content_paused", False)):
                    return
                state["timer"] = GLib.timeout_add(
                    20, tick, priority=GLib.PRIORITY_LOW
                )

            self._search_lazy_restart_callback = start_timer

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
                if getattr(self, "_utility_sidebar_content_paused", False):
                    return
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
        self._search_lazy_restart_callback = None
        self.search_active = False
        self.search_results = []
        self._reset_search_filters()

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