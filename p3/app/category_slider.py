"""Category-page top-10 slider of popular, not-yet-installed applications."""

import os

from .gtk_common import Gdk, GLib, Gtk
from .featured_big_card import is_big_card_eligible, scroll_wheel_step
from .popularity import apply_review_scores, review_subscore


CATEGORY_SLIDER_LIMIT = 10
CATEGORY_SLIDER_INTERVAL_SECONDS = 5
SLIDER_CARD_HEIGHT = 320
CATEGORY_SLIDER_VIEWPORT_STEP = 600
CATEGORY_SLIDER_GRADIENT_LEAD = CATEGORY_SLIDER_VIEWPORT_STEP // 2
MAX_CATEGORY_SLIDER_COUNT = 5
CATEGORY_SLIDER_MAX_ITEMS = CATEGORY_SLIDER_LIMIT * MAX_CATEGORY_SLIDER_COUNT


def supports_category_slider(category_info) -> bool:
    """Whether a category is a real folder with a top-10 slider."""
    if not isinstance(category_info, dict):
        return False
    path = str(category_info.get("path") or "").strip()
    if not path:
        return False
    pseudo_flags = (
        "is_aur_category",
        "is_homebrew_category",
        "is_native_category",
        "is_nix_category",
        "is_other_packages_category",
        "is_linuxtoys_specials",
        "is_linuxtoys_specials_category",
        "is_sidebar_main_menu",
        "is_create_script",
        "is_script",
    )
    if any(category_info.get(flag) for flag in pseudo_flags):
        return False
    uri_schemes = (
        "aur://",
        "homebrew://",
        "native://",
        "nix://",
        "otherpackages://",
        "specials://",
        "appstream://",
    )
    if path.lower().startswith(uri_schemes):
        return False
    local_scripts = os.path.normpath(
        os.path.join(os.path.expanduser("~"), ".local", "linuxtoys", "scripts")
    )
    if os.path.normpath(path) == local_scripts:
        return False
    return True


