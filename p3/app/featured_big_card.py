"""Widgets and eligibility helpers for the 5x2 Featured big card."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from . import adult_content
from .atomic_io import atomic_write_bytes
from .gtk_common import Gdk, GdkPixbuf, GLib, Gtk, Pango, resolve_symbolic_icon


SCREENSHOT_CACHE_DIR = Path(
    os.path.expanduser("~/.cache/linuxtoys/appstream/screenshots")
)
_DESCRIPTION_LIMIT = 240


def _width_value(value):
    try:
        width = float(value)
    except (TypeError, ValueError):
        return None
    return width if width > 0 else None


def scroll_wheel_step(event) -> int:
    """Map a scroll event to +/-1, tolerating partial or mock events."""
    if event is None:
        return 0
    direction = getattr(event, "direction", None)
    if direction is None:
        return 0
    if direction == Gdk.ScrollDirection.SMOOTH:
        try:
            delta_y = float(getattr(event, "delta_y", 0.0) or 0.0)
            delta_x = float(getattr(event, "delta_x", 0.0) or 0.0)
        except (TypeError, ValueError, OverflowError):
            return 0
        if abs(delta_y) >= abs(delta_x):
            return 1 if delta_y > 0 else (-1 if delta_y < 0 else 0)
        return 1 if delta_x > 0 else (-1 if delta_x < 0 else 0)
    if direction in (Gdk.ScrollDirection.DOWN, Gdk.ScrollDirection.RIGHT):
        return 1
    if direction in (Gdk.ScrollDirection.UP, Gdk.ScrollDirection.LEFT):
        return -1
    return 0


def extract_screenshot_urls(script_info) -> list[str]:
    """Return ordered, deduplicated screenshot URLs from an entry."""
    if not isinstance(script_info, dict):
        return []
    screenshots = script_info.get("screenshots")
    if not isinstance(screenshots, (list, tuple)):
        return []

    urls = []
    seen = set()

    def add(value):
        if not isinstance(value, str):
            return
        url = value.strip()
        if url and url not in seen:
            seen.add(url)
            urls.append(url)

    for entry in screenshots:
        if isinstance(entry, str):
            add(entry)
            continue
        if not isinstance(entry, dict):
            continue

        add(entry.get("url"))
        images = entry.get("images")
        if not isinstance(images, (list, tuple)):
            continue
        variants = []
        for index, image in enumerate(images):
            if not isinstance(image, dict):
                continue
            url = image.get("url")
            if not isinstance(url, str) or not url.strip():
                continue
            width = _width_value(image.get("width"))
            distance = abs(width - 800.0) if width is not None else float("inf")
            variants.append((distance, index, url))
        if variants:
            variants.sort(key=lambda item: (item[0], item[1]))
            add(variants[0][2])

    return urls


def short_description_for(script_info) -> str:
    """Return a compact single-line description for an entry."""
    if not isinstance(script_info, dict):
        return ""
    for key in ("summary", "description", "long_description"):
        value = script_info.get(key)
        if not isinstance(value, str):
            continue
        text = " ".join(value.split())
        if not text:
            continue
        if len(text) > _DESCRIPTION_LIMIT:
            cut = text[:_DESCRIPTION_LIMIT].rsplit(" ", 1)[0]
            text = (cut or text[:_DESCRIPTION_LIMIT]).rstrip(".,;:") + "…"
        return text
    return ""


def _review_values(script_info):
    if not isinstance(script_info, dict):
        return None
    try:
        rating = float(script_info.get("review_rating"))
        count = int(script_info.get("review_count"))
    except (TypeError, ValueError, OverflowError):
        return None
    if count <= 0 or not 0.0 <= rating <= 100.0:
        return None
    return rating, count


def is_big_card_eligible(script_info) -> bool:
    """Whether an entry can be shown as a complete 5x2 Featured card."""
    if not isinstance(script_info, dict):
        return False
    if not script_info.get("is_appstream_entry"):
        return False
    if not script_info.get("has_app_page"):
        return False
    if not extract_screenshot_urls(script_info):
        return False
    if not short_description_for(script_info):
        return False
    return _review_values(script_info) is not None


def _local_path_for_url(url: str) -> str:
    if url.startswith("file://"):
        parsed = urlparse(url)
        return unquote(parsed.path)
    if "://" in url:
        return ""
    return url if os.path.exists(url) else ""


def _cache_path_for_url(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return SCREENSHOT_CACHE_DIR / f"{digest}.img"


def build_featured_big_card(item_info, height, translations=None):
    """Build a 5x2 Featured card with header, screenshot viewer, and summary."""
    item_info = item_info if isinstance(item_info, dict) else {}
    translations = translations or {}
    urls = extract_screenshot_urls(item_info)
    state = {
        "destroyed": False,
        "urls": urls,
        "index": 0,
        "request_id": 0,
        "master": None,
        "scaled": None,
    }

    event_box = Gtk.EventBox()
    event_box.set_hexpand(True)
    event_box.set_vexpand(True)
    event_box.set_halign(Gtk.Align.FILL)
    event_box.set_valign(Gtk.Align.FILL)
    event_box.info = item_info
    if height:
        try:
            event_box.set_size_request(-1, max(1, int(height)))
        except (TypeError, ValueError):
            pass

    # Match the native card shell: the pinned EventBox is transparent and the
    # visible surface sits on the same 4px shadow inset as ordinary/large cards.
    surface = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    surface.set_name("linuxtoys-native-surface")
    surface.set_hexpand(True)
    surface.set_vexpand(True)
    surface.set_halign(Gtk.Align.FILL)
    surface.set_valign(Gtk.Align.FILL)
    surface.set_margin_start(4)
    surface.set_margin_end(4)
    surface.set_margin_top(4)
    surface_context = surface.get_style_context()
    surface_context.add_class("script-item")
    surface_context.add_class("linuxtoys-featured-big-card")
    event_box.card_surface = surface
    event_box.add(surface)

    container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    container.set_hexpand(True)
    container.set_vexpand(True)
    container.set_margin_start(24)
    container.set_margin_end(24)
    container.set_margin_top(20)
    container.set_margin_bottom(20)
    surface.pack_start(container, True, True, 0)

    header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    name = (
        item_info.get("name")
        or item_info.get("appstream_canonical_name")
        or item_info.get("id")
        or ""
    )
    name = adult_content.display_name(name, item_info)
    name_label = Gtk.Label()
    name_label.set_markup(
        f"<span size=\"large\"><b>{GLib.markup_escape_text(str(name))}</b></span>"
    )
    name_label.set_halign(Gtk.Align.START)
    name_label.set_hexpand(False)
    name_label.set_ellipsize(Pango.EllipsizeMode.END)
    name_label.get_style_context().add_class("linuxtoys-featured-big-name")

    action_button = Gtk.Button.new_from_icon_name(
        resolve_symbolic_icon("edit-delete-symbolic"), Gtk.IconSize.MENU
    )
    action_button.set_name("linuxtoys-native-remove")
    action_button.set_size_request(24, 24)
    action_button.set_relief(Gtk.ReliefStyle.NONE)
    action_button.set_valign(Gtk.Align.CENTER)
    action_button.set_no_show_all(True)
    action_button.hide()
    action_button.get_style_context().add_class("linuxtoys-featured-card-action")

    name_group = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    name_group.set_hexpand(True)
    name_group.pack_start(name_label, False, False, 0)
    name_group.pack_start(action_button, False, False, 0)
    header.pack_start(name_group, True, True, 0)
    event_box.action_button = action_button

    rating_values = _review_values(item_info)
    if rating_values is not None:
        rating, count = rating_values
        rating_label = Gtk.Label()
        rating_label.set_markup(
            f"<span size=\"large\"><b>★ {rating / 20.0:.1f}</b>  ({count})</span>"
        )
        rating_label.set_halign(Gtk.Align.END)
        rating_label.set_valign(Gtk.Align.CENTER)
        rating_label.set_ellipsize(Pango.EllipsizeMode.END)
        rating_label.get_style_context().add_class("linuxtoys-featured-big-rating")
        header.pack_end(rating_label, False, False, 0)
    container.pack_start(header, False, False, 0)

    viewer = Gtk.Overlay()
    viewer.set_hexpand(True)
    viewer.set_vexpand(True)

    frame = Gtk.Frame()
    frame.set_shadow_type(Gtk.ShadowType.IN)
    frame.set_hexpand(True)
    frame.set_vexpand(True)
    frame.get_style_context().add_class("linuxtoys-featured-big-shot-frame")
    inner_overlay = Gtk.Overlay()
    inner_overlay.set_hexpand(True)
    inner_overlay.set_vexpand(True)
    frame.add(inner_overlay)

    canvas = Gtk.DrawingArea()
    canvas.set_hexpand(True)
    canvas.set_vexpand(True)
    canvas.set_size_request(80, 16)
    canvas.connect("draw", _on_canvas_draw, state)
    inner_overlay.add(canvas)

    spinner = Gtk.Spinner()
    spinner.set_halign(Gtk.Align.CENTER)
    spinner.set_valign(Gtk.Align.CENTER)
    spinner.set_no_show_all(True)
    inner_overlay.add_overlay(spinner)

    counter = Gtk.Label()
    counter.set_no_show_all(True)
    counter.set_halign(Gtk.Align.END)
    counter.set_valign(Gtk.Align.END)
    counter.set_margin_end(6)
    counter.set_margin_bottom(6)
    counter.get_style_context().add_class("linuxtoys-featured-big-counter")
    if len(urls) > 1:
        counter.set_text(f"1/{len(urls)}")
    else:
        counter.hide()
    inner_overlay.add_overlay(counter)

    viewer.add(frame)

    nav_buttons = []
    if len(urls) > 1:
        previous = Gtk.Button(label="‹")
        previous.set_halign(Gtk.Align.START)
        previous.set_valign(Gtk.Align.CENTER)
        previous.set_margin_start(6)
        previous.set_can_focus(False)
        previous.set_tooltip_text(
            translations.get("app_page_previous_screenshot", "Previous screenshot")
        )
        previous.get_style_context().add_class("linuxtoys-featured-big-nav")
        next_button = Gtk.Button(label="›")
        next_button.set_halign(Gtk.Align.END)
        next_button.set_valign(Gtk.Align.CENTER)
        next_button.set_margin_end(6)
        next_button.set_can_focus(False)
        next_button.set_tooltip_text(
            translations.get("app_page_next_screenshot", "Next screenshot")
        )
        next_button.get_style_context().add_class("linuxtoys-featured-big-nav")
        viewer.add_overlay(previous)
        viewer.add_overlay(next_button)
        nav_buttons = [previous, next_button]

    viewer_wrapper = Gtk.EventBox()
    viewer_wrapper.set_hexpand(True)
    viewer_wrapper.set_vexpand(True)
    viewer_wrapper.set_margin_top(12)
    viewer_wrapper.set_margin_bottom(12)
    viewer_wrapper.add_events(
        Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK
    )
    viewer_wrapper.add(viewer)
    container.pack_start(viewer_wrapper, True, True, 0)

    description = Gtk.Label(label=short_description_for(item_info))
    description.set_line_wrap(False)
    description.set_ellipsize(Pango.EllipsizeMode.END)
    description.set_xalign(0.0)
    description.set_halign(Gtk.Align.START)
    description.set_hexpand(True)
    desc_context = description.get_style_context()
    desc_context.add_class("linuxtoys-native-description")
    desc_context.add_class("linuxtoys-featured-big-desc")
    container.pack_start(description, False, False, 0)

    def show_slide(index):
        if state["destroyed"] or not urls:
            return
        state["index"] = index % len(urls)
        state["request_id"] += 1
        request_id = state["request_id"]
        state["master"] = None
        state["scaled"] = None
        if len(urls) > 1:
            counter.set_text(f"{state['index'] + 1}/{len(urls)}")
            counter.show()
        spinner.show()
        spinner.start()
        canvas.queue_draw()

        url = urls[state["index"]]
        local_path = _local_path_for_url(url)
        if local_path:
            _load_pixbuf(local_path, request_id)
            return
        if not url.startswith(("http://", "https://")):
            _finish_failed(request_id)
            return
        cache_path = _cache_path_for_url(url)
        if cache_path.is_file():
            _load_pixbuf(str(cache_path), request_id)
            return
        _fetch_remote(url, cache_path, request_id)

    def _matches(request_id):
        return not state["destroyed"] and request_id == state["request_id"]

    def _stop_spinner():
        spinner.stop()
        spinner.hide()

    def _finish_failed(request_id):
        if not _matches(request_id):
            return
        _stop_spinner()
        canvas.queue_draw()

    def _load_pixbuf(path, request_id):
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(
                str(path), 900, 500, True
            )
        except Exception:
            if not state["destroyed"] and request_id == state["request_id"]:
                _stop_spinner()
                canvas.queue_draw()
            return False
        if not _matches(request_id):
            return False
        state["master"] = pixbuf
        state["scaled"] = None
        _stop_spinner()
        canvas.queue_draw()
        return False

    def _finish_fetch(path, request_id):
        return _load_pixbuf(path, request_id)

    def _finish_fetch_failed(request_id):
        if not state["destroyed"]:
            _finish_failed(request_id)
        return False

    def _fetch_remote(url, cache_path, request_id):
        def worker():
            try:
                request = Request(url, headers={"User-Agent": "LinuxToys AppStream"})
                with urlopen(request, timeout=20) as response:
                    payload = response.read(12 * 1024 * 1024 + 1)
                if not payload:
                    raise ValueError("empty screenshot")
                if len(payload) > 12 * 1024 * 1024:
                    raise ValueError("screenshot exceeds size limit")
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(cache_path, payload)
                GLib.idle_add(_finish_fetch, str(cache_path), request_id)
            except Exception:
                GLib.idle_add(_finish_fetch_failed, request_id)

        threading.Thread(target=worker, daemon=True).start()

    def on_viewer_scroll(_widget, event):
        if len(urls) <= 1:
            return False
        step = scroll_wheel_step(event)
        if not step:
            return False
        show_slide(state["index"] + step)
        return True

    viewer_wrapper.connect("scroll-event", on_viewer_scroll)

    if nav_buttons:
        previous, next_button = nav_buttons
        # GtkButton consumes its own press events, so navigation clicks do not
        # reach the enclosing card's activation handler.
        previous.connect(
            "clicked", lambda _button: show_slide(state["index"] - 1)
        )
        next_button.connect(
            "clicked", lambda _button: show_slide(state["index"] + 1)
        )

    def on_destroy(_widget):
        state["destroyed"] = True

    event_box.connect("destroy", on_destroy)
    if urls:
        show_slide(0)
    else:
        spinner.hide()
    return event_box


def _on_canvas_draw(canvas, cr, state):
    master = state.get("master")
    if master is None:
        return False
    width = canvas.get_allocated_width()
    height = canvas.get_allocated_height()
    if width <= 1 or height <= 1:
        return False

    cached = state.get("scaled")
    if cached is None or cached[0] != width or cached[1] != height:
        source_width = max(1, master.get_width())
        source_height = max(1, master.get_height())
        # Fill the wide, short viewer as a banner and crop the overflowing
        # edges; letterboxing a 16:9 screenshot here would shrink it unusably.
        scale = max(width / source_width, height / source_height)
        target_width = max(width, int(source_width * scale + 0.999))
        target_height = max(height, int(source_height * scale + 0.999))
        scaled = master.scale_simple(
            target_width,
            target_height,
            GdkPixbuf.InterpType.BILINEAR,
        )
        if scaled is None:
            return False
        state["scaled"] = (width, height, scaled)
        cached = state["scaled"]

    scaled = cached[2]
    x = (width - scaled.get_width()) / 2.0
    y = (height - scaled.get_height()) / 2.0
    Gdk.cairo_set_source_pixbuf(cr, scaled, x, y)
    cr.paint()
    return False
