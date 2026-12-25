"""Retractable category sidebar for the main window.

Categories and subcategories are rendered natively by gui-rs in a cascading
layout (icons left of the name, subcategories indented under their parent).
Subcategories are collapsed by default; each category that has them exposes a
disclosure toggle that expands its descendants in place. The sidebar is hidden
by default; the preference is stored alongside the window geometry so future
launches restore it. It collapses automatically on views that are not category
browsing (app pages, terminal, installed features, queue, package views) and
restores itself afterwards.
"""

import os
import logging

from .gtk_common import GLib, Gtk
from . import get_icon_path, gui_rs, homebrew_catalog, native_catalog, nix_catalog, package_sources, parser

SIDEBAR_EXCLUDED_VIEWS = frozenset({
    "app_page",
    "running_scripts",
    "installed_features",
    "appstream_queue",
    "package_view",
    "package_loading",
})
SIDEBAR_WIDTH = 260
SIDEBAR_MIN_CONTENT_WIDTH = 400
SIDEBAR_MIN_WINDOW_WIDTH = SIDEBAR_WIDTH + SIDEBAR_MIN_CONTENT_WIDTH
SIDEBAR_TRANSITION_MS = 180
SIDEBAR_MAX_DEPTH = 3
# Extra wait on top of the stack transition before margins frozen for an
# exit slide are released (covers late first frames).
SIDEBAR_FROZEN_RELEASE_SLACK_MS = 40


