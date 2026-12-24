"""Widgets and eligibility helpers for the 5x2 Featured big card."""

from __future__ import annotations

import hashlib
import os
import queue
import tempfile
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from . import adult_content
from .gtk_common import Gdk, GdkPixbuf, GLib, Gtk, Pango, resolve_symbolic_icon


_DESCRIPTION_LIMIT = 240


def _screenshot_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return Path(xdg_cache) / "linuxtoys/appstream/screenshots"
    home = os.environ.get("HOME")
    if home:
        return Path(home) / ".cache/linuxtoys/appstream/screenshots"
    return Path(tempfile.gettempdir()) / "linuxtoys/appstream/screenshots"


def _dimension_value(value) -> float:
    try:
        dimension = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not 0.0 <= dimension < float("inf"):
        return 0.0
    return dimension


_PIXBUF_FORMAT_NAMES = None


def _pixbuf_format_names():
    global _PIXBUF_FORMAT_NAMES
    if _PIXBUF_FORMAT_NAMES is not None:
        return _PIXBUF_FORMAT_NAMES
    try:
        _PIXBUF_FORMAT_NAMES = {
            str(fmt.get_name()).lower()
            for fmt in GdkPixbuf.Pixbuf.get_formats()
        }
    except Exception:
        return None
    return _PIXBUF_FORMAT_NAMES


def _screenshot_format_supported(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return True
    suffix = url.split("?", 1)[0].rsplit(".", 1)[-1].lower()
    format_name = {
        "jpg": "jpeg",
        "jpeg": "jpeg",
        "png": "png",
        "webp": "webp",
        "avif": "avif",
        "jxl": "jxl",
        "svg": "svg",
    }.get(suffix)
    if format_name is None:
        return True
    names = _pixbuf_format_names()
    if names is None:
        return True
    return format_name in names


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


def _extract_screenshot_candidates(script_info) -> list[list[str]]:
    """Return ordered screenshot groups with fallback candidates."""
    if not isinstance(script_info, dict):
        return []
    screenshots = script_info.get("screenshots")
    if not isinstance(screenshots, (list, tuple)):
        return []

    groups = []
    seen = set()
    current_group = []

    def add(value):
        if not isinstance(value, str):
            return
        url = value.strip()
        if url and url not in seen:
            seen.add(url)
            current_group.append(url)

    for entry in screenshots:
        current_group = []
        images = entry.get("images") if isinstance(entry, dict) else None
        if isinstance(entry, str):
            add(entry)
        elif isinstance(images, (list, tuple)):
            variants = []
            seen_variants = set()
            for image in images:
                if isinstance(image, str):
                    url, width, height = image.strip(), 0.0, 0.0
                elif isinstance(image, dict):
                    raw_url = image.get("url")
                    if not isinstance(raw_url, str) or not raw_url.strip():
                        continue
                    url = raw_url.strip()
                    width = _dimension_value(image.get("width"))
                    height = _dimension_value(image.get("height"))
                else:
                    continue
                if not url or url in seen_variants:
                    continue
                seen_variants.add(url)
                variants.append((url, width, height))
            variants.sort(key=lambda item: (item[1], item[2]))
            # Match the native viewer: pick the smallest variant at least 1120px
            # wide, falling back to the widest available variant.
            supported = [
                variant
                for variant in variants
                if _screenshot_format_supported(variant[0])
            ]
            if supported:
                sized = [variant for variant in supported if variant[1] > 0.0]
                if sized:
                    primary = next(
                        (variant for variant in sized if variant[1] >= 1120.0),
                        sized[-1],
                    )
                else:
                    primary = supported[0]
                add(primary[0])
                for url in (item[0] for item in supported if item[0] != primary[0]):
                    add(url)
        if current_group:
            groups.append(current_group)
    return groups


def extract_screenshot_urls(script_info) -> list[str]:
    """Return the preferred screenshot URL for each entry."""
    return [group[0] for group in _extract_screenshot_candidates(script_info)]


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
    return _screenshot_cache_dir() / hashlib.sha256(url.encode("utf-8")).hexdigest()


def _decode_pixbuf(path):
    try:
        return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 900, 500, True)
    except Exception:
        return None


_SHOT_DECODE_WIDTH = 900
_SHOT_DECODE_HEIGHT = 500
_SHOT_CACHE_MAX_ENTRIES = 12
_SHOT_CACHE_MAX_BYTES = 24 * 1024 * 1024
_SHOT_FETCH_MAX_BYTES = 12 * 1024 * 1024
_SHOT_DECODE_WORKERS = 2