def slider_item_identity(item) -> str:
    """Stable identity used to break popularity ties deterministically."""
    for key in ("appstream_id", "id", "path", "script", "name"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return f"{key}:{value}"
    return ""


def slider_popularity_key(item) -> tuple:
    """Sort key ranking rated cards first, then by descending score."""
    score = review_subscore(item)
    return (
        0 if score is not None else 1,
        -(score or 0),
        slider_item_identity(item).casefold(),
    )


def select_slider_items(items, is_installed, limit=CATEGORY_SLIDER_LIMIT) -> list:
    """Pick the most popular eligible, uninstalled cards for a slider."""
    items = [item for item in (items or ()) if isinstance(item, dict)]
    if not items:
        return []
    apply_review_scores(items)
    candidates = [item for item in items if is_big_card_eligible(item)]
    if not candidates:
        return []
    candidates.sort(key=slider_popularity_key)
    installed = is_installed if callable(is_installed) else (lambda item: False)
    limit = max(0, int(limit))
    if limit == 0:
        return []
    selected = []
    for item in candidates:
        if installed(item):
            continue
        selected.append(item)
        if len(selected) >= limit:
            break
    return selected


def slider_count_for_width(width) -> int:
    """Nearest 600px viewport step; the half-step lead spawns panes early."""
    try:
        count = (
            int(width) + CATEGORY_SLIDER_GRADIENT_LEAD
        ) // CATEGORY_SLIDER_VIEWPORT_STEP
    except (TypeError, ValueError, OverflowError):
        return 1
    return max(1, min(MAX_CATEGORY_SLIDER_COUNT, count))


def max_slider_selection_limit() -> int:
    return CATEGORY_SLIDER_MAX_ITEMS


def partition_slider_items(items, count) -> list[list]:
    """Distribute items round-robin into non-empty, ordered buckets."""
    items = list(items or ())
    if not items:
        return []
    try:
        requested = int(count)
    except (TypeError, ValueError, OverflowError):
        requested = 1
    if requested <= 0:
        return []
    count = min(requested, len(items))
    buckets = [[] for _ in range(count)]
    for index, item in enumerate(items):
        buckets[index % count].append(item)
    return buckets


class CategorySlider(Gtk.EventBox):
    """Auto-cycling stack of the most popular apps in one category."""

    _TRANSITION_DURATION_MS = 220
    _EVICTION_SLACK_MS = 60

    def __init__(self, translations=None, card_factory=None):
        super().__init__()
        self.set_hexpand(True)
        self._root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._root.set_hexpand(True)
        self.add(self._root)
        self.get_style_context().add_class("linuxtoys-category-slider")
        self.add_events(
            Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
        )
        self.connect("enter-notify-event", self._on_pointer_enter)
        self.connect("leave-notify-event", self._on_pointer_leave)
        self.connect("scroll-event", self._on_scroll)
        self._translations = translations or {}
        self._card_factory = card_factory
        self._items = []
        self._cards = {}
        self._missing_cards = set()
        self._index = 0
        self._generation = 0
        self._timer_id = None
        self._eviction_timer_id = None
        self._prefetch_idle_id = None
        self._hovered = False
        self._destroyed = False

        self._prev_button = Gtk.Button(label="‹")
        self._prev_button.set_valign(Gtk.Align.CENTER)
        self._prev_button.get_style_context().add_class(
            "linuxtoys-category-slider-nav"
        )
        self._prev_button.set_tooltip_text(
            self._translations.get("app_page_previous_screenshot", "Previous screenshot")
        )
        self._prev_button.connect("clicked", self._on_nav_clicked, -1)

        self._next_button = Gtk.Button(label="›")
        self._next_button.set_valign(Gtk.Align.CENTER)
        self._next_button.get_style_context().add_class(
            "linuxtoys-category-slider-nav"
        )
        self._next_button.set_tooltip_text(
            self._translations.get("app_page_next_screenshot", "Next screenshot")
        )
        self._next_button.connect("clicked", self._on_nav_clicked, 1)

        self._stack = Gtk.Stack()
        self._stack.set_hexpand(True)
        self._stack.set_vexpand(False)
        self._stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT)
        self._stack.set_transition_duration(self._TRANSITION_DURATION_MS)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        row.set_hexpand(True)
        row.pack_start(self._prev_button, False, False, 0)
        row.pack_start(self._stack, True, True, 0)
        row.pack_start(self._next_button, False, False, 0)
        self._root.pack_start(row, False, True, 0)

        self._counter = Gtk.Label(label="0 / 0")
        self._counter.set_halign(Gtk.Align.CENTER)
        self._counter.get_style_context().add_class(
            "linuxtoys-category-slider-counter"
        )
        self._root.pack_start(self._counter, False, False, 0)

        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)
        self.connect("destroy", self._on_destroy)
        self._update_chrome()

    def set_items(self, items):
        """Replace the displayed slides without animating the rebuild."""
        self._stop_timer()
        self._cancel_eviction()
        self._cancel_prefetch()
        self._generation += 1
        for child in list(self._stack.get_children()):
            self._stack.remove(child)
            child.destroy()
        self._cards.clear()
        self._missing_cards.clear()
        self._index = 0
        if callable(self._card_factory):
            self._items = list(items or ())
            if self._items:
                self._stack.set_transition_type(Gtk.StackTransitionType.NONE)
                self._ensure_card(0)
                self._stack.set_transition_type(
                    Gtk.StackTransitionType.SLIDE_LEFT
                )
        else:
            self._items = []

        card = self._cards.get(self._index)
        if card is not None:
            self._stack.set_visible_child(card)
        self._update_chrome()
        if self.get_mapped():
            self._start_timer()
            self._schedule_prefetch()

    def get_items(self):
        """Return a shallow snapshot of all logical items."""
        return list(self._items)

    def _ensure_card(self, index):
        """Build and cache one logical slide only when it is not realized."""
        if (
            self._destroyed
            or index < 0
            or index >= len(self._items)
            or not callable(self._card_factory)
        ):
            return None
        card = self._cards.get(index)
        if card is not None:
            return card
        if index in self._missing_cards:
            return None
        card = self._card_factory(self._items[index])
        if card is None:
            self._missing_cards.add(index)
            return None
        self._stack.add_named(card, f"slide_{index}")
        card.show_all()
        self._cards[index] = card
        return card

    def _resolve_target(self, index, direction=1):
        """Skip unavailable slides while looking for a realizable target."""
        count = len(self._items)
        if not count:
            return None
        step = -1 if direction < 0 else 1
        for offset in range(count):
            candidate = (index + step * offset) % count
            if self._ensure_card(candidate) is not None:
                return candidate
        return None

    def _resident_indices(self):
        """Wrap-aware set of indexes kept resident: previous, current, next."""
        count = len(self._items)
        if not count:
            return set()
        index = self._index % count
        return {(index - 1) % count, index, (index + 1) % count}

    def _schedule_eviction(self):
        """Prune distant cards after the stack transition has finished."""
        self._cancel_eviction()
        if self._destroyed or not self._items:
            return
        generation = self._generation
        delay = self._TRANSITION_DURATION_MS + self._EVICTION_SLACK_MS
        self._eviction_timer_id = GLib.timeout_add(
            delay, self._on_eviction_timeout, generation
        )

    def _cancel_eviction(self):
        if self._eviction_timer_id is None:
            return
        try:
            GLib.source_remove(self._eviction_timer_id)
        except Exception:
            pass
        self._eviction_timer_id = None

    def _on_eviction_timeout(self, generation):
        self._eviction_timer_id = None
        if self._destroyed or generation != self._generation:
            return False
        self._evict_distant_cards()
        return False

    def _evict_distant_cards(self):
        keep = self._resident_indices()
        visible = self._stack.get_visible_child()
        for index, card in list(self._cards.items()):
            if index in keep or card is visible:
                continue
            self._stack.remove(card)
            card.destroy()
            del self._cards[index]

    def _schedule_prefetch(self):
        """Realize immediate neighbors in one low-priority idle callback."""
        if (
            self._destroyed
            or self._prefetch_idle_id is not None
            or not self.get_mapped()
            or not callable(self._card_factory)
            or len(self._items) < 2
        ):
            return
        generation = self._generation
        priority = getattr(GLib, "PRIORITY_LOW", 0)
        self._prefetch_idle_id = GLib.idle_add(
            self._on_prefetch_idle, generation, priority=priority
        )

    def _cancel_prefetch(self):
        if self._prefetch_idle_id is None:
            return
        try:
            GLib.source_remove(self._prefetch_idle_id)
        except Exception:
            pass
        self._prefetch_idle_id = None

    def _on_prefetch_idle(self, generation):
        self._prefetch_idle_id = None
        if (
            self._destroyed
            or generation != self._generation
            or not self.get_mapped()
        ):
            return False
        for index in self._resident_indices():
            self._ensure_card(index)
        return False

    def _show_slide(self, index, direction=1):
        count = len(self._items)
        if not count:
            return
        target = self._resolve_target(index % count, direction)
        if target is None:
            return
        card = self._cards[target]
        if target == self._index and self._stack.get_visible_child() is card:
            return
        transition = (
            Gtk.StackTransitionType.SLIDE_RIGHT
            if direction < 0
            else Gtk.StackTransitionType.SLIDE_LEFT
        )
        self._stack.set_transition_type(transition)
        self._index = target
        self._stack.set_visible_child(card)
        self._counter.set_text(f"{target + 1} / {count}")
        self._schedule_eviction()
        self._schedule_prefetch()

    def _on_nav_clicked(self, button, delta):
        self._show_slide(self._index + delta, delta)
        self._reset_timer_after_manual_nav()

    def _reset_timer_after_manual_nav(self):
        self._stop_timer()
        if not self._hovered:
            self._start_timer()

    _scroll_step = staticmethod(scroll_wheel_step)

    @staticmethod
    def _is_internal_crossing(event):
        detail = getattr(event, "detail", None)
        if detail is None:
            return False
        internal = [Gdk.NotifyType.ANCESTOR, Gdk.NotifyType.INFERIOR]
        for name in ("VIRTUAL", "NONLINEAR_VIRTUAL"):
            value = getattr(Gdk.NotifyType, name, None)
            if value is not None:
                internal.append(value)
        return detail in internal

    def _on_scroll(self, widget, event):
        if len(self._items) < 2:
            return False
        step = self._scroll_step(event)
        if not step:
            return False
        self._show_slide(self._index + step, step)
        self._reset_timer_after_manual_nav()
        return True

    def _on_pointer_enter(self, widget, event):
        if self._is_internal_crossing(event):
            return False
        self._hovered = True
        self._stop_timer()
        return False

    def _on_pointer_leave(self, widget, event):
        if self._is_internal_crossing(event):
            return False
        self._hovered = False
        if not self._destroyed and self.get_mapped():
            self._start_timer()
        return False

    def _start_timer(self):
        if (
            self._destroyed
            or self._hovered
            or self._timer_id is not None
            or len(self._items) < 2
            or not self.get_mapped()
        ):
            return
        self._timer_id = GLib.timeout_add_seconds(
            CATEGORY_SLIDER_INTERVAL_SECONDS, self._on_auto_cycle
        )

    def _on_auto_cycle(self):
        self._timer_id = None
        if (
            self._destroyed
            or self._hovered
            or len(self._items) < 2
            or not self.get_mapped()
        ):
            return False
        self._show_slide(self._index + 1, 1)
        self._start_timer()
        return False

    def _stop_timer(self):
        if self._timer_id is None:
            return
        try:
            GLib.source_remove(self._timer_id)
        except Exception:
            pass
        self._timer_id = None

    def _on_map(self, widget):
        self._start_timer()
        self._schedule_prefetch()

    def _on_unmap(self, widget):
        self._stop_timer()
        self._cancel_prefetch()

    def _on_destroy(self, widget):
        self._destroyed = True
        self._generation += 1
        self._stop_timer()
        self._cancel_eviction()
        self._cancel_prefetch()

    def _update_chrome(self):
        count = len(self._items)
        visible = count > 1
        for widget in (self._prev_button, self._next_button, self._counter):
            if visible:
                widget.set_no_show_all(False)
                widget.show()
            else:
                widget.set_no_show_all(True)
                widget.hide()
        self._counter.set_text(f"1 / {count}" if count else "0 / 0")