class SidebarCtl:
    # ---- data ------------------------------------------------------------

    @staticmethod
    def _sidebar_entry_key(info):
        """Stable identity shared by sidebar rows and active navigation state."""
        path = str(info.get("path", "") or "")
        if path and "://" not in path:
            return os.path.abspath(path)
        if info.get("is_other_packages_category"):
            return "synthetic:other-packages"
        if info.get("is_native_category"):
            if info.get("is_native_other_category"):
                return "synthetic:native:other"
            relative = str(info.get("native_relative_category") or "").strip("/")
            return "synthetic:native:" + (relative or "root")
        if info.get("is_homebrew_category"):
            return "synthetic:homebrew"
        if info.get("is_nix_category"):
            return "synthetic:nix"
        if info.get("is_aur_category"):
            return "synthetic:aur"
        return f"synthetic:{info.get('id') or info.get('name', '')}"

    def _sidebar_current_key(self):
        info = getattr(self, "current_category_info", None)
        return self._sidebar_entry_key(info) if info else None

    def _sidebar_required_expanded_keys(self):
        """Ancestor branches that must stay open to expose the current category."""
        return {
            self._sidebar_entry_key(info)
            for info in (getattr(self, "navigation_stack", ()) or ())
            if info
        }

    def _sync_sidebar_expanded_path(self):
        """Keep active ancestors open and apply deferred collapses after leaving."""
        required = self._sidebar_required_expanded_keys()
        for key in tuple(self._sidebar_deferred_collapses):
            if key not in required:
                self._sidebar_expanded_keys.discard(key)
                self._sidebar_deferred_collapses.discard(key)
        self._sidebar_expanded_keys.update(required)

    def _sync_sidebar_selection(self):
        """Apply the current-category style without rebuilding category content."""
        current_key = self._sidebar_current_key()
        for child in self._sidebar_box.get_children():
            name = child.get_name() or ""
            prefix = "linuxtoys-sidebar-row-"
            if not name.startswith(prefix):
                continue
            key = name[len(prefix):]
            action = self._sidebar_row_action(child, key)
            if action is None:
                continue
            context = action.get_style_context()
            if key == current_key:
                context.add_class("linuxtoys-sidebar-row-current")
            else:
                context.remove_class("linuxtoys-sidebar-row-current")

    def _sidebar_entries(self):
        """Ordered sidebar entries mirroring the main menu's categories.

        Subcategory rows stay hidden until each ancestor is expanded through
        its disclosure toggle; collapsed categories still advertise children.
        """
        entries = []
        used_keys = set()

        # Root shortcut is useful only while browsing inside the category tree.
        # It is deliberately synthetic so it never participates in cascade
        # expansion or category selection state.
        if getattr(self, "current_category_info", None) is not None:
            entries.append({
                "info": {
                    "id": "sidebar-main-menu",
                    "name": self.translations.get("main_menu", "Main Menu"),
                    "icon": "linuxtoys.svg",
                    "is_sidebar_main_menu": True,
                },
                "depth": 0,
                "key": "synthetic:sidebar-main-menu",
                "has_children": False,
                "expanded": False,
                "ancestors": (),
            })
            used_keys.add("synthetic:sidebar-main-menu")

        cache = (
            self._active_category_cache()
            if hasattr(self, "_active_category_cache")
            else getattr(self, "category_cache", None)
        )
        categories = (
            (cache.get_categories() if cache is not None else None)
            or parser.get_categories(self.translations)
        )
        for category in categories:
            # Root-level scripts (e.g. the system update entry) are not
            # categories and must not appear in the sidebar.
            if category.get("is_script") or category.get("is_create_script"):
                continue
            if package_sources.is_package_source_category(category):
                continue  # aggregated into Other Packages synthetic card
            self._append_sidebar_entry(category, 0, entries, used_keys, ())

        # Synthetic categories, only while they are applicable.
        extra_sources = []
        if homebrew_catalog.enabled():
            extra_sources.append(self._homebrew_category_info())
        if nix_catalog.enabled():
            extra_sources.append(self._nix_category_info())
        if native_catalog.enabled():
            extra_sources.append(self._native_category_info())
        sources = [
            *package_sources.package_source_categories(categories),
            *extra_sources,
        ]
        for category in package_sources.group_package_source_categories(
            sources, self.translations
        ):
            self._append_sidebar_entry(category, 0, entries, used_keys, ())
        return entries

    def _sidebar_subcategories(self, category, depth):
        """File-backed subcategories eligible for rows; [] past the depth cap."""
        if depth >= SIDEBAR_MAX_DEPTH:
            return []
        path = str(category.get("path", "") or "")
        if not path or "://" in path:
            if package_sources.is_other_packages_category(category):
                return package_sources.other_packages_source_infos(
                    category, self.translations
                )
            if category.get("is_native_category"):
                if category.get("is_native_other_category"):
                    return []
                try:
                    return [
                        item
                        for item in self._native_category_items(category)
                        if item.get("is_native_category")
                        and item.get("is_subcategory")
                    ]
                except Exception:
                    logging.exception("Unable to populate Native Packages subcategories")
                    return []
            return []  # synthetic categories have no file-backed children
        try:
            subcategories = parser.get_subcategories_for_category(
                path, self.translations
            )
        except Exception:
            subcategories = []
        return [
            subcategory
            for subcategory in subcategories or []
            if not subcategory.get("is_script")
            and not subcategory.get("is_create_script")
        ]

    def _append_sidebar_entry(self, info, depth, entries, used_keys, ancestors):
        """Append one row plus its descendants, preserving the real tree path."""
        base_key = self._sidebar_entry_key(info)
        key = base_key
        suffix = 0
        while key in used_keys:  # pathological duplicates stay buildable
            suffix += 1
            key = f"{base_key}~{suffix}"
        used_keys.add(key)

        # Collapsed branches only need to advertise whether an expandable row
        # exists; parsing every child category-info.txt on startup cost a
        # noticeable GTK burst. Load child metadata only for expanded branches.
        children = None
        if depth >= SIDEBAR_MAX_DEPTH:
            has_children = False
        elif package_sources.is_other_packages_category(info) or info.get(
            "is_native_category"
        ):
            children = self._sidebar_subcategories(info, depth)
            has_children = bool(children)
        else:
            path = str(info.get("path", "") or "")
            has_children = parser.category_has_visible_subcategories(path)
        expanded = has_children and key in self._sidebar_expanded_keys
        if expanded and children is None:
            children = self._sidebar_subcategories(info, depth)
            has_children = bool(children)
            expanded = has_children

        entries.append({
            "info": info,
            "depth": depth,
            "key": key,
            "has_children": has_children,
            "expanded": expanded,
            "ancestors": tuple(ancestors),
        })
        if expanded:
            child_ancestors = (*ancestors, info)
            for subcategory in children:
                self._append_sidebar_entry(
                    subcategory,
                    depth + 1,
                    entries,
                    used_keys,
                    child_ancestors,
                )

    # ---- build -----------------------------------------------------------

    def _build_sidebar(self):
        """Create the sidebar container and its native rows."""
        self._sidebar_expanded_keys = set()
        self._sidebar_deferred_collapses = set()
        self._sidebar_revealer = Gtk.Revealer()
        self._sidebar_revealer.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_RIGHT
        )
        self._sidebar_revealer.set_transition_duration(SIDEBAR_TRANSITION_MS)
        self._sidebar_revealer.set_reveal_child(False)
        # Overlay child: pinned to the left edge at its natural (drawer) width.
        self._sidebar_revealer.set_halign(Gtk.Align.START)
        self._sidebar_revealer.set_valign(Gtk.Align.FILL)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        # As an overlay child the drawer's width comes from this request and
        # never reserves layout space in the window body.
        scroller.set_size_request(SIDEBAR_WIDTH, -1)
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.get_style_context().add_class("linuxtoys-sidebar")

        self._sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._sidebar_box.set_margin_top(0)
        self._sidebar_box.set_margin_bottom(8)
        scroller.add(self._sidebar_box)
        self._sidebar_revealer.add(scroller)
        self._sidebar_ready = False
        self._sidebar_rows_dirty = True
        self._sidebar_root_by_key = {}
        self._sidebar_refresh_deferred()

    def _refresh_sidebar_rows(self):
        """Rebuild the native rows from the current catalog snapshot."""
        self._sidebar_ready = True
        self._sidebar_rows_dirty = False
        self._sync_sidebar_expanded_path()
        for child in self._sidebar_box.get_children():
            self._sidebar_box.remove(child)

        specs = []
        wiring = []
        # Cache each rendered row's top-level branch. Sidebar navigation can
        # then prune unrelated cascades without reparsing the category tree.
        self._sidebar_root_by_key = {}
        for entry in self._sidebar_entries():
            info = entry["info"]
            ancestors = entry.get("ancestors", ())
            root_info = ancestors[0] if ancestors else info
            self._sidebar_root_by_key[entry["key"]] = self._sidebar_entry_key(root_info)

            icon_value = str(info.get("icon", "") or "").strip()
            if icon_value.startswith("/") and os.path.isfile(icon_value):
                icon_path, icon_name = icon_value, ""
            else:
                icon_path = get_icon_path(icon_value) or "" if icon_value else ""
                icon_name = "" if icon_path else (icon_value or "folder")

            specs.append({
                "key": entry["key"],
                "label": str(info.get("name", "") or ""),
                "icon_path": icon_path,
                "icon_name": icon_name,
                "depth": entry["depth"],
                "has_children": entry["has_children"],
                "expanded": entry["expanded"],
            })
            wiring.append((
                entry["key"],
                info,
                entry["has_children"],
                entry["expanded"],
                entry["ancestors"],
            ))

        rows = gui_rs.build_sidebar(self._sidebar_box, specs)
        for key, info, has_children, expanded, ancestors in wiring:
            row = rows.get(key)
            if row is None:
                continue
            action = self._sidebar_row_action(row, key)
            if action is not None:
                action.connect(
                    "clicked", self._on_sidebar_row_clicked, info, ancestors
                )
            if not has_children:
                continue
            toggle = self._sidebar_row_toggle(row, key)
            if toggle is not None:
                toggle.set_tooltip_text(
                    self.translations.get(
                        "sidebar_collapse" if expanded else "sidebar_expand",
                        "Collapse" if expanded else "Expand",
                    )
                )
                toggle.connect("clicked", self._on_sidebar_expand_toggled, key)
        self._sync_sidebar_selection()

    def _sidebar_rows_visible_preferred(self):
        """Whether sidebar rows are worth rebuilding during navigation."""
        revealer = getattr(self, "_sidebar_revealer", None)
        try:
            if revealer is not None and revealer.get_reveal_child():
                return True
        except Exception:
            pass
        if not getattr(self, "_sidebar_preferred", False):
            return False
        width = self._sidebar_window_width()
        return width == 0 or width >= SIDEBAR_MIN_WINDOW_WIDTH

    def _sidebar_refresh_deferred(self):
        """Mark hidden sidebar rows stale instead of parsing on a category click."""
        if self._sidebar_rows_visible_preferred():
            self._refresh_sidebar_rows()
        else:
            self._sidebar_rows_dirty = True
        return False

    def _sidebar_main_menu_key(self):
        return "synthetic:sidebar-main-menu"

    def _sidebar_main_menu_row(self):
        prefix = "linuxtoys-sidebar-row-"
        wanted = f"{prefix}{self._sidebar_main_menu_key()}"
        for child in self._sidebar_box.get_children():
            if child.get_name() == wanted:
                return child
        return None

    def _set_sidebar_main_menu_row(self, visible):
        """Add or remove only the contextual Main Menu row in place.

        Root<->category crossings only change this one synthetic row. A full
        _refresh_sidebar_rows() would reparse every root category's subcategory
        metadata on the category click; insert/remove the native row instead.
        """
        key = self._sidebar_main_menu_key()
        existing = self._sidebar_main_menu_row()
        if visible:
            if existing is not None:
                return
            info = {
                "id": "sidebar-main-menu",
                "name": self.translations.get("main_menu", "Main Menu"),
                "icon": "linuxtoys.svg",
                "is_sidebar_main_menu": True,
            }
            icon_value = str(info.get("icon") or "").strip()
            icon_path = get_icon_path(icon_value) or "" if icon_value else ""
            icon_name = "" if icon_path else (icon_value or "folder")
            spec = {
                "key": key,
                "label": str(info.get("name") or ""),
                "icon_path": icon_path,
                "icon_name": icon_name,
                "depth": 0,
                "has_children": False,
                "expanded": False,
            }
            temp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            try:
                rows = gui_rs.build_sidebar(temp_box, [spec])
            except Exception:
                self._sidebar_rows_dirty = True
                return
            row = rows.get(key)
            if row is None:
                self._sidebar_rows_dirty = True
                return
            temp_box.remove(row)
            self._sidebar_box.pack_start(row, False, False, 0)
            self._sidebar_box.reorder_child(row, 0)
            self._sidebar_root_by_key[key] = key
            action = self._sidebar_row_action(row, key)
            if action is not None:
                action.connect(
                    "clicked", self._on_sidebar_row_clicked, info, ()
                )
        elif existing is not None:
            self._sidebar_box.remove(existing)
            existing.destroy()
            self._sidebar_root_by_key.pop(key, None)

    def _ensure_sidebar_rows(self):
        """Build the rows when needed, including after hidden refreshes."""
        if (
            not getattr(self, "_sidebar_ready", True)
            or getattr(self, "_sidebar_rows_dirty", False)
        ):
            # The startup publication eagerly calls this; building the drawer
            # while it is hidden (or too narrow to show) adds a native GTK
            # burst before the menu fades in. Keep the rows stale and build
            # them when the drawer actually opens.
            if not self._sidebar_rows_visible_preferred():
                self._sidebar_rows_dirty = True
                return None
            self._refresh_sidebar_rows()
        return None

    @staticmethod
    def _sidebar_row_named_child(row, wanted):
        for child in row.get_children():
            if child.get_name() == wanted:
                return child
        return None

    @classmethod
    def _sidebar_row_action(cls, row, key):
        return cls._sidebar_row_named_child(
            row, f"linuxtoys-sidebar-action-{key}"
        )

    @classmethod
    def _sidebar_row_toggle(cls, row, key):
        return cls._sidebar_row_named_child(
            row, f"linuxtoys-sidebar-toggle-{key}"
        )

    # ---- navigation ------------------------------------------------------

    def _on_sidebar_row_clicked(self, _button, info, ancestors):
        if info.get("is_sidebar_main_menu"):
            if getattr(self, "search_active", False):
                self._clear_search_results()
            self.show_categories_view()
            return

        # Clicking the already-visible category is a selection operation, not
        # navigation: do not rebuild its page or duplicate navigation history.
        if self._sidebar_entry_key(info) == self._sidebar_current_key():
            return
        if getattr(self, "search_active", False):
            self._clear_search_results()

        # Record the destination branch using the row metadata cached during
        # the last sidebar build. Avoid calling _sidebar_entries() here: that
        # reparses subcategory files synchronously on every sidebar click and
        # made sidebar navigation noticeably slower than card navigation.
        destination_root = ancestors[0] if ancestors else info
        destination_root_key = self._sidebar_entry_key(destination_root)
        self._sidebar_pending_root_key = destination_root_key

        # The actual ancestor chain is consumed by show_scripts_view() when the
        # destination page becomes current.
        self._sidebar_navigation_path = [dict(item) for item in ancestors]
        try:
            self._activate_category_info(info)
        finally:
            # Reboot-gate cancellation or another early return must not leak a
            # stale path into the next non-sidebar navigation.
            self._sidebar_navigation_path = None

    def _on_sidebar_expand_toggled(self, _button, key):
        """Show or hide one category's subcategory rows."""
        required = self._sidebar_required_expanded_keys()
        if key in required and key in self._sidebar_expanded_keys:
            # Keep the active path visible, but remember a collapse request
            # until navigation leaves this branch.
            if key in self._sidebar_deferred_collapses:
                self._sidebar_deferred_collapses.discard(key)
            else:
                self._sidebar_deferred_collapses.add(key)
        elif key in self._sidebar_expanded_keys:
            self._sidebar_expanded_keys.discard(key)
            self._sidebar_deferred_collapses.discard(key)
        else:
            self._sidebar_expanded_keys.add(key)
            self._sidebar_deferred_collapses.discard(key)
        self._refresh_sidebar_rows()

    def _refresh_sidebar_translations(self):
        """Re-translate visible sidebar rows in place after a locale switch.

        A full _refresh_sidebar_rows() rebuild would synchronously reparse
        every root category's subcategory files on the UI thread and stalled
        the language transaction. A locale switch never changes category
        structure, so only translated strings are touched: root names come
        from one parser pass (the same cost the root menu refresh already
        pays) and only expanded branches are reparsed for descendants, since
        collapsed branches render no rows.
        """
        if getattr(self, "_sidebar_revealer", None) is None:
            return
        self.sidebar_toggle_button.set_tooltip_text(
            self.translations.get("sidebar_toggle", "Toggle category sidebar")
        )
        names = self._sidebar_translated_names()
        prefix = "linuxtoys-sidebar-row-"
        for child in self._sidebar_box.get_children():
            name = child.get_name() or ""
            if not name.startswith(prefix):
                continue
            key = name[len(prefix):]
            label = self._sidebar_row_label(child)
            if label is not None:
                text = names.get(key)
                if text:
                    label.set_text(text)
            toggle = self._sidebar_row_toggle(child, key)
            if toggle is not None:
                expanded = key in self._sidebar_expanded_keys
                toggle.set_tooltip_text(
                    self.translations.get(
                        "sidebar_collapse" if expanded else "sidebar_expand",
                        "Collapse" if expanded else "Expand",
                    )
                )

    def _sidebar_translated_names(self):
        """Fresh-locale row names keyed by row identity.

        Only covers rows that can currently exist: roots always, descendants
        solely within expanded branches — reparsing collapsed branches would
        pay synchronous parser work for rows that are not rendered.
        """
        names = {
            "synthetic:sidebar-main-menu": str(
                self.translations.get("main_menu", "Main Menu")
            ),
        }

        def absorb(info, depth, parse_children):
            key = self._sidebar_entry_key(info)
            names[key] = str(info.get("name", "") or "")
            if not parse_children or depth >= SIDEBAR_MAX_DEPTH:
                return
            for subcategory in self._sidebar_subcategories(info, depth):
                absorb(
                    subcategory,
                    depth + 1,
                    self._sidebar_entry_key(subcategory)
                    in self._sidebar_expanded_keys,
                )

        categories = parser.get_categories(self.translations)
        for category in categories:
            if category.get("is_script") or category.get("is_create_script"):
                continue
            if package_sources.is_package_source_category(category):
                continue  # names come from the aggregated source list below
            absorb(
                category,
                0,
                self._sidebar_entry_key(category) in self._sidebar_expanded_keys,
            )
        extra_sources = []
        if homebrew_catalog.enabled():
            extra_sources.append(self._homebrew_category_info())
        if nix_catalog.enabled():
            extra_sources.append(self._nix_category_info())
        if native_catalog.enabled():
            extra_sources.append(self._native_category_info())
        sources = [
            *package_sources.package_source_categories(categories),
            *extra_sources,
        ]
        for info in package_sources.group_package_source_categories(
            sources, self.translations
        ):
            absorb(
                info,
                0,
                self._sidebar_entry_key(info) in self._sidebar_expanded_keys,
            )
        return names

    @classmethod
    def _sidebar_row_label(cls, row):
        """The name label inside a row's action button."""
        action = None
        for child in row.get_children():
            name = child.get_name() or ""
            if name.startswith("linuxtoys-sidebar-action-"):
                action = child
                break
        if action is None:
            return None
        stack = [action]
        while stack:
            widget = stack.pop()
            if isinstance(widget, Gtk.Label):
                return widget
            if isinstance(widget, Gtk.Container):
                stack.extend(widget.get_children())
        return None

    # ---- visibility state ------------------------------------------------

    def _main_stack_view_excluded(self):
        name = self.main_stack.get_visible_child_name() or ""
        return (
            name in SIDEBAR_EXCLUDED_VIEWS or name.startswith("app_page_refresh_")
        )

    def _sidebar_window_width(self):
        """Current window width; overridable for tests."""
        return self.get_allocated_width()

    @staticmethod
    def _stack_child_view_name(child):
        """Stack page name of a child (widget name as fallback)."""
        try:
            name = child.get_parent().child_get(child, "name")
        except Exception:
            name = None
        if isinstance(name, (list, tuple)):  # PyGObject child_get quirk
            name = name[0] if name else None
        return name or child.get_name() or ""

    def _sidebar_offset_children(self):
        """Sidebar-capable stack children: the per-child inverse of
        _main_stack_view_excluded(), so offsetting stays consistent with the
        view-driven visibility rule from one single list."""
        for child in self.main_stack.get_children():
            name = self._stack_child_view_name(child)
            if name in SIDEBAR_EXCLUDED_VIEWS or name.startswith(
                "app_page_refresh_"
            ):
                continue
            yield child

    def _set_sidebar_content_offset(self, reserved, freeze_open_views=False):
        """Reserve drawer width on capable views, never as a layout sibling.

        The offset margin lives on each capable child instead of the stack:
        a view-driven close then freezes the open-era views at drawer width
        (freeze_open_views) so the outgoing page keeps its layout for the
        whole exit slide, while the excluded destination — which never
        carries a margin — renders full width from its first frame.
        """
        offset = SIDEBAR_WIDTH if reserved else 0
        changed = False
        for child in self._sidebar_offset_children():
            if freeze_open_views and child.get_margin_start() == SIDEBAR_WIDTH:
                continue
            if child.get_margin_start() != offset:
                child.set_margin_start(offset)
                changed = True
        if changed:
            self.main_stack.queue_resize()

    def _cancel_frozen_offset_release(self):
        source = getattr(self, "_sidebar_offset_release_id", None)
        if source is not None:
            GLib.source_remove(source)
            self._sidebar_offset_release_id = None

    def _release_frozen_offsets(self):
        """Release the drawer-width margins kept for an exit slide."""
        self._sidebar_offset_release_id = None
        # A quick reopen may have happened meanwhile. Never release reserved
        # space underneath an open/reopening drawer.
        if not self._sidebar_revealer.get_reveal_child():
            self._set_sidebar_content_offset(False)
            self._notify_utility_sidebar_layout_changed()
        return False

    def _cancel_sidebar_release(self):
        source = getattr(self, "_sidebar_release_timer", None)
        if source is not None:
            GLib.source_remove(source)
            self._sidebar_release_timer = None

    def _finish_sidebar_hide(self):
        self._sidebar_release_timer = None
        # A quick reopen may happen before the close animation finishes. Never
        # release its reserved space underneath an open/reopening drawer.
        if not self._sidebar_revealer.get_reveal_child():
            self._set_sidebar_content_offset(False)
            self._notify_utility_sidebar_layout_changed()
        return False

    def _notify_utility_sidebar_layout_changed(self):
        hook = getattr(self, "_on_left_sidebar_layout_changed", None)
        if hook:
            hook()

    def _set_sidebar_open(self, open_, release_immediately=False):
        """Change drawer visibility with one content reflow per operation."""
        self._cancel_sidebar_release()
        self._cancel_frozen_offset_release()
        if open_:
            # Shrink the capable content once, then animate the overlay into
            # the space.
            self._set_sidebar_content_offset(True)
            self._sidebar_revealer.set_reveal_child(True)
            self._notify_utility_sidebar_layout_changed()
            return

        self._sidebar_revealer.set_reveal_child(False)
        self._notify_utility_sidebar_layout_changed()
        if release_immediately:
            # View-driven close (navigation into a sidebar-excluded view).
            # The destination never carries the offset margin, so it lays
            # out full width for its entire stack slide; the open-era views
            # keep their margin frozen so the outgoing page does not reflow
            # under the retracting sidebar while it animates out. Frozen
            # margins are released once the stack transition is over.
            self._set_sidebar_content_offset(False, freeze_open_views=True)
            self._sidebar_offset_release_id = GLib.timeout_add(
                self.main_stack.get_transition_duration()
                + SIDEBAR_FROZEN_RELEASE_SLACK_MS,
                self._release_frozen_offsets,
            )
            return

        # Toggle-driven close: keep the content reserved while the drawer
        # slides away. Expanding it only after the transition avoids walking
        # responsive layouts through intermediate widths during the animation.
        self._sidebar_release_timer = GLib.timeout_add(
            SIDEBAR_TRANSITION_MS, self._finish_sidebar_hide
        )

    def _apply_sidebar_state(self, view_driven=False):
        """Apply preference + view context + width guard to the sidebar.

        view_driven marks syncs triggered by main_stack navigation; those
        releases must not wait for the drawer animation (see
        _set_sidebar_open).
        """
        width = self._sidebar_window_width()
        width_ok = width == 0 or width >= SIDEBAR_MIN_WINDOW_WIDTH
        excluded = self._main_stack_view_excluded()
        open_allowed = width_ok and not excluded and self._sidebar_preferred

        # A drawer restored as preferred may not have been built yet if the
        # window was too narrow at startup; build its rows before it opens.
        # During the startup transition the parser-publication idle owns the
        # initial build (with the category cache available); later openings
        # rebuild here first so the drawer never reveals an empty box.
        if (
            open_allowed
            and width > 0
            and getattr(self, "_categories_startup_transition_complete", True)
            and not self._sidebar_revealer.get_reveal_child()
        ):
            self._ensure_sidebar_rows()

        # set_active() re-enters the toggle handler; flag the sync so the
        # programmatic state write never overwrites the stored preference.
        self._sidebar_updating = True
        try:
            self._set_sidebar_open(
                open_allowed,
                release_immediately=view_driven and not open_allowed,
            )
            self.sidebar_toggle_button.set_active(open_allowed)
            # Width-driven hide only. Deliberately NOT view-driven: flipping
            # header-bar children during stack transitions interfered with
            # slide allocations in the previous column layout.
            self.sidebar_toggle_button.set_visible(width_ok)
        finally:
            self._sidebar_updating = False

    def _on_sidebar_toggle_clicked(self, button):
        if getattr(self, "_sidebar_updating", False):
            return  # programmatic sync from _apply_sidebar_state, not a user action
        self._sidebar_preferred = bool(button.get_active())
        self._ensure_sidebar_rows()
        self._save_window_state()
        self._apply_sidebar_state()

    def _on_main_stack_view_changed(self, *_args):
        # The visible-child notify fires before the stack transition's first
        # frame, so a view-driven release lets the destination ignore the
        # drawer for layout from the very start of the slide.
        self._apply_sidebar_state(view_driven=True)
        if self._main_stack_view_excluded():
            dismiss = getattr(self, "_dismiss_utility_sidebar_for_excluded_view", None)
            if dismiss:
                dismiss()
        self._notify_utility_sidebar_layout_changed()
        self._sync_search_filter_button()
        # current_category_info is updated by navigation before the destination
        # becomes visible. Besides expansion changes, crossing the root/category
        # boundary changes the row set itself because Main Menu is contextual.
        before = set(self._sidebar_expanded_keys)
        self._sync_sidebar_expanded_path()

        # A sidebar jump may cross top-level branches. Apply that cleanup only
        # after navigation_stack has changed, so deferred collapses retain their
        # original semantics and the old active path cannot be re-opened.
        pending_root = getattr(self, "_sidebar_pending_root_key", None)
        if pending_root is not None:
            self._sidebar_pending_root_key = None
            required = self._sidebar_required_expanded_keys()
            keep = required | {
                key
                for key in self._sidebar_expanded_keys
                if self._sidebar_root_by_key.get(key) == pending_root
            }
            self._sidebar_expanded_keys.intersection_update(keep)
            self._sidebar_deferred_collapses.intersection_update(keep)

        wants_main_menu = getattr(self, "current_category_info", None) is not None
        has_main_menu = any(
            child.get_name() == "linuxtoys-sidebar-row-synthetic:sidebar-main-menu"
            for child in self._sidebar_box.get_children()
        )

        if before != self._sidebar_expanded_keys or wants_main_menu != has_main_menu:
            if not self._sidebar_rows_visible_preferred():
                # Building every row (and its subcategory files) while the
                # drawer is hidden only competes with the category click. Mark
                # stale and rebuild the first time the sidebar is opened.
                self._sidebar_rows_dirty = True
            elif (
                before == self._sidebar_expanded_keys
                and getattr(self, "_sidebar_ready", False)
                and not getattr(self, "_sidebar_rows_dirty", False)
            ):
                # Root<->category crossings only toggle the contextual Main
                # Menu row; avoid reparsing the whole category tree.
                self._set_sidebar_main_menu_row(wants_main_menu)
                self._sync_sidebar_selection()
            else:
                self._refresh_sidebar_rows()
        elif self._sidebar_rows_visible_preferred():
            self._sync_sidebar_selection()

        # Any AppStream publication held back during the previous view is now
        # entering its destination; rebuild that surface after the transition
        # completes instead of during the click on the next view.
        self._flush_deferred_catalog_refresh()

    def _on_window_size_for_sidebar(self, _window, allocation):
        hook = getattr(self, "_on_window_resize_for_utility_sidebar", None)
        if hook:
            hook(allocation)
        width_ok = allocation.width >= SIDEBAR_MIN_WINDOW_WIDTH
        if width_ok != getattr(self, "_sidebar_width_ok_last", None):
            self._sidebar_width_ok_last = width_ok
            self._apply_sidebar_state()
        return False