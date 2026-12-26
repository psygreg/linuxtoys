"""Right-side overlay drawer for utility views (queue and installed features).

The drawer floats over the browsing grids. Geometry decisions are driven by
the largest mapped flowbox in the visible stack page, so each search-result
group shares the same column math.
"""

from .gtk_common import GLib, Gdk, Gtk

UTILITY_SIDEBAR_TRANSITION_MS = 180
UTILITY_SIDEBAR_REFRESH_DEBOUNCE_MS = 320
UTILITY_SIDEBAR_PENDING_RESIZE_MS = 100


class UtilitySidebarCtl:
    # ---- lifecycle --------------------------------------------------------

    def _build_utility_sidebar(self):
        """Create the right-hand overlay drawer and reset its state."""
        self._utility_sidebar_revealer = Gtk.Revealer()
        self._utility_sidebar_revealer.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_LEFT
        )
        self._utility_sidebar_revealer.set_transition_duration(
            UTILITY_SIDEBAR_TRANSITION_MS
        )
        self._utility_sidebar_revealer.set_halign(Gtk.Align.END)
        self._utility_sidebar_revealer.set_valign(Gtk.Align.FILL)
        self._utility_sidebar_revealer.set_reveal_child(False)

        self._utility_sidebar_container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL
        )
        self._utility_sidebar_container.set_vexpand(True)
        self._utility_sidebar_container.get_style_context().add_class(
            "utility-sidebar"
        )
        self._utility_sidebar_revealer.add(self._utility_sidebar_container)

        self._utility_sidebar_kind = None
        self._utility_sidebar_view = None
        self._utility_sidebar_width = 0
        self._utility_sidebar_refresh_timer = None
        self._utility_sidebar_last_resize_allocation = None
        self._utility_sidebar_destroy_timer = None
        self._window_outer_overlay.add_overlay(self._utility_sidebar_revealer)

    def _utility_sidebar_active_kind(self):
        return self._utility_sidebar_kind

    def _utility_sidebar_is_open(self):
        return self._utility_sidebar_kind is not None

    def _utility_sidebar_get_view(self):
        return self._utility_sidebar_view

    # ---- eligibility and refresh -----------------------------------------

    def _utility_sidebar_can_open(self):
        if self._main_stack_view_excluded():
            return False
        name = self.main_stack.get_visible_child_name() or ""
        if name in ("installed_features", "appstream_queue"):
            return False
        columns, _ = self._utility_sidebar_metrics()
        return columns is not None and columns >= 3

    def _show_utility_sidebar(self, kind, view):
        """Replace any current drawer content and slide the new view in."""
        self._cancel_utility_sidebar_refresh()
        if not self._utility_sidebar_can_open():
            return False
        timer = self._utility_sidebar_destroy_timer
        if timer is not None:
            GLib.source_remove(timer)
            self._utility_sidebar_destroy_timer = None

        for child in self._utility_sidebar_container.get_children():
            self._utility_sidebar_container.remove(child)
            child.destroy()

        self._utility_sidebar_kind = kind
        self._utility_sidebar_view = view
        view.set_hexpand(True)
        view.set_vexpand(True)
        self._utility_sidebar_container.pack_start(view, True, True, 0)
        view.show_all()
        self._utility_sidebar_container.show()
        self._utility_sidebar_revealer.show()

        cb = getattr(self, "_pause_utility_sidebar_content_generation", None)
        if cb:
            cb()

        columns, width = self._utility_sidebar_metrics()
        if columns is None or width <= 0:
            window_width = self.get_allocated_width()
            width = max(120, min(480, window_width // 4))
        self._utility_sidebar_width = width
        self._utility_sidebar_container.set_size_request(width, -1)
        self._utility_sidebar_revealer.set_reveal_child(True)
        return True

    def _close_utility_sidebar(self):
        """Start the exit slide, keeping the outgoing view until it finishes."""
        self._cancel_utility_sidebar_refresh()
        if not self._utility_sidebar_is_open():
            return

        self._utility_sidebar_kind = None
        self._utility_sidebar_view = None
        self._utility_sidebar_revealer.set_reveal_child(False)

        cb = getattr(self, "_resume_utility_sidebar_content_generation", None)
        if cb:
            cb()

        old_view = self._utility_sidebar_container.get_children()
        if not old_view:
            return
        old_view = old_view[-1]

        def finish():
            self._utility_sidebar_destroy_timer = None
            if self._utility_sidebar_view is not None:
                return False
            if old_view.get_parent() is self._utility_sidebar_container:
                self._utility_sidebar_container.remove(old_view)
                old_view.destroy()
            return False

        self._utility_sidebar_destroy_timer = GLib.timeout_add(
            UTILITY_SIDEBAR_TRANSITION_MS, finish
        )

    def _cancel_utility_sidebar_refresh(self):
        timer = self._utility_sidebar_refresh_timer
        if timer is not None:
            GLib.source_remove(timer)
            self._utility_sidebar_refresh_timer = None

    def _schedule_utility_sidebar_refresh(self):
        self._cancel_utility_sidebar_refresh()
        self._utility_sidebar_refresh_timer = GLib.timeout_add(
            UTILITY_SIDEBAR_REFRESH_DEBOUNCE_MS,
            self._refresh_utility_sidebar,
        )

    def _on_left_sidebar_layout_changed(self):
        if not self._utility_sidebar_is_open():
            return
        self._schedule_utility_sidebar_refresh()

    def _utility_full_view_kind(self):
        name = self.main_stack.get_visible_child_name() or ""
        if name in ("installed_features", "appstream_queue"):
            return name
        return ""

    def _on_window_resize_for_utility_sidebar(self, allocation):
        if not self._utility_sidebar_is_open() and not self._utility_full_view_kind():
            return
        if hasattr(allocation, "width"):
            size = (allocation.width, allocation.height)
        else:
            size = tuple(allocation)[:2]
        if size == self._utility_sidebar_last_resize_allocation:
            return
        self._utility_sidebar_last_resize_allocation = size
        self._schedule_utility_sidebar_refresh()

    def _refresh_utility_sidebar(self):
        self._utility_sidebar_refresh_timer = None
        if getattr(self, "_window_resize_pending", False):
            self._utility_sidebar_refresh_timer = GLib.timeout_add(
                UTILITY_SIDEBAR_PENDING_RESIZE_MS,
                self._refresh_utility_sidebar,
            )
            return False

        if not self._utility_sidebar_is_open():
            self._maybe_promote_utility_full_view()
            return False

        columns, width = self._utility_sidebar_metrics()
        if columns is None:
            return False
        if columns < 3 or width <= 0:
            cb = getattr(self, "_on_utility_sidebar_layout_ineligible", None)
            if cb:
                cb(self._utility_sidebar_kind)
            return False
        if width != self._utility_sidebar_width:
            self._utility_sidebar_width = width
            self._utility_sidebar_container.set_size_request(width, -1)
        return False

    def _full_view_origin_child(self, kind):
        attr = (
            "_installed_features_prev"
            if kind == "installed_features"
            else "_appstream_queue_prev"
        )
        prev = getattr(self, attr, None)
        if not isinstance(prev, dict):
            return None
        child = prev.get("child")
        if child is None:
            return None
        from .window_sidebar import SIDEBAR_EXCLUDED_VIEWS

        name = self._stack_child_view_name(child)
        if name in SIDEBAR_EXCLUDED_VIEWS or name.startswith("app_page_refresh_"):
            return None
        return child

    def _metrics_for_hidden_child(self, child):
        """Measure a retained stack page at the current stack size.

        A hidden Gtk.Stack child keeps its old allocation; allocate it to the
        settled stack rectangle first so column math matches the new window
        width without flashing the page on screen.
        """
        width = self.main_stack.get_allocated_width()
        height = self.main_stack.get_allocated_height()
        if width <= 1 or height <= 1:
            return None, 0
        allocation = Gdk.Rectangle()
        allocation.x = 0
        allocation.y = 0
        allocation.width = width
        allocation.height = height
        try:
            child.size_allocate(allocation)
        except Exception:
            return None, 0
        return self._utility_sidebar_metrics(root=child, mapped_only=False)

    def _maybe_promote_utility_full_view(self):
        kind = self._utility_full_view_kind()
        if not kind:
            return False
        origin = self._full_view_origin_child(kind)
        if origin is None:
            return False
        columns, _width = self._metrics_for_hidden_child(origin)
        if columns is None or columns < 3:
            return False
        cb = getattr(self, "_on_utility_full_view_layout_eligible", None)
        if cb:
            return bool(cb(kind))
        return False

    # ---- geometry ---------------------------------------------------------

    @staticmethod
    def _utility_widget_mapped(widget):
        """Prefer mapping; fall back to visibility for test doubles only."""
        try:
            return bool(widget.get_mapped())
        except Exception:
            return bool(widget.get_visible())

    def _utility_largest_flowbox(self, root, mapped_only=True):
        best = None
        best_area = 0
        seen = set()
        candidates = [root]
        while candidates:
            widget = candidates.pop()
            # PyGObject creates temporary wrapper objects while walking a
            # GObject tree, so ``id(widget)`` can be reused after a wrapper is
            # collected and would skip live subtrees. GObject hashes identify
            # the underlying instance instead.
            identity = hash(widget)
            if identity in seen:
                continue
            seen.add(identity)
            if isinstance(widget, Gtk.FlowBox):
                box_width = widget.get_allocated_width()
                box_height = widget.get_allocated_height()
                if (
                    (not mapped_only or self._utility_widget_mapped(widget))
                    and box_width > 1
                    and box_height > 1
                ):
                    area = box_width * box_height
                    if area > best_area:
                        best, best_area = widget, area
            get_children = getattr(widget, "get_children", None)
            if get_children is not None:
                candidates.extend(get_children())
        return best

    def _utility_sidebar_min_card_width(self, flowbox, mapped_only=True):
        first_child = None
        for child in flowbox.get_children():
            if (
                (not mapped_only or self._utility_widget_mapped(child))
                and child.get_allocated_width() > 1
                and child.get_allocated_height() > 1
            ):
                first_child = child
                break
        if first_child is None:
            return 280
        # Homogeneous FlowBoxes allocate each child to its full grid cell, so the
        # allocation reflects the current column pitch. The minimum width from
        # measure() can be much smaller than the actual cell and would overstate
        # the column count.
        return max(1, int(first_child.get_allocated_width()))

    def _utility_sidebar_metrics(self, root=None, mapped_only=True):
        """Return (effective columns, one-column width) for the active grid."""
        visible = root if root is not None else self.main_stack.get_visible_child()
        if visible is None:
            return None, 0

        flowbox = self._utility_largest_flowbox(visible, mapped_only=mapped_only)
        if flowbox is None:
            return None, 0

        available = (
            flowbox.get_allocated_width()
            - flowbox.get_margin_left()
            - flowbox.get_margin_right()
        )
        if available <= 1:
            return None, 0
        spacing = max(0, int(flowbox.get_column_spacing() or 0))

        rows = {}
        for child in flowbox.get_children():
            if (
                (mapped_only and not self._utility_widget_mapped(child))
                or child.get_allocated_width() <= 1
                or child.get_allocated_height() <= 1
            ):
                continue
            allocation = child.get_allocation()
            rows[allocation.y] = rows.get(allocation.y, 0) + 1
        row_columns = max(rows.values()) if rows else 0

        min_card_width = self._utility_sidebar_min_card_width(
            flowbox, mapped_only=mapped_only
        )
        columns_by_width = max(
            1, round((available + spacing) / (min_card_width + spacing))
        )
        columns = max(row_columns, columns_by_width)
        max_per_line = flowbox.get_max_children_per_line()
        if max_per_line > 0:
            columns = min(columns, max_per_line)
        if columns <= 0:
            return None, 0

        # Include the grid's right margin so a right-flush overlay covers the
        # rightmost column completely instead of stopping short of its edge.
        column_width = round((available + spacing) / columns)
        column_width = max(120, column_width + flowbox.get_margin_right())
        return int(columns), int(column_width)