class CategorySliderDeck(Gtk.Box):
    """Row of equal-width category sliders that adapts to the available width."""

    def __init__(self, translations=None, card_factory=None):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.set_homogeneous(True)
        self.set_hexpand(True)
        self.get_style_context().add_class("linuxtoys-category-sliders")
        self._translations = translations or {}
        self._card_factory = card_factory
        self._items = []
        self._sliders = []
        self._allocated_width = 1
        self._idle_sync_id = None
        self._destroyed = False
        self.connect("size-allocate", self._on_size_allocate)
        self.connect("destroy", self._on_destroy)

    def set_items(self, items):
        """Store selected items and synchronize panes for the current width."""
        self._items = list(items or ())[:CATEGORY_SLIDER_MAX_ITEMS]
        self._sync_sliders()

    def get_items(self):
        """Return a shallow snapshot of all selected items."""
        return list(self._items)

    def get_sliders(self):
        """Return a shallow snapshot of the current pane widgets."""
        return list(self._sliders)

    def _measure_width(self):
        parent = self.get_parent()
        if parent is not None:
            try:
                parent_width = parent.get_allocated_width()
            except AttributeError:
                parent_width = 0
            if parent_width > 1:
                return parent_width
        width = self.get_allocated_width()
        if width > 1:
            return width
        return 1

    def _active_count(self, width):
        if not self._items:
            return 0
        return max(1, min(slider_count_for_width(width), len(self._items)))

    @staticmethod
    def _same_items(current, incoming):
        return len(current) == len(incoming) and all(
            left is right for left, right in zip(current, incoming)
        )

    def _sync_sliders(self, width=None):
        if self._destroyed:
            return
        current_width = width if width and width > 1 else self._measure_width()
        active = self._active_count(current_width)
        buckets = partition_slider_items(
            self._items[: active * CATEGORY_SLIDER_LIMIT], active
        )

        if active != len(self._sliders):
            for pane in self._sliders:
                pane.destroy()
            self._sliders = []
            for bucket in buckets:
                pane = CategorySlider(self._translations, self._card_factory)
                pane.set_items(bucket)
                self.pack_start(pane, True, True, 0)
                pane.show_all()
                self._sliders.append(pane)
            return

        for pane, bucket in zip(self._sliders, buckets):
            if self._same_items(pane.get_items(), bucket):
                continue
            pane.set_items(bucket)
            pane.show_all()

    def _on_size_allocate(self, widget, allocation):
        width = self._measure_width()
        if width > 1:
            self._allocated_width = width
        if self._destroyed:
            return
        if self._active_count(self._allocated_width) == len(self._sliders):
            return
        if self._idle_sync_id is not None:
            return
        self._idle_sync_id = GLib.idle_add(
            self._on_relayout_idle, priority=GLib.PRIORITY_HIGH_IDLE
        )

    def _on_relayout_idle(self):
        self._idle_sync_id = None
        if self._destroyed:
            return False
        self._sync_sliders(self._allocated_width)
        return False

    def _on_destroy(self, widget):
        self._destroyed = True
        if self._idle_sync_id is not None:
            try:
                GLib.source_remove(self._idle_sync_id)
            except Exception:
                pass
            self._idle_sync_id = None
        self._sliders = []