_SHOT_PIXBUF_CACHE = OrderedDict()
_SHOT_PIXBUF_CACHE_BYTES = 0
_SHOT_PIXBUF_CACHE_LOCK = threading.Lock()
_SHOT_JOB_QUEUE = queue.Queue()
_SHOT_WORKERS_LOCK = threading.Lock()
_SHOT_WORKERS_STARTED = False


def _shot_cache_key(path):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    if stat.st_size <= 0:
        return None
    return (
        str(path),
        stat.st_mtime_ns,
        stat.st_size,
        _SHOT_DECODE_WIDTH,
        _SHOT_DECODE_HEIGHT,
    )


def _shot_cache_get(key):
    if key is None:
        return None
    with _SHOT_PIXBUF_CACHE_LOCK:
        pixbuf = _SHOT_PIXBUF_CACHE.get(key)
        if pixbuf is not None:
            _SHOT_PIXBUF_CACHE.move_to_end(key)
        return pixbuf


def _shot_cache_put(key, pixbuf):
    global _SHOT_PIXBUF_CACHE_BYTES
    if key is None or pixbuf is None:
        return
    size = max(1, pixbuf.get_rowstride() * pixbuf.get_height())
    with _SHOT_PIXBUF_CACHE_LOCK:
        existing = _SHOT_PIXBUF_CACHE.pop(key, None)
        if existing is not None:
            _SHOT_PIXBUF_CACHE_BYTES -= max(
                1, existing.get_rowstride() * existing.get_height()
            )
        _SHOT_PIXBUF_CACHE[key] = pixbuf
        _SHOT_PIXBUF_CACHE_BYTES += size
        while (
            len(_SHOT_PIXBUF_CACHE) > _SHOT_CACHE_MAX_ENTRIES
            or _SHOT_PIXBUF_CACHE_BYTES > _SHOT_CACHE_MAX_BYTES
        ):
            _old_key, old_pixbuf = _SHOT_PIXBUF_CACHE.popitem(last=False)
            _SHOT_PIXBUF_CACHE_BYTES -= max(
                1, old_pixbuf.get_rowstride() * old_pixbuf.get_height()
            )
        _SHOT_PIXBUF_CACHE_BYTES = max(0, _SHOT_PIXBUF_CACHE_BYTES)


def _download_and_decode_shot(url, cache_path, cancel_event):
    """Fetch one screenshot and decode it off the GTK thread."""
    cache_path = Path(cache_path)
    temp_path = cache_path.parent / f".{uuid.uuid4().hex}.tmp"
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        request = Request(url, headers={"User-Agent": "LinuxToys AppStream"})
        total = 0
        with urlopen(request, timeout=20) as response, open(temp_path, "wb") as handle:
            while True:
                if cancel_event.is_set():
                    return None
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > _SHOT_FETCH_MAX_BYTES:
                    raise ValueError("screenshot exceeds size limit")
                handle.write(chunk)
        if cancel_event.is_set():
            return None
        if total <= 0:
            raise ValueError("empty screenshot")
        pixbuf = _decode_pixbuf(str(temp_path))
        if pixbuf is None:
            return None
        try:
            os.replace(temp_path, cache_path)
        except OSError:
            pass
        else:
            temp_path = None
            _shot_cache_put(_shot_cache_key(str(cache_path)), pixbuf)
        return pixbuf
    except Exception:
        return None
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def _shot_worker_loop():
    while True:
        job, callback, cancel_event = _SHOT_JOB_QUEUE.get()
        try:
            if cancel_event.is_set():
                continue
            if job[0] == "local":
                path = job[1]
                key = _shot_cache_key(path)
                pixbuf = _shot_cache_get(key)
                if pixbuf is None:
                    pixbuf = _decode_pixbuf(path)
                    if pixbuf is not None:
                        _shot_cache_put(key, pixbuf)
            else:
                pixbuf = _download_and_decode_shot(
                    job[1], job[2], cancel_event
                )
            if cancel_event.is_set() or callback is None:
                continue
            GLib.idle_add(callback, pixbuf)
        except Exception:
            if not cancel_event.is_set() and callback is not None:
                GLib.idle_add(callback, None)


def _submit_shot_job(job, callback, cancel_event):
    global _SHOT_WORKERS_STARTED
    if cancel_event.is_set():
        return
    if not _SHOT_WORKERS_STARTED:
        with _SHOT_WORKERS_LOCK:
            if not _SHOT_WORKERS_STARTED:
                for index in range(_SHOT_DECODE_WORKERS):
                    threading.Thread(
                        target=_shot_worker_loop,
                        daemon=True,
                        name=f"linuxtoys-featured-shot-{index}",
                    ).start()
                _SHOT_WORKERS_STARTED = True
    _SHOT_JOB_QUEUE.put((job, callback, cancel_event))


def build_featured_big_card(item_info, height, translations=None):
    """Build a 5x2 Featured card with header, screenshot viewer, and summary."""
    item_info = item_info if isinstance(item_info, dict) else {}
    translations = translations or {}
    groups = _extract_screenshot_candidates(item_info)
    urls = [group[0] for group in groups]
    state = {
        "destroyed": False,
        "groups": groups,
        "index": 0,
        "request_id": 0,
        "master": None,
        "scaled": None,
        "cancel_event": threading.Event(),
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
    name = adult_content.display_name_markup(name, item_info)
    name_label = Gtk.Label()
    name_label.set_markup(
        f"<span size=\"large\"><b>{name}</b></span>"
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
    if len(groups) > 1:
        counter.set_text(f"1/{len(groups)}")
    else:
        counter.hide()
    inner_overlay.add_overlay(counter)

    viewer.add(frame)

    nav_buttons = []
    if len(groups) > 1:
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
        if state["destroyed"] or not groups:
            return
        state["index"] = index % len(groups)
        state["request_id"] += 1
        state["master"] = None
        state["scaled"] = None
        if len(groups) > 1:
            counter.set_text(f"{state['index'] + 1}/{len(groups)}")
            counter.show()
        spinner.show()
        spinner.start()
        canvas.queue_draw()
        _start_candidate(state["index"], 0, state["request_id"])

    def _matches(request_id):
        return not state["destroyed"] and request_id == state["request_id"]

    def _stop_spinner():
        spinner.stop()
        spinner.hide()

    def _clear_slide(request_id):
        if not _matches(request_id):
            return False
        _stop_spinner()
        canvas.queue_draw()
        return False

    def _apply_pixbuf(pixbuf, request_id):
        if not _matches(request_id):
            return False
        state["master"] = pixbuf
        state["scaled"] = None
        _stop_spinner()
        canvas.queue_draw()
        return False

    def _advance_candidate(slide_index, candidate_index, request_id):
        group = groups[slide_index]
        next_index = candidate_index + 1
        if next_index >= len(group):
            return _clear_slide(request_id)
        return _start_candidate(slide_index, next_index, request_id)

    def _load_async(slide_index, candidate_index, request_id, path, on_fail):
        key = _shot_cache_key(path)
        cached = _shot_cache_get(key)
        if cached is not None:
            _apply_pixbuf(cached, request_id)
            return False

        def done(pixbuf):
            if not _matches(request_id) or slide_index != state["index"]:
                return
            if pixbuf is not None:
                _apply_pixbuf(pixbuf, request_id)
            else:
                on_fail()

        _submit_shot_job(("local", path), done, state["cancel_event"])
        return False

    def _fetch_remote(url, cache_path, slide_index, candidate_index, request_id):
        def done(pixbuf):
            if not _matches(request_id) or slide_index != state["index"]:
                return
            if pixbuf is None:
                _advance_candidate(slide_index, candidate_index, request_id)
            else:
                _apply_pixbuf(pixbuf, request_id)

        _submit_shot_job(
            ("remote", url, cache_path),
            done,
            state["cancel_event"],
        )
        return False

    def _start_candidate(slide_index, candidate_index, request_id):
        if not _matches(request_id) or slide_index != state["index"]:
            return False
        urls_in_group = groups[slide_index]
        if candidate_index >= len(urls_in_group):
            return _clear_slide(request_id)
        url = urls_in_group[candidate_index]
        local_path = _local_path_for_url(url)
        if local_path:
            return _load_async(
                slide_index, candidate_index, request_id, local_path,
                lambda: _advance_candidate(slide_index, candidate_index, request_id),
            )
        if not url.startswith(("http://", "https://")):
            return _advance_candidate(slide_index, candidate_index, request_id)
        cache_path = _cache_path_for_url(url)
        if cache_path.is_file():
            def retry_remote():
                try:
                    cache_path.unlink(missing_ok=True)
                except OSError:
                    pass
                _fetch_remote(
                    url, cache_path, slide_index, candidate_index, request_id
                )
            return _load_async(
                slide_index, candidate_index, request_id, str(cache_path),
                retry_remote,
            )
        return _fetch_remote(
            url, cache_path, slide_index, candidate_index, request_id
        )

    def on_viewer_scroll(_widget, event):
        if len(groups) <= 1:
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
        state["cancel_event"].set()

    event_box.connect("destroy", on_destroy)
    if groups:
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
