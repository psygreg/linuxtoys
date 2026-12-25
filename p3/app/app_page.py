import os
import random
import subprocess
import webbrowser
import hashlib
import threading
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

from .gtk_common import Gdk, Gtk, GdkPixbuf, Pango, GLib, load_scaled_pixbuf, resolve_symbolic_icon, widget_within
from .atomic_io import atomic_write_bytes
from .term_header import InfosHead
from . import (
    adult_content,
    aur_pkgbuild,
    get_icon_path,
    appstream_cache,
    appstream_extensions,
    flatpak_privacy,
    snap_privacy,
    flatpak_residue,
    gui_rs,
    gtk_dialogs,
    installed_packages,
    nix_extensions,
    nix_hardware,
    nix_services,
    nix_services_view,
    _catalog_rs,
)
from .gtk_dialogs import run_message_dialog
from .lang_utils import detect_system_language
from . import translate_helper
from .appstream_parser import flatpak_remote_label, odrs_rating_app_id
from .source_badges import badge_tooltip_text


class _WidthNeutralTextView(Gtk.TextView):
    """Wrapped app-page text whose content must not establish page width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class _WidthNeutralScreenshotFrame(Gtk.Frame):
    """Screenshot frame whose image must follow, not establish, page width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class _WidthNeutralStack(Gtk.Stack):
    """Tabbed app-page body that must not establish the window's minimum width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class _WidthNeutralStackSwitcher(Gtk.StackSwitcher):
    """Tab selector whose natural width must not establish the app-page/window width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class _WidthNeutralFeaturedGrid(Gtk.Grid):
    """Lower Featured rows must not establish the app-page/window width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class _WidthNeutralFeaturedFlowBox(Gtk.FlowBox):
    """App-page measuring FlowBox that must not establish window width."""

    def do_get_preferred_width(self):
        return (0, 0)

    def do_get_preferred_width_for_height(self, height):
        return (0, 0)


class AppPageView(Gtk.Box):
    """Repository-entry details page with screenshots and install/support actions."""

    def __init__(self, script_info, parent, translations=None, on_install_callback=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.script_info = script_info
        self.parent = parent
        self.translations = translations or {}
        self.on_install_callback = on_install_callback
        # A merged card can be installed from a source other than the default.
        # Open on the installed source so removal/launch act on the real owner.
        self._selected_install_info = (
            installed_packages.installed_source(script_info) or script_info
        )
        self._source_button = None
        self._install_button = None
        self._open_button = None
        self._snap_revert_button = None
        self._snap_revert_probe_generation = 0
        self._flatpak_data_button = None
        self._flatpak_data_probe_generation = 0
        self._install_state = "available"
        self._rating_buttons = []
        self._rating_box = None
        self._rating_select = None
        self._rating_summary = None
        self._rating_syncing = False
        self._rating_submitting = False
        self._rating_submission_backend = "odrs"
        self._snap_vote_synced = set()
        self._name_fit_source = None
        self._name_fit_in_progress = False
        self._name_markup = ""
        self._license_text = ""
        self._name_line_markup = ""
        self.screenshot_index = 0
        self.screenshot_stack = None
        self.screenshot_counter = None
        self._screenshot_autoplay_source = None
        self._screenshot_user_navigated = False
        self._screenshot_previous_button = None
        self._screenshot_next_button = None
        self._screenshot_frames = []
        self._screenshot_count = 0
        self._destroyed = False
        self._featured_fill_source = None
        self._featured_fill_signature = None
        self._featured_fill_first_draw = True
        self._featured_fill_box = None
        self._featured_fill_flowbox = None
        self._featured_fill_grid = None
        self._featured_flow_columns = None
        self._featured_flow_width = 0
        self._featured_fill_measuring_retry = False
        self._remote_screenshots_pending = 0
        self._responsive_textviews = []
        self._description_translation_button = None
        self._description_translation_spinner = None
        self._description_original_blocks = None
        self._description_translated_blocks = None
        self._description_view = None
        self._description_showing_translation = False
        self._deferred_content_built = False
        self._initial_map_refresh_done = False
        self._privacy_holder = None
        self._privacy_request_generation = 0
        self._privacy_source_key = None
        self._privacy_fallback_widget = None
        self._pkgbuild_holder = None
        self._pkgbuild_request_generation = 0
        self._pkgbuild_package = None
        self._pkgbuild_expanded = False
        self._pkgbuild_toggle_icon = None
        self._pkgbuild_toggle_label = None
        self._pkgbuild_revealer = None
        self._pkgbuild_status = None
        self._pkgbuild_spinner = None
        self._pkgbuild_scroller = None
        self._pkgbuild_view = None
        self._pkgbuild_tags = {}
        self._pkgbuild_collapse_label = "Collapse"
        self._deferred_has_description = False
        self._description_widget = None
        self._body_holder = None
        self._body_stack = None
        self._body_switcher = None
        self._extensions_view = None
        self._services_view = None
        self._hardware_view = None
        self.connect("destroy", self._on_destroy)
        # Installs and removals run in the terminal/queue views, so the page's
        # Available/Installed state can change while the page is hidden behind
        # them. Re-derive it every time the page is mapped back on screen.
        self.connect("map", self._on_page_mapped)
        self.connect("map", self._on_screenshot_map)
        self.connect("unmap", self._on_screenshot_unmap)
        self.header = InfosHead(self.translations, show_terminal_controls=False)
        self.header._update_header_labels(self._selected_install_info)
        app_icon = str(script_info.get("icon", "") or "").strip()
        if app_icon.startswith(("https://", "http://", "/v2/")):
            gui_rs.set_image_source_async(self.header.icon_head, icon_name=app_icon, size=100)

        # Keep secondary metadata such as the ODRS rating out of InfosHead's
        # left-side information column. An overlay lets it occupy the free
        # top-right corner without changing the header's existing layout.
        self._header_overlay = Gtk.Overlay()
        self._header_overlay.add(self.header)

        self._build_name_line()
        self._build_developer_line()
        self._build_native_header_actions()
        self.pack_start(self._header_overlay, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_left(32)
        content.set_margin_right(32)
        content.set_margin_top(8)
        content.set_margin_bottom(24)
        scroller.add(content)
        self._content_scroller = scroller
        self._content_box = content

        self._last_content_widget = None
        # Body elements deferred until first map live here so they keep their
        # original position ahead of the dormant Featured section.
        self._deferred_body_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18
        )
        # Never let a container show_all expose the empty wrapper (or start
        # spinner animations) before the lazy body exists.
        self._deferred_body_box.set_no_show_all(True)
        self._content_box.pack_start(self._deferred_body_box, False, False, 0)
        self._build_featured_fill()
        self._body_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.pack_start(self._body_holder, True, True, 0)
        self._sync_extensions_tabs()

        # Screenshot lightbox: the whole page becomes a Gtk.Overlay so a zoomed
        # screenshot can cover the darkened page without leaving the app page.
        self._lightbox_pixbuf = None
        self._lightbox_scaled = None
        self._lightbox_scaled_key = None
        self._lightbox_frame = None
        self._lightbox_request_id = 0
        self._screenshot_lightbox = Gtk.EventBox()
        self._screenshot_lightbox.set_no_show_all(True)
        self._screenshot_lightbox.set_can_focus(True)
        # The backdrop shade comes from the .linuxtoys-screenshot-lightbox CSS
        # class (style.css) — no Python draw handlers needed.
        self._screenshot_lightbox.get_style_context().add_class(
            "linuxtoys-screenshot-lightbox"
        )
        self._screenshot_lightbox.connect(
            "realize", self._on_screenshot_lightbox_realize
        )
        self._screenshot_lightbox.connect(
            "button-press-event", self._on_lightbox_clicked
        )
        self._screenshot_lightbox.connect(
            "key-press-event", self._on_lightbox_key_press
        )
        lightbox_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._lightbox_image = Gtk.Image()
        self._lightbox_image.set_hexpand(True)
        self._lightbox_image.set_vexpand(True)
        self._lightbox_image.set_margin_start(48)
        self._lightbox_image.set_margin_end(48)
        self._lightbox_image.set_margin_top(32)
        self._lightbox_image.set_margin_bottom(32)
        self._lightbox_image.connect(
            "size-allocate", self._on_lightbox_image_allocate
        )
        gui_rs.screenshot_bind_lightbox(
            self._screenshot_lightbox, self._lightbox_image
        )
        lightbox_content.pack_start(self._lightbox_image, True, True, 0)
        zoom_hint = Gtk.Label()
        zoom_hint.set_markup(
            "<span foreground='#CCCCCC' size='small'>{}</span>".format(
                GLib.markup_escape_text(
                    self.translations.get(
                        "app_page_screenshot_zoom_hint",
                        "Click or press Esc to return",
                    )
                )
            )
        )
        zoom_hint.set_halign(Gtk.Align.CENTER)
        zoom_hint.set_margin_bottom(12)
        lightbox_content.pack_start(zoom_hint, False, False, 0)
        self._screenshot_lightbox.add(lightbox_content)

        self._page_overlay = Gtk.Overlay()
        page_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        page_content.set_border_width(12)
        for child in self.get_children():
            expand, fill, padding, _pack_type = self.query_child_packing(child)
            self.remove(child)
            page_content.pack_start(child, expand, fill, padding)
        self._page_overlay.add(page_content)
        self._page_overlay.add_overlay(self._screenshot_lightbox)
        # Container.add() on a Gtk.Box packs non-expanding: the overlay must
        # take the whole remaining page area, not just its natural size.
        self.pack_start(self._page_overlay, True, True, 0)

        # Re-evaluate only after GTK has wrapped/measured the real page contents.
        # Do not schedule Featured from every intermediate GTK allocation.
        # Initial population comes from map; window resizing is handled by the
        # single top-level settled-resize coordinator.
        self.connect("map", self._schedule_featured_fill)

    def _ensure_deferred_content(self):
        """Build the expensive screenshot/description body once, on first map."""
        if self._destroyed or self._deferred_content_built:
            return
        self._deferred_content_built = True

        # Appended to a box packed before Featured in __init__, preserving the
        # original relative order (screenshots, description, then Featured).
        screenshots = self.script_info.get("screenshots") or []
        if screenshots:
            screenshot_viewer = self._build_screenshot_viewer(screenshots)
            self._deferred_body_box.pack_start(screenshot_viewer, False, False, 0)
            self._last_content_widget = screenshot_viewer

        # Restore Featured measurement to this tail until a notice is populated.
        self._privacy_fallback_widget = self._last_content_widget
        self._privacy_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._privacy_holder.set_no_show_all(True)
        self._deferred_body_box.pack_start(self._privacy_holder, False, False, 0)

        long_description = str(self.script_info.get("long_description", "") or "").strip()
        long_description_blocks = self.script_info.get("long_description_blocks") or []
        if long_description_blocks and self.script_info.get("long_description_format") == "appstream":
            description = self._build_translatable_appstream_description(long_description_blocks)
            self._deferred_body_box.pack_start(description, False, False, 0)
            self._description_widget = description
            self._last_content_widget = description
            self._deferred_has_description = True
        elif long_description:
            description = self._build_long_description(
                long_description,
                self.script_info.get("long_description_format") == "markdown",
            )
            self._deferred_body_box.pack_start(description, False, False, 0)
            self._description_widget = description
            self._last_content_widget = description
            self._deferred_has_description = True
        self._pkgbuild_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._pkgbuild_holder.set_no_show_all(True)
        self._deferred_body_box.pack_start(self._pkgbuild_holder, False, False, 0)
        self._refresh_pkgbuild_holder()
        if self._deferred_body_box.get_children():
            self._deferred_body_box.set_no_show_all(False)
            self._deferred_body_box.show_all()
            self._refresh_privacy_notice()

    def _position_privacy_notice(self, *, above_description: bool) -> None:
        holder = self._privacy_holder
        box = self._deferred_body_box
        if holder is None or box is None:
            return
        siblings = [child for child in box.get_children() if child is not holder]
        desc = self._description_widget
        if desc in siblings:
            position = siblings.index(desc) + (0 if above_description else 1)
        else:
            position = len(siblings)
        box.reorder_child(holder, position)

    def _clear_privacy_notice(self):
        holder = self._privacy_holder
        if holder is None:
            return
        for child in holder.get_children():
            holder.remove(child)
            child.destroy()
        holder.set_no_show_all(True)
        holder.hide()
        if self._last_content_widget is holder:
            if self._deferred_has_description:
                self._last_content_widget = self._description_widget
            else:
                self._last_content_widget = self._privacy_fallback_widget

    def _flatpak_privacy_entry(self):
        selected = dict(self._selected_install_info or {})
        if flatpak_privacy.supported_remote(selected) is not None:
            return selected
        candidates = [self.script_info]
        candidates.extend(
            option
            for option in (self.script_info.get("source_options") or ())
            if isinstance(option, dict)
        )
        for option in candidates:
            if flatpak_privacy.supported_remote(option) is not None:
                return dict(option)
        return None

    def _refresh_privacy_notice(self):
        holder = self._privacy_holder
        if holder is None:
            return
        self._privacy_request_generation += 1
        generation = self._privacy_request_generation
        self._clear_privacy_notice()

        flatpak_entry = self._flatpak_privacy_entry()
        if flatpak_entry is not None:
            entry = flatpak_entry
            source_key = self._source_key(entry)
            self._privacy_source_key = source_key

            def worker():
                try:
                    payload = flatpak_privacy.fetch_notice(entry)
                except Exception as exc:
                    print(f"Flatpak privacy metadata lookup failed: {exc}", flush=True)
                    payload = None
                GLib.idle_add(
                    self._finish_privacy_notice,
                    generation,
                    source_key,
                    payload,
                )

            threading.Thread(
                target=worker,
                daemon=True,
                name="linuxtoys-flatpak-privacy-probe",
            ).start()
            return

        entry = dict(self._selected_install_info or {})
        source_key = self._source_key(entry)
        self._privacy_source_key = source_key
        payload = snap_privacy.notice_payload(entry)
        if payload is None:
            self._schedule_featured_fill()
            return
        GLib.idle_add(self._finish_privacy_notice, generation, source_key, payload)

    def _finish_privacy_notice(self, generation, source_key, payload):
        if self._destroyed or generation != self._privacy_request_generation:
            return False
        if source_key != self._privacy_source_key:
            return False
        expected = self._flatpak_privacy_entry()
        if expected is None:
            expected = dict(self._selected_install_info or {})
        if source_key != self._source_key(expected):
            return False
        holder = self._privacy_holder
        if holder is None:
            return False
        if not payload:
            self._clear_privacy_notice()
            self._schedule_featured_fill()
            return False
        try:
            notice = flatpak_privacy.localize_notice(payload, self.translations)
            populated = gui_rs.populate_app_page_privacy_notice(
                holder,
                title=notice["title"],
                source=notice["source"],
                rows=notice["rows"],
                expand_label=self.translations.get("sidebar_expand", "Expand"),
                collapse_label=self.translations.get("sidebar_collapse", "Collapse"),
                on_toggle=self._schedule_featured_fill,
            )
        except Exception as exc:
            print(f"Privacy notice failed: {exc}", flush=True)
            populated = False
        if not populated:
            self._clear_privacy_notice()
            self._schedule_featured_fill()
            return False
        has_red_rows = any(
            int(row.get("level", 0) or 0) >= 2
            for row in notice.get("rows") or ()
            if isinstance(row, dict)
        )
        self._position_privacy_notice(above_description=has_red_rows)
        holder.set_no_show_all(False)
        holder.show_all()
        if not has_red_rows or not self._deferred_has_description:
            self._last_content_widget = holder
        self._schedule_featured_fill()
        return False

    def _pkgbuild_entry(self):
        candidates = [self._selected_install_info or {}, self.script_info or {}]
        for entry in candidates:
            if aur_pkgbuild.is_aur_entry(entry) and aur_pkgbuild.package_name(entry):
                return dict(entry)
        return None

    def _clear_pkgbuild_holder(self):
        holder = self._pkgbuild_holder
        self._pkgbuild_request_generation += 1
        self._pkgbuild_expanded = False
        self._pkgbuild_package = None
        self._pkgbuild_toggle_icon = None
        self._pkgbuild_toggle_label = None
        self._pkgbuild_revealer = None
        self._pkgbuild_status = None
        self._pkgbuild_spinner = None
        self._pkgbuild_scroller = None
        self._pkgbuild_view = None
        self._pkgbuild_tags = {}
        if holder is None:
            return
        for child in holder.get_children():
            holder.remove(child)
            child.destroy()
        holder.set_no_show_all(True)
        holder.hide()

    def _refresh_pkgbuild_holder(self):
        holder = self._pkgbuild_holder
        if holder is None:
            return
        self._clear_pkgbuild_holder()
        entry = self._pkgbuild_entry()
        if entry is None:
            return
        package = aur_pkgbuild.package_name(entry)
        if not package:
            return
        self._pkgbuild_package = package
        self._pkgbuild_holder.set_no_show_all(False)
        holder.pack_start(self._build_pkgbuild_card(), False, False, 0)
        holder.show_all()
        self._schedule_featured_fill()

    def _build_pkgbuild_card(self):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for css_class in ("linuxtoys-app-privacy-notice", "linuxtoys-app-pkgbuild"):
            card.get_style_context().add_class(css_class)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.set_halign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name(
            resolve_symbolic_icon("text-x-generic-symbolic"), Gtk.IconSize.BUTTON
        )
        header.pack_start(icon, False, False, 0)
        title = Gtk.Label()
        title.set_markup('<span weight="bold" size="large">PKGBUILD</span>')
        header.pack_start(title, False, False, 0)
        card.pack_start(header, False, False, 0)

        expand_label = self.translations.get("sidebar_expand", "Expand")
        collapse_label = self.translations.get("sidebar_collapse", "Collapse")
        toggle = Gtk.Button()
        toggle.set_relief(Gtk.ReliefStyle.NONE)
        toggle.set_halign(Gtk.Align.CENTER)
        toggle.get_style_context().add_class("linuxtoys-app-privacy-toggle")
        toggle_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        toggle_content.set_halign(Gtk.Align.CENTER)
        toggle_content.set_valign(Gtk.Align.CENTER)
        toggle_icon = Gtk.Image.new_from_icon_name(
            resolve_symbolic_icon("pan-down-symbolic"), Gtk.IconSize.BUTTON
        )
        toggle_label = Gtk.Label(label=expand_label)
        toggle_content.pack_start(toggle_icon, False, False, 0)
        toggle_content.pack_start(toggle_label, False, False, 0)
        toggle.add(toggle_content)
        toggle.set_tooltip_text(expand_label)
        toggle.connect("clicked", self._on_pkgbuild_toggle)
        card.pack_start(toggle, False, False, 0)
        self._pkgbuild_toggle_icon = toggle_icon
        self._pkgbuild_toggle_label = toggle_label
        self._pkgbuild_collapse_label = collapse_label

        status = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status.set_halign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.set_size_request(18, 18)
        status.pack_start(spinner, False, False, 0)
        self._pkgbuild_status = status
        self._pkgbuild_spinner = spinner

        view = Gtk.TextView()
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_monospace(True)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.get_style_context().add_class("linuxtoys-app-pkgbuild-text")
        self._create_pkgbuild_tags(view.get_buffer())
        self._pkgbuild_view = view

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_min_content_height(120)
        scroller.set_max_content_height(420)
        scroller.set_propagate_natural_height(True)
        scroller.add(view)
        scroller.set_no_show_all(True)
        self._pkgbuild_scroller = scroller

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        body.pack_start(status, False, False, 0)
        body.pack_start(scroller, False, False, 0)

        revealer = Gtk.Revealer()
        revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        revealer.add(body)
        revealer.set_reveal_child(False)
        revealer.set_no_show_all(True)
        card.pack_start(revealer, False, False, 0)
        self._pkgbuild_revealer = revealer
        return card

    def _create_pkgbuild_tags(self, buffer):
        settings = Gtk.Settings.get_default()
        dark = False
        if settings is not None:
            theme = str(settings.props.gtk_theme_name or "").lower()
            dark = bool(settings.props.gtk_application_prefer_dark_theme) or theme.endswith(
                ("-dark", ":dark", "dark")
            )
        if dark:
            palette = {
                "comment": "#8b949e",
                "string": "#98c379",
                "variable": "#61afef",
                "keyword": "#c678dd",
                "function": "#e5c07b",
                "number": "#d19a66",
            }
        else:
            palette = {
                "comment": "#6a737d",
                "string": "#22863a",
                "variable": "#005cc5",
                "keyword": "#6f42c1",
                "function": "#b35900",
                "number": "#b35900",
            }
        tags = {}
        for kind, color in palette.items():
            tag = Gtk.TextTag.new(f"pkgbuild-{kind}")
            tag.set_property("foreground", color)
            if kind == "comment":
                tag.set_property("style", Pango.Style.ITALIC)
            elif kind in ("keyword", "function"):
                tag.set_property("weight", Pango.Weight.BOLD)
            buffer.get_tag_table().add(tag)
            tags[kind] = tag
        self._pkgbuild_tags = tags

    def _apply_pkgbuild_highlight(self):
        view = self._pkgbuild_view
        if view is None or not self._pkgbuild_tags:
            return
        buffer = view.get_buffer()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        for start, end, kind in aur_pkgbuild.highlight_spans(text):
            tag = self._pkgbuild_tags.get(kind)
            if tag is None:
                continue
            buffer.apply_tag(
                tag,
                buffer.get_iter_at_offset(start),
                buffer.get_iter_at_offset(end),
            )

    def _on_pkgbuild_toggle(self, button):
        self._set_pkgbuild_expanded(not self._pkgbuild_expanded, button)

    def _set_pkgbuild_expanded(self, expanded, button=None):
        if self._pkgbuild_revealer is None:
            return
        self._pkgbuild_expanded = expanded
        collapse_label = getattr(self, "_pkgbuild_collapse_label", "Collapse")
        expand_label = self.translations.get("sidebar_expand", "Expand")
        if self._pkgbuild_toggle_icon is not None:
            icon_name = "pan-up-symbolic" if expanded else "pan-down-symbolic"
            self._pkgbuild_toggle_icon.set_from_icon_name(
                resolve_symbolic_icon(icon_name), Gtk.IconSize.BUTTON
            )
        if self._pkgbuild_toggle_label is not None:
            self._pkgbuild_toggle_label.set_label(collapse_label if expanded else expand_label)
        if button is not None:
            button.set_tooltip_text(collapse_label if expanded else expand_label)

        if expanded:
            self._pkgbuild_revealer.set_no_show_all(False)
            self._pkgbuild_revealer.show_all()
            self._pkgbuild_revealer.set_reveal_child(True)
            self._load_pkgbuild()
        else:
            self._pkgbuild_request_generation += 1
            self._pkgbuild_revealer.set_reveal_child(False)
            if self._pkgbuild_spinner is not None:
                self._pkgbuild_spinner.stop()
            if self._pkgbuild_status is not None:
                self._pkgbuild_status.hide()
            if self._pkgbuild_scroller is not None:
                self._pkgbuild_scroller.hide()
            if self._pkgbuild_view is not None:
                self._pkgbuild_view.get_buffer().set_text("")
        self._schedule_featured_fill()

    def _load_pkgbuild(self):
        package = self._pkgbuild_package
        if not package or self._pkgbuild_view is None:
            return
        self._pkgbuild_request_generation += 1
        generation = self._pkgbuild_request_generation
        self._pkgbuild_view.get_buffer().set_text("")
        self._pkgbuild_scroller.hide()
        self._pkgbuild_status.show_all()
        self._pkgbuild_spinner.start()

        def worker():
            try:
                text = aur_pkgbuild.fetch_pkgbuild(package)
                error = None
            except Exception as exc:
                text = ""
                error = str(exc)
            GLib.idle_add(self._finish_pkgbuild_load, generation, text, error)

        threading.Thread(
            target=worker,
            daemon=True,
            name="linuxtoys-aur-pkgbuild",
        ).start()

    def _finish_pkgbuild_load(self, generation, text, error):
        if self._destroyed or generation != self._pkgbuild_request_generation:
            return False
        if not self._pkgbuild_expanded or self._pkgbuild_view is None:
            return False
        if self._pkgbuild_spinner is not None:
            self._pkgbuild_spinner.stop()
        if self._pkgbuild_status is not None:
            self._pkgbuild_status.hide()
        if error is not None:
            label = self.translations.get("error_label", "Error")
            text = f"{label}: {error}"
        self._pkgbuild_view.get_buffer().set_text(text)
        self._apply_pkgbuild_highlight()
        self._pkgbuild_scroller.show_all()
        self._schedule_featured_fill()
        return False

    def _build_featured_fill(self):
        """Create a dormant Featured section used only when the page has spare height."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_no_show_all(True)

        separator = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        box.pack_start(separator, False, False, 0)

        label = Gtk.Label(
            label=self.translations.get("featured_scripts", "Try These")
        )
        label.set_halign(Gtk.Align.START)
        label.set_markup(f"<big><b>{label.get_text()}</b></big>")
        label.get_style_context().add_class("title-2")
        box.pack_start(label, False, False, 0)

        # The first visible row is a FlowBox. GTK can therefore reflow it from
        # the real app-page allocation without the Featured section establishing
        # its own window width. The rows below inherit the resulting column count.
        flowbox = _WidthNeutralFeaturedFlowBox()
        flowbox.set_selection_mode(Gtk.SelectionMode.NONE)
        flowbox.set_homogeneous(True)
        flowbox.set_min_children_per_line(1)
        flowbox.set_max_children_per_line(5)
        flowbox.set_column_spacing(16)
        flowbox.set_row_spacing(18)
        flowbox.set_valign(Gtk.Align.START)
        flowbox.set_hexpand(True)
        flowbox.connect("size-allocate", self._on_featured_flowbox_allocate)
        box.pack_start(flowbox, False, False, 0)

        grid = _WidthNeutralFeaturedGrid()
        grid.set_valign(Gtk.Align.START)
        grid.set_column_homogeneous(True)
        # Large Featured cards span two rows. Without homogeneous grid rows, GTK
        # is free to satisfy overlapping two-row height requests by distributing
        # height unevenly between individual rows, so the exact same card can look
        # taller or shorter depending on neighboring large-card placements. Keep
        # every lower-grid row at one shared height; a large card then always owns
        # exactly two identical rows plus the row spacing.
        grid.set_row_homogeneous(True)
        grid.set_column_spacing(22)
        grid.set_row_spacing(18)
        box.pack_start(grid, False, False, 0)

        self._featured_fill_box = box
        self._featured_fill_flowbox = flowbox
        self._featured_fill_grid = grid
        self._content_box.pack_start(box, False, False, 0)

    def _on_featured_flowbox_allocate(self, flowbox, allocation):
        """Derive columns directly from this width-neutral FlowBox allocation."""
        available_width = int(allocation.width)
        if available_width <= 1:
            return False

        self._featured_flow_width = available_width
        if getattr(self.parent, "_window_resize_pending", False):
            # Record geometry only. Column arithmetic and rebuilding wait for the
            # single settled-resize pass.
            return False

        # 128px is only the hard minimum size request of an ordinary script
        # widget; it is not a useful layout column width. At normal app-page
        # widths it trivially allows all five columns (~704px total), which is why
        # the previous implementation effectively stayed at five columns.
        #
        # Use a dedicated *layout* minimum instead. Cards remain free to expand
        # homogeneously beyond this width; this value only controls when another
        # column is allowed to appear.
        minimum_card_width = 280

        spacing = int(flowbox.get_column_spacing())
        columns = max(
            1,
            (available_width + spacing)
            // (minimum_card_width + spacing),
        )

        max_columns = 5
        categories_flowbox = getattr(self.parent, "categories_flowbox", None)
        if categories_flowbox is not None:
            configured = int(categories_flowbox.get_max_children_per_line())
            if configured > 0:
                max_columns = configured
        columns = min(max_columns, int(columns))

        # Re-evaluate on *every* meaningful FlowBox allocation. This is what
        # makes shrinking symmetric with growing: a 4-column layout cannot stay
        # latched merely because it was previously locked to four children.
        if columns != self._featured_flow_columns:
            self._featured_flow_columns = columns
            self._featured_fill_measuring_retry = False
            flowbox.set_min_children_per_line(columns)
            flowbox.set_max_children_per_line(columns)
            self._featured_fill_signature = None
            self._schedule_featured_fill()

        return False

    def _schedule_featured_fill(self, *_args):
        if self._destroyed:
            return False

        if getattr(self.parent, "_window_resize_pending", False):
            return False

        if self._featured_fill_source is not None:
            GLib.source_remove(self._featured_fill_source)
        self._featured_fill_source = GLib.timeout_add(
            120, self._refresh_featured_fill
        )
        return False

    def on_window_resize_settled(self, *, size_changed=True):
        """Consume final window geometry once after the global resize debounce."""
        if self._destroyed:
            return False

        # Re-evaluate FlowBox columns from its final allocation. The handler only
        # rebuilds when the calculated column count actually changes.
        flowbox = self._featured_fill_flowbox
        if flowbox is not None:
            allocation = flowbox.get_allocation()
            self._on_featured_flowbox_allocate(flowbox, allocation)

        # Wrapped TextViews need a final height-for-width fit, but not one for
        # every intermediate allocation produced during the drag.
        for view in tuple(self._responsive_textviews):
            try:
                self._fit_markdown_view_height(view)
            except (RuntimeError, AttributeError):
                pass

        # Screenshot presentation stays fixed, but source variant selection follows
        # the final allocation in both grow and shrink directions.
        if self.screenshot_stack is not None:
            for frame in self._screenshot_frames:
                if not getattr(frame, "_linuxtoys_screenshot_requested_url", ""):
                    # Never start a lazy frame just because the window resized.
                    continue
                try:
                    self._on_screenshot_size_allocate(frame, frame.get_allocation())
                except (RuntimeError, AttributeError):
                    pass

        self._featured_fill_signature = None if size_changed else self._featured_fill_signature
        self._schedule_featured_fill()
        return False

    def _clear_featured_fill(self):
        self.parent._clear_featured_selection()
        if self._featured_fill_flowbox is not None:
            for child in self._featured_fill_flowbox.get_children():
                child.destroy()
        if self._featured_fill_grid is not None:
            for child in self._featured_fill_grid.get_children():
                child.destroy()

    def _refresh_featured_fill(self):
        """Fill only the viewport space below the page's actual rendered content."""
        self._ensure_deferred_content()
        self._featured_fill_source = None
        if self._destroyed or self._featured_fill_box is None:
            return False

        # Remote screenshots begin life as tiny spinners. Measuring at that point
        # makes the page look artificially empty and can massively over-populate
        # Featured. Wait until every screenshot has either loaded or failed.
        if self._screenshot_initial_pending():
            self._featured_fill_box.hide()
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False

        viewport_height = self._content_scroller.get_allocated_height()
        viewport_width = self._content_scroller.get_allocated_width()
        if viewport_height <= 1 or viewport_width <= 1:
            return False

        # Measure from the last real app-page widget directly. Featured is packed
        # after that widget, so its visibility cannot change this bottom edge.
        # Do NOT hide/show Featured merely to measure: doing so causes another GTK
        # size-allocation, which schedules another refresh and briefly destroys the
        # pointer/tooltip state of the cards.
        last_widget = self._last_content_widget
        pkgbuild_holder = self._pkgbuild_holder
        if pkgbuild_holder is not None and pkgbuild_holder.get_visible():
            last_widget = pkgbuild_holder
        if last_widget is not None:
            allocation = last_widget.get_allocation()
            used_bottom = allocation.y + allocation.height
        else:
            # An app with neither screenshots nor a long description has no body
            # content below the content box's top margin.
            used_bottom = self._content_box.get_margin_top()

        # Scrolling is determined solely by the normal app-page content. Featured
        # must never be the reason an app page acquires a scrollbar or asks GTK for
        # a larger window.
        bottom_margin = self._content_box.get_margin_bottom()
        base_height = used_bottom + bottom_margin
        if base_height >= viewport_height:
            self._featured_fill_box.hide()
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False
        if not getattr(self.parent, "all_scripts", None):
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False

        parent = self.parent
        eligible = parent._eligible_featured_scripts()
        if not eligible:
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False

        # On the first pass the FlowBox has not reported its width yet. Expose
        # the empty section transparently once so its size-allocate handler can
        # derive the real column count without building throwaway cards; fall
        # back to the legacy measuring population if no allocation arrives.
        if (
            self._featured_flow_columns is None
            and not self._featured_fill_measuring_retry
        ):
            self._featured_fill_measuring_retry = True
            self._featured_fill_box.set_opacity(0.0)
            for child in self._featured_fill_box.get_children():
                child.show_all()
            self._featured_fill_box.show()
            self._featured_fill_flowbox.queue_resize()
            self._schedule_featured_fill()
            return False

        children = self._featured_fill_box.get_children()
        separator = children[0]
        label = children[1]
        card_width, fallback_card_height = parent._get_featured_card_size()

        # App-page Featured has its own ordinary-card geometry. Once the measuring
        # FlowBox has been allocated, use the height GTK actually gave those cards
        # instead of the representative main-menu card height. This keeps a large
        # card exactly two app-page rows tall.
        measured_row_height = 0
        for flow_child in self._featured_fill_flowbox.get_children():
            try:
                child = flow_child.get_child()
                height = int((child or flow_child).get_allocated_height())
            except (AttributeError, RuntimeError, TypeError):
                height = 0
            if height > 1:
                measured_row_height = max(measured_row_height, height)

        card_height = measured_row_height or int(fallback_card_height)
        fixed_height = (
            separator.get_preferred_height()[1]
            + label.get_preferred_height()[1]
            + card_height
            + (self._featured_fill_box.get_spacing() * 3)
        )

        capacity = parent.calculate_featured_capacity(
            viewport_height,
            used_bottom,
            fixed_height=fixed_height,
            row_spacing=self._featured_fill_grid.get_row_spacing(),
            bottom_padding=bottom_margin,
        )
        if capacity is None:
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False

        # The first row belongs to the FlowBox. Before it has measured the real
        # allocation, give it the maximum candidate count so natural wrapping can
        # discover the actual number that fits. After that, its observed count is
        # authoritative for every lower Grid row.
        max_columns = 5
        categories_flowbox = getattr(parent, "categories_flowbox", None)
        if categories_flowbox is not None:
            configured = int(categories_flowbox.get_max_children_per_line())
            if configured > 0:
                max_columns = configured

        measuring_columns = self._featured_flow_columns is None
        columns = int(self._featured_flow_columns or max_columns)
        columns = max(1, min(max_columns, columns))
        # calculate_featured_capacity() is shared with the main menu and therefore
        # bases its row count on the main-menu representative card. Recalculate only
        # the app-page lower-grid rows from the measured FlowBox row height.
        available_grid_height = int(capacity.get("available_rows_height", 0))
        grid_row_spacing = max(0, int(self._featured_fill_grid.get_row_spacing()))
        if available_grid_height < card_height:
            grid_rows = 0
        else:
            grid_rows = 1 + (
                available_grid_height - card_height
            ) // (card_height + grid_row_spacing)
        grid_rows = max(0, int(grid_rows))
        rows = 1 + grid_rows

        # App-page Featured has two distinct layout regions:
        #   1. the first FlowBox row, which is always ordinary cards and exists
        #      primarily to measure the real number of columns;
        #   2. the lower Grid, which holds big cards and large two-row cards.
        #
        # Keep their capacities separate so the measuring row can never be
        # interpreted as space available to a card in the lower Grid.
        first_row_count = columns
        grid_slot_count = grid_rows * columns
        eligible_count = len(eligible)

        # Big cards occupy 5x2 cells (5 rows by 2 columns) in the lower grid; the measuring FlowBox row
        # is always ordinary, so only the lower-grid rows authorize a big card.
        if measuring_columns:
            big_count = 0
        else:
            big_count = parent._calculate_featured_big_count(grid_rows, columns)
        max_big_grid = (grid_rows // 5) * (columns // 2)
        big_count = min(
            big_count,
            max_big_grid,
            max(0, eligible_count - first_row_count),
        )
        blocked = parent._featured_big_reserved_cells(columns, big_count)

        large_count = parent._calculate_featured_large_count(
            grid_rows, columns, eligible_count
        )
        # A large card may only consume two rows in the lower Grid. Clamp the
        # shared main-menu heuristic to the physical capacity of that region,
        # avoiding big-card cells, before converting Grid slots into an item count.
        max_grid_large_count = max(0, grid_rows // 2) * columns
        large_count = min(
            large_count,
            max_grid_large_count,
            parent._max_featured_large_slots(grid_rows, columns, blocked),
            max(0, eligible_count - first_row_count),
        )

        # A big card consumes 10 cells but counts as one item, so it adds
        # 9 extra slots beyond its own item slot.
        grid_item_count = max(0, grid_slot_count - large_count - 9 * big_count)
        count = min(
            eligible_count,
            first_row_count + grid_item_count,
        )

        if measuring_columns:
            # During the provisional measuring pass the FlowBox receives the
            # maximum possible ordinary-card row and the lower Grid stays empty.
            big_count = 0
            count = min(eligible_count, max(count, max_columns))

        current_key = parent._featured_script_key(self.script_info)
        if measuring_columns:
            scripts = parent.select_featured_scripts_for_app_page(
                count,
                exclude_keys={current_key},
                category=self.script_info.get("category"),
            )
            big_count = 0
        else:
            planned_big_count = big_count
            scripts = []
            selected_keys = {current_key}
            for _ in range(3):
                remaining_count = count - len(scripts)
                if remaining_count > 0:
                    extra = parent.select_featured_scripts_for_app_page(
                        remaining_count,
                        exclude_keys=selected_keys,
                        category=self.script_info.get("category"),
                    )
                    if not extra:
                        break
                    for script in extra:
                        selected_keys.add(parent._featured_script_key(script))
                    scripts.extend(extra)
                if not scripts:
                    break

                # Clamp big_count based on available ordinary cards for the
                # first FlowBox row, then refit the selection if the lower grid
                # cannot provide the planned number of big-eligible cards.
                requested_big_count = min(
                    planned_big_count,
                    max(0, len(scripts) - min(columns, len(scripts))),
                )
                scripts, actual_big_count = parent.assign_featured_big_scripts(
                    scripts, requested_big_count, exclude_keys={current_key}
                )
                blocked = parent._featured_big_reserved_cells(columns, actual_big_count)
                trial_large_count = min(
                    large_count,
                    parent._max_featured_large_slots(grid_rows, columns, blocked),
                    max(0, len(scripts) - actual_big_count - columns),
                    max(0, grid_slot_count - 10 * actual_big_count),
                    max(0, (grid_rows // 2) * columns),
                )
                needed_grid_items = max(
                    0,
                    grid_slot_count - trial_large_count - 9 * actual_big_count,
                )
                needed_count = min(
                    eligible_count,
                    first_row_count + needed_grid_items,
                )
                if needed_count > len(scripts):
                    count = needed_count
                    continue
                if needed_count < len(scripts):
                    scripts = scripts[:needed_count]
                big_count = actual_big_count
                large_count = trial_large_count
                break
            else:
                if scripts:
                    big_count = actual_big_count
                    large_count = trial_large_count
        if not scripts:
            self._clear_featured_fill()
            self._featured_fill_signature = None
            return False

        # Reclamp large_count after actual big_count with blocked cells, the
        # first ordinary FlowBox row, and the lower-grid slot capacity.
        blocked = parent._featured_big_reserved_cells(columns, big_count)
        large_count = min(
            0 if measuring_columns else large_count,
            parent._max_featured_large_slots(grid_rows, columns, blocked),
            max(0, len(scripts) - big_count - columns),
            max(0, grid_slot_count - 10 * big_count),
            max(0, (grid_rows // 2) * columns),
        )
        count = len(scripts)

        # Geometry is the stable signature. Do not randomize the app-page selection
        # on every size-allocation callback.
        geometry = (rows, columns, large_count, big_count, count)
        previous_geometry = (
            self._featured_fill_signature[:5]
            if self._featured_fill_signature
            else None
        )
        if (
            geometry == previous_geometry
            and self._featured_fill_flowbox.get_children()
        ):
            if not self._featured_fill_box.get_visible():
                for child in self._featured_fill_box.get_children():
                    child.show_all()
                self._featured_fill_box.show()

            # The first populated layout is deliberately rendered at opacity 0 so
            # GTK can account for its real height without flashing the provisional
            # row count. This is the follow-up pass, so reveal the settled layout.
            if not self._featured_fill_first_draw:
                self._featured_fill_box.set_opacity(1.0)
            return False

        self._clear_featured_fill()

        # Partition scripts so the first FlowBox row is ordinary cards only,
        # and big cards (along with any remaining ordinary cards) go to the lower Grid.
        if measuring_columns:
            first_row_scripts = scripts[:max_columns]
            remaining_scripts = []
        else:
            big_scripts = scripts[:big_count]
            ordinary_scripts = scripts[big_count:]
            first_row_scripts = ordinary_scripts[:columns]
            remaining_scripts = big_scripts + ordinary_scripts[columns:]

        # App-page Featured keeps its unique two-stage layout: the first row is
        # still a FlowBox and remains the sole authority for the real column count.
        # Only the lower-grid assignment is planned in Rust. The app-page candidate
        # selection above (Myket affinity first) is intentionally unchanged.
        large_count = min(
            0 if measuring_columns else large_count,
            len(remaining_scripts),
            max(0, grid_rows // 2) * columns,
        )
        # After big cards are placed in remaining_slots, further clamp large_count
        # to avoid overlap and respect remaining slot capacity.
        large_count = min(large_count, len(remaining_scripts))

        prepared_widgets = []
        # Keep the exact row height established by the app-page measuring FlowBox.
        # Do not replace it with capacity["card_height"], which belongs to the main
        # Featured geometry.
        row_spacing = int(self._featured_fill_grid.get_row_spacing())
        large_height = (2 * card_height) + row_spacing
        big_height = (5 * card_height) + (4 * row_spacing)

        def finish_featured_widget(widget, script_info):
            parent._bind_featured_card(widget, script_info)
            prepared_widgets.append(widget)
            return widget

        # Preserve the measuring FlowBox behavior exactly: before its first real
        # allocation it receives max_columns ordinary cards and no lower-grid cards.
        first_row_widgets = parent.create_native_item_batch(
            self._featured_fill_flowbox, first_row_scripts
        )
        if first_row_widgets is None:
            raise RuntimeError("App-page Featured first row requires native GTK cards")
        for widget, script_info in zip(first_row_widgets, first_row_scripts):
            finish_featured_widget(widget, script_info)

        previous_large_positions = list(
            getattr(parent, "_featured_large_positions", set())
        )
        candidate_flags = [
            (
                bool(script.get("description_localized", False)),
                parent._is_linuxtoys_curated_featured(script),
            )
            for script in remaining_scripts
        ]

        grid_plan = _catalog_rs.featured_big_layout_plan(
            candidate_flags,
            grid_rows,
            columns,
            big_count,
            large_count,
            previous_large_positions,
            random.getrandbits(64),
        ) if remaining_scripts else []

        # Split plan entries: big (width==2,height==5), large (width==1,height==2), normal (1x1).
        big_entries = [
            (remaining_scripts[index], (column, row, width, height))
            for index, column, row, width, height in grid_plan
            if width > 1
        ]
        large_entries = [
            (remaining_scripts[index], (column, row))
            for index, column, row, width, height in grid_plan
            if width == 1 and height == 2
        ]
        normal_entries = [
            (remaining_scripts[index], (column, row))
            for index, column, row, width, height in grid_plan
            if width == 1 and height == 1
        ]

        # Create big 5x2 (5 rows by 2 columns) widgets in the lower grid (top-left positions).
        for script_info, (column, row, width, height) in big_entries:
            widget = parent.create_native_featured_big_widget(
                self._featured_fill_grid,
                script_info,
                (column, row),
                featured_height=big_height,
            )
            if widget is None:
                raise RuntimeError("App-page big Featured card creation failed")
            finish_featured_widget(widget, script_info)

        parent._featured_large_positions = {position for _script, position in large_entries}
        large_count = len(large_entries)
        big_count = len(big_entries)

        # Large Featured cards use the same two-row geometry as the main section.
        for script_info, position in large_entries:
            widget = parent.create_native_featured_large_widget(
                self._featured_fill_grid,
                script_info,
                position,
                featured_height=large_height,
            )
            if widget is None:
                widget = parent.create_item_widget(
                    script_info,
                    featured_large=True,
                    featured_height=large_height,
                )
                column, row = position
                self._featured_fill_grid.attach(widget, column, row, 1, 2)
            finish_featured_widget(widget, script_info)

        if normal_entries:
            normal_grid_widgets = parent.create_native_featured_grid_batch(
                self._featured_fill_grid, normal_entries
            )
            if normal_grid_widgets is None:
                raise RuntimeError("App-page Featured grid requires native GTK cards")
            for widget, (script_info, _position) in zip(
                normal_grid_widgets, normal_entries
            ):
                finish_featured_widget(widget, script_info)

        self._featured_fill_signature = (
            rows,
            columns,
            large_count,
            big_count,
            count,
            tuple(parent._featured_script_key(script) for script in scripts),
        )
        # _featured_fill_box has no-show-all enabled deliberately so the
        # AppPageView's initial page.show_all() cannot expose an unmeasured
        # Featured section. Reveal its descendants normally, then explicitly
        # show the no-show-all root once we know it fits.
        for child in self._featured_fill_box.get_children():
            child.show_all()

        if self._featured_fill_first_draw or self._featured_flow_columns is None:
            # Keep the provisional Featured layout fully allocated but visually
            # transparent. Unlike hide(), opacity does not remove it from GTK's
            # layout, so the next pass sees the same geometry that previously
            # caused the visible draw/redraw. This is a sh*tty solution to the
            # redraw problem but it's the best I could come up with. Any ideas?
            self._featured_fill_box.set_opacity(0.0)
            self._featured_fill_box.show()
            self._featured_fill_first_draw = False

            # Do not rely solely on size-allocate to produce the settling pass.
            # Schedule it explicitly after GTK has had a chance to allocate this
            # transparent first layout.
            self._schedule_featured_fill()
            return False

        self._featured_fill_box.set_opacity(1.0)
        self._featured_fill_box.show()
        parent.animate_item_batch(prepared_widgets)
        return False

    def language_render_ready(self):
        """Return True only when a hidden language rebuild is visually settled."""
        if self._destroyed or not self.get_realized():
            return False
        if self.get_allocated_width() <= 1 or self.get_allocated_height() <= 1:
            return False
        if self._content_scroller.get_allocated_width() <= 1:
            return False
        # Body content is built on first map; never advertise readiness before
        # screenshots and the long description actually exist.
        if not self._deferred_content_built:
            return False

        # Remote screenshot placeholders materially change page height when they
        # resolve, so never reveal a page measured against those placeholders.
        if self._screenshot_initial_pending():
            return False

        # Wrapped text height is deferred to idle after GTK knows its real width.
        # A pending fit means both page height and Featured capacity can still move.
        for view in tuple(self._responsive_textviews):
            if getattr(view, "_markdown_fit_source", None) is not None:
                return False
            if view.get_allocated_width() <= 1:
                return False

        # App-page Featured is deliberately a two-pass layout.  Wait until neither
        # pass is queued and, when the section fits, until its provisional opacity-0
        # layout has reached the settled visible state.
        if self._featured_fill_source is not None:
            return False
        box = self._featured_fill_box
        if box is not None and box.get_visible():
            if self._featured_flow_columns is None:
                self._schedule_featured_fill()
                return False
            if box.get_opacity() < 0.999:
                self._schedule_featured_fill()
                return False

        return True

    @staticmethod
    def _normalized_language(value):
        return translate_helper.normalized_language(value)

    def _description_needs_translation(self):
        # Native AppStream metadata does not reliably preserve which locale
        # supplied the already-selected long description. Always offer the
        # best-effort translation action for native entries rather than hiding
        # it based on an uncertain locale. Flatpak entries retain locale
        # provenance, so keep the precise source-vs-target check for them.
        if self.script_info.get("appstream_source") != "flatpak":
            return True

        source = self._normalized_language(self.script_info.get("long_description_locale"))
        target = self._normalized_language(detect_system_language())
        return bool(source and target and source != target)

    def _build_translatable_appstream_description(self, blocks):
        self._description_original_blocks = blocks
        self._description_view = self._build_appstream_description(blocks)

        if not self._description_needs_translation():
            return self._description_view

        # Give the translation control its own compact row.  Gtk.Overlay does not
        # reserve layout space for overlays, so placing the button over the TextView
        # allowed the first wrapped lines to run underneath it.
        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        container.set_hexpand(True)

        button_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        button_row.set_hexpand(True)

        button = Gtk.Button()
        self._set_translation_button_symbol(button)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_halign(Gtk.Align.END)
        button.set_valign(Gtk.Align.CENTER)
        button.set_can_focus(False)
        button.set_tooltip_text(self.translations.get("app_page_translate", "Translate"))
        button.connect("clicked", self._on_translate_description_clicked)
        button_row.pack_end(button, False, False, 0)

        container.pack_start(button_row, False, False, 0)
        container.pack_start(self._description_view, False, False, 0)
        self._description_translation_button = button
        return container

    def _translation_cache_path(self):
        app_id = str(self.script_info.get("appstream_id") or self.script_info.get("id") or "").strip()
        return translate_helper.translation_cache_path(
            app_id,
            self._description_original_blocks,
            detect_system_language(),
        )

    def _load_cached_description_translation(self):
        return translate_helper.load_cached_description_translation(
            str(self.script_info.get("appstream_id") or self.script_info.get("id") or "").strip(),
            self._description_original_blocks,
            detect_system_language(),
        )

    def _save_cached_description_translation(self, blocks):
        translate_helper.save_cached_description_translation(
            str(self.script_info.get("appstream_id") or self.script_info.get("id") or "").strip(),
            self._description_original_blocks,
            blocks,
            detect_system_language(),
        )

    @staticmethod
    def _set_translation_button_symbol(button):
        """Use a bold text symbol without depending on a particular icon theme."""
        child = button.get_child()
        if child is not None:
            button.remove(child)
        label = Gtk.Label()
        label.set_markup("<b>文/A</b>")
        button.add(label)
        label.show()

    def _translate_description_blocks(self, blocks, target_language):
        return translate_helper.translate_blocks(blocks, target_language)

    def _on_translate_description_clicked(self, _button):
        if self._description_showing_translation:
            self._set_appstream_description_blocks(self._description_original_blocks)
            self._description_showing_translation = False
            self._description_translation_button.set_tooltip_text(
                self.translations.get("app_page_translate", "Translate")
            )
            return

        if self._description_translated_blocks is not None:
            self._show_description_translation(self._description_translated_blocks)
            return

        cached = self._load_cached_description_translation()
        if cached is not None:
            self._description_translated_blocks = cached
            self._show_description_translation(cached)
            return

        button = self._description_translation_button
        button.set_sensitive(False)
        child = button.get_child()
        if child is not None:
            button.remove(child)
        spinner = Gtk.Spinner()
        spinner.start()
        button.add(spinner)
        spinner.show()
        self._description_translation_spinner = spinner
        target = self._normalized_language(detect_system_language())

        def worker():
            try:
                translated = self._translate_description_blocks(
                    self._description_original_blocks, target
                )
                self._save_cached_description_translation(translated)
                GLib.idle_add(self._finish_description_translation, translated, None)
            except Exception as exc:
                print(f"AppStream description translation failed: {exc}", flush=True)
                GLib.idle_add(self._finish_description_translation, None, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_description_translation(self, translated, error):
        if self._destroyed:
            return False
        button = self._description_translation_button
        child = button.get_child() if button is not None else None
        if child is not None:
            button.remove(child)
        self._set_translation_button_symbol(button)
        button.set_sensitive(True)
        self._description_translation_spinner = None

        if translated is not None:
            self._description_translated_blocks = translated
            self._show_description_translation(translated)
        else:
            button.set_tooltip_text(
                self.translations.get("app_page_translate_failed", "Translation failed. Try again.")
            )
        return False

    def _show_description_translation(self, blocks):
        self._set_appstream_description_blocks(blocks)
        self._description_showing_translation = True
        self._description_translation_button.set_tooltip_text(
            self.translations.get("app_page_show_original", "Show original")
        )

    def _set_appstream_description_blocks(self, blocks):
        replacement = self._appstream_description_buffer(blocks)
        self._description_view.set_buffer(replacement)
        self._description_view.set_size_request(-1, 1)
        self._schedule_markdown_view_height_fit(self._description_view)
        self._featured_fill_signature = None
        self._schedule_featured_fill()

    def _appstream_description_buffer(self, blocks):
        """Build the AppStream description buffer in native Rust/GTK."""
        buffer = Gtk.TextBuffer()
        if not gui_rs.populate_appstream_buffer(buffer, blocks):
            raise RuntimeError("Native AppStream description rendering failed")
        return buffer

    def _build_appstream_description(self, blocks):
        """Render preserved AppStream XML semantics directly, without Markdown."""
        view = _WidthNeutralTextView()
        view.get_style_context().add_class("app-page-description")
        view.set_halign(Gtk.Align.FILL)
        view.set_valign(Gtk.Align.START)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_can_focus(False)
        view.set_focus_on_click(False)
        view.set_accepts_tab(False)
        view.set_left_margin(0)
        view.set_right_margin(0)
        view.set_pixels_above_lines(0)
        view.set_pixels_below_lines(0)
        view.set_hexpand(True)
        view.set_vexpand(False)
        view.set_size_request(-1, 1)
        view.set_buffer(self._appstream_description_buffer(blocks))
        view._markdown_fit_source = None
        self._responsive_textviews.append(view)
        view.connect("size-allocate", self._schedule_markdown_view_height_fit)
        view.connect("map", self._schedule_markdown_view_height_fit)
        return view

    def _build_long_description(self, text, is_markdown):
        if not is_markdown:
            description = Gtk.Label(label=text)
            description.set_halign(Gtk.Align.FILL)
            description.set_valign(Gtk.Align.START)
            description.set_xalign(0.0)
            description.set_line_wrap(True)
            description.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            description.set_selectable(False)
            description.set_can_focus(False)
            description.set_focus_on_click(False)
            return description

        # App-page Markdown is rendered directly from the source text instead of
        # going through Python-Markdown -> HTML -> TextBuffer. This deliberately
        # preserves source line structure: adjacent list items stay adjacent and
        # explicit blank lines stay blank lines, without HTML "loose list"
        # paragraphs introducing synthetic spacing.
        view = _WidthNeutralTextView()
        view.get_style_context().add_class("app-page-description")
        view.set_halign(Gtk.Align.FILL)
        view.set_valign(Gtk.Align.START)
        view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        view.set_editable(False)
        view.set_cursor_visible(False)
        view.set_can_focus(False)
        view.set_focus_on_click(False)
        view.set_accepts_tab(False)
        view.set_left_margin(0)
        view.set_right_margin(0)
        view.set_pixels_above_lines(0)
        view.set_pixels_below_lines(0)
        view.set_hexpand(True)

        view.set_buffer(self._markdown_to_textbuffer(text))

        # Gtk.TextView is scrollable and can otherwise claim spare vertical
        # allocation inside the page's viewport. Keep it height-for-content.
        # Measurement is deferred until GTK has completed wrapping/layout.
        view.set_vexpand(False)
        view.set_size_request(-1, 1)
        view._markdown_fit_source = None
        self._responsive_textviews.append(view)
        view.connect("size-allocate", self._schedule_markdown_view_height_fit)
        view.connect("map", self._schedule_markdown_view_height_fit)
        view.connect("button-release-event", self._on_markdown_link_clicked)
        return view

    def _markdown_to_textbuffer(self, md_text):
        """Render app-page Markdown into a Gtk.TextBuffer in native Rust/GTK."""
        buffer = Gtk.TextBuffer()
        if not gui_rs.populate_markdown_buffer(buffer, md_text):
            raise RuntimeError("Native Markdown rendering failed")
        return buffer

    def _schedule_markdown_view_height_fit(self, view, *_args):
        """Measure Markdown after GTK finishes the current layout pass."""
        if getattr(self.parent, "_window_resize_pending", False):
            return
        if getattr(view, "_markdown_fit_source", None) is None:
            view._markdown_fit_source = GLib.idle_add(
                self._fit_markdown_view_height,
                view,
                priority=GLib.PRIORITY_DEFAULT_IDLE,
            )

    def _fit_markdown_view_height(self, view):
        """Keep a wrapped Markdown TextView only as tall as its rendered text."""
        view._markdown_fit_source = None
        if getattr(self.parent, "_window_resize_pending", False):
            return False

        # If the widget has not received a real width yet, wait for the next
        # allocation. Text wrapping (and therefore height) depends on that width.
        if view.get_allocated_width() <= 1:
            return False

        buffer = view.get_buffer()
        if buffer.get_char_count() == 0:
            desired_height = 1
        else:
            end = buffer.get_end_iter()
            y, line_height = view.get_line_yrange(end)
            desired_height = max(1, y + line_height)

        current_height = view.get_size_request()[1]
        if current_height != desired_height:
            view.set_size_request(-1, desired_height)
            view.queue_resize()

        return False

    def _on_markdown_link_clicked(self, view, event):
        if event.button != 1:
            return False

        x, y = view.window_to_buffer_coords(
            Gtk.TextWindowType.WIDGET,
            int(event.x),
            int(event.y),
        )
        iterator = view.get_iter_at_location(x, y)
        if isinstance(iterator, tuple):
            iterator = iterator[-1]

        for tag in iterator.get_tags():
            name = str(tag.get_property("name") or "")
            if not name.startswith("md-link-"):
                continue
            try:
                url = bytes.fromhex(name[len("md-link-"):]).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                continue
            if url:
                try:
                    Gtk.show_uri_on_window(self.parent, url, Gdk.CURRENT_TIME)
                except Exception:
                    webbrowser.open(url)
                return True

        return False

    def _build_name_line(self):
        license_name = str(self.script_info.get("license", "") or "").strip()
        if not license_name:
            return

        name = adult_content.display_name_markup(
            str(self.script_info.get("name", "") or ""), self.script_info
        )
        license_markup = GLib.markup_escape_text(license_name)
        self._license_text = license_name
        self._name_markup = f"<big><big><b>{name}</b></big></big>"
        self._name_line_markup = (
            f'{self._name_markup}  <span size="small">{license_markup}</span>'
        )
        self.header.label_name.set_markup(self._name_line_markup)

        # License expressions can be arbitrarily long (for example compound SPDX
        # expressions or LicenseRef values). Do not let their natural width resize
        # the app page/window; keep the existing single-line presentation and
        # clip the license before it gets within 60 px of the top-right rating
        # summary. The fit is recomputed on every allocation (window resize).
        self.header.label_name.set_ellipsize(Pango.EllipsizeMode.END)
        self.header.label_name.connect(
            "size-allocate", self._on_name_label_allocate
        )

    def _on_name_label_allocate(self, _label, _allocation):
        self._schedule_name_line_fit()

    def _schedule_name_line_fit(self):
        if self._name_fit_source is not None or self._destroyed:
            return
        self._name_fit_source = GLib.idle_add(
            self._fit_name_line,
            priority=GLib.PRIORITY_DEFAULT_IDLE,
        )

    def _set_name_line_markup(self, license_display):
        prefix = self._name_markup
        if license_display:
            prefix += (
                '  <span size="small">'
                + GLib.markup_escape_text(license_display)
                + "</span>"
            )
        if prefix == self._name_line_markup:
            return
        self._name_fit_in_progress = True
        try:
            self._name_line_markup = prefix
            self.header.label_name.set_markup(prefix)
        finally:
            self._name_fit_in_progress = False

    def _license_markup_width(self, layout, text):
        layout.set_markup(
            '<span size="small">'
            + GLib.markup_escape_text(text)
            + "</span>"
        )
        return layout.get_pixel_size()[0]

    def _fit_name_line(self):
        self._name_fit_source = None
        if (
            self._destroyed
            or self._name_fit_in_progress
            or not self._license_text
            or not self._name_markup
        ):
            return False
        label = self.header.label_name
        if not label.get_visible() or label.get_allocated_width() <= 1:
            return False

        available = None
        summary = self._rating_summary
        if (
            summary is not None
            and summary.get_visible()
            and summary.get_allocated_width() > 1
        ):
            label_x, _ = label.translate_coordinates(
                self._header_overlay, 0, 0
            )
            summary_x, _ = summary.translate_coordinates(
                self._header_overlay, 0, 0
            )
            available = int(summary_x - 60 - label_x)
        if available is None:
            available = label.get_allocated_width()
        if available <= 0:
            self._set_name_line_markup("")
            return False

        layout = label.create_pango_layout()
        layout.set_markup(self._name_markup + "  ")
        prefix_width = layout.get_pixel_size()[0]
        full_license_width = self._license_markup_width(
            layout, self._license_text
        )
        if prefix_width + full_license_width <= available:
            self._set_name_line_markup(self._license_text)
            return False

        max_license_width = available - prefix_width
        ellipsis = "…"
        if max_license_width <= self._license_markup_width(layout, ellipsis):
            self._set_name_line_markup("")
            return False

        low = 0
        high = len(self._license_text)
        best = ""
        while low <= high:
            middle = (low + high) // 2
            candidate = self._license_text[:middle].rstrip()
            display = (candidate + ellipsis) if candidate else ellipsis
            if self._license_markup_width(layout, display) <= max_license_width:
                best = candidate
                low = middle + 1
            else:
                high = middle - 1
        self._set_name_line_markup((best + ellipsis) if best else "")
        return False


    def _build_native_header_actions(self):
        """Build the repetitive app-page header/action hierarchy in native GTK."""
        is_appstream = bool(self.script_info.get("is_appstream_entry", False))

        aggregate_markup = ""
        show_aggregate = False
        if is_appstream:
            try:
                rating = float(self.script_info.get("review_rating"))
                count = int(self.script_info.get("review_count"))
            except (TypeError, ValueError):
                rating = -1.0
                count = 0
            if count > 0 and 0.0 <= rating <= 100.0:
                aggregate_markup = (
                    f'<span size="large" weight="bold">★ {rating / 20.0:.1f}</span>'
                    f'  <span>({count})</span>'
                )
                show_aggregate = True

        try:
            widgets = gui_rs.populate_app_page_header(
                self._header_overlay,
                self.header.vbox_infos,
                self.header.label_repo,
                aggregate_markup=aggregate_markup,
                install_label=self.translations.get("skills_install_label", " Install "),
                open_label=self.translations.get("app_page_open", " Open "),
                show_aggregate=show_aggregate,
                show_rating=is_appstream,
            )
        except Exception as error:
            raise RuntimeError("Native app-page header construction failed") from error

        if widgets is None:
            raise RuntimeError("Native app-page header construction failed")

        self._install_button = widgets["install_button"]
        self._open_button = widgets["open_button"]
        self._rating_box = widgets["rating_box"]
        self._rating_select = widgets["rating_select"]
        self._rating_summary = widgets["rating_summary"]
        self._rating_buttons = widgets["rating_buttons"]
        controls = widgets["controls"]

        self._install_button.connect("clicked", self._on_install_clicked)
        self._open_button.connect("clicked", self._on_open_clicked)

        if self._rating_buttons:
            tooltip = self.translations.get("app_page_rate_stars", "Rate {stars} stars")
            for stars, button in enumerate(self._rating_buttons, start=1):
                button.set_tooltip_text(tooltip.format(stars=stars))
                button.connect("clicked", self._on_rating_clicked, stars)
        if self._rating_select is not None:
            self._setup_rating_select()

        # Rust creates the stable shell. Dynamic/source-specific controls remain
        # Python-owned because their presence and behavior are application state.
        source_button = self._build_source_button()
        if source_button is not None:
            controls.pack_start(source_button, False, False, 0)

        self._snap_revert_button = gui_rs.add_app_page_action_button(
            controls,
            self.translations.get("app_page_snap_revert", " Revert "),
            resolve_symbolic_icon("document-revert-symbolic"),
        )
        if self._snap_revert_button is None:
            raise RuntimeError("Native Snap revert action construction failed")
        self._snap_revert_button.connect("clicked", self._on_snap_revert_clicked)
        self._snap_revert_button.set_no_show_all(True)
        self._snap_revert_button.hide()

        self._flatpak_data_button = gui_rs.add_app_page_action_button(
            controls,
            self.translations.get("app_page_remove_data", " Remove data "),
            resolve_symbolic_icon("edit-delete-symbolic"),
        )
        if self._flatpak_data_button is None:
            raise RuntimeError("Native Flatpak residual-data action construction failed")
        self._flatpak_data_button.connect("clicked", self._on_flatpak_data_remove_clicked)
        self._flatpak_data_button.get_style_context().add_class("destructive-action")
        self._flatpak_data_button.set_no_show_all(True)
        self._flatpak_data_button.hide()

        purchase_url = self.script_info.get("purchase_url") or ""
        purchase_options = self.script_info.get("purchase_options") or []
        subscription_options = self.script_info.get("subscription_options") or []
        purchase_price = self.script_info.get("purchase_price")
        subscription_price = self.script_info.get("subscription_price")
        donate_url = self.script_info.get("donate_url") or ""
        homepage_url = self.script_info.get("homepage_url") or ""

        if not purchase_options and purchase_url and purchase_price is not None:
            purchase_options = [{
                "name": "",
                "price": purchase_price,
                "currency_symbol": self.script_info.get("purchase_currency_symbol") or "$",
                "url": purchase_url,
            }]
        if not subscription_options and purchase_url and subscription_price is not None:
            subscription_options = [{
                "name": "",
                "months": 1,
                "price": subscription_price,
                "currency_symbol": self.script_info.get("subscription_currency_symbol") or "$",
                "url": purchase_url,
            }]

        if purchase_options:
            controls.pack_start(
                self._build_commerce_button("purchase", purchase_options, purchase_url),
                False, False, 0,
            )
        if subscription_options:
            controls.pack_start(
                self._build_commerce_button("subscription", subscription_options, purchase_url),
                False, False, 0,
            )
        if purchase_url and not purchase_options and not subscription_options:
            controls.pack_start(
                self._build_commerce_button("purchase", [], purchase_url),
                False, False, 0,
            )

        if homepage_url:
            homepage_button = gui_rs.add_app_page_action_button(
                controls, self.translations.get("app_page_homepage", " Website "),
                resolve_symbolic_icon("web-browser-symbolic"),
            )
            if homepage_button is None:
                raise RuntimeError("Native homepage action construction failed")
            homepage_button.connect("clicked", self._open_url, homepage_url)

        if donate_url:
            donate_button = gui_rs.add_app_page_action_button(
                controls, self.translations.get("app_page_donate", " Donate "),
                resolve_symbolic_icon("emblem-favorite-symbolic"),
                suggested=not purchase_url and not purchase_options and not subscription_options,
            )
            if donate_button is None:
                raise RuntimeError("Native donate action construction failed")
            donate_button.connect("clicked", self._open_url, donate_url)

        # Match the old repository/rating row visibility behavior.
        if is_appstream and not str(self.script_info.get("repo", "") or "").strip():
            self.header.label_repo.hide()

        controls.show_all()
        self._open_button.hide()
        self.refresh_install_state()
        self._schedule_name_line_fit()


    def _rating_app_id(self):
        return odrs_rating_app_id(self.script_info)

    def _setup_rating_select(self):
        """Populate the ODRS review dropdown with star-number choices."""
        combo = self._rating_select
        combo.remove_all()
        review_label = self.translations.get("app_page_review", "Review")
        combo.append_text(review_label)
        for stars in range(1, 6):
            combo.append(str(stars), f"★ {stars}")
        combo.set_popup_fixed_width(True)
        for cell in combo.get_cells():
            cell.set_property("xalign", 0.5)
            cell.set_property("alignment", Pango.Alignment.CENTER)
        self._set_rating_select_active(0)
        combo.connect("changed", self._on_rating_selection_changed)
        accessible = combo.get_accessible()
        if accessible is not None:
            accessible.set_name(review_label)

    def _set_rating_select_active(self, index):
        """Select a dropdown row without re-triggering the rating dialog."""
        if self._rating_select is None:
            return
        self._rating_syncing = True
        try:
            self._rating_select.set_active(index)
        finally:
            self._rating_syncing = False

    def _on_rating_selection_changed(self, combo):
        if self._rating_syncing:
            return
        active = combo.get_active()
        if active is None or active < 1:
            return
        # Row 0 is the prompt; rows 1-5 are the 1-5 scores.
        self._on_rating_clicked(combo, int(active))

    def _selected_is_snap(self):
        return str(self._selected_install_info.get("appstream_source", "") or "").strip() == "snap"

    def _snap_rating_identity(self):
        info = self._selected_install_info
        return (
            str(info.get("snap_id", "") or "").strip(),
            str(info.get("snap_name", "") or info.get("package-name", "") or "").strip(),
        )

    def _sync_snap_rating_state(self):
        if not self._selected_is_snap() or self._install_state != "installed":
            return
        snap_id, _snap_name = self._snap_rating_identity()
        if not snap_id or snap_id in self._snap_vote_synced:
            return
        self._snap_vote_synced.add(snap_id)
        def worker():
            appstream_cache.sync_snap_vote(snap_id)
            GLib.idle_add(self._refresh_rating_state)
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_rating_state(self):
        if not self._rating_buttons or self._rating_box is None:
            return
        installed = self._install_state == "installed"
        snap = self._selected_is_snap()
        source = str(
            self._selected_install_info.get("appstream_source", "") or ""
        ).strip()
        app_id = self._rating_app_id()
        unsupported = source == "homebrew" or (source == "nix" and not app_id)
        rate_tooltip = self.translations.get("app_page_rate", "Rate this app")
        done_tooltip = self.translations.get(
            "app_page_rate_done", "You have already rated this app."
        )
        if unsupported:
            if self._rating_select is not None:
                self._rating_select.set_no_show_all(True)
                self._rating_select.hide()
            self._rating_box.set_no_show_all(True)
            self._rating_box.hide()
            return
        if snap:
            if self._rating_select is not None:
                self._rating_select.set_no_show_all(True)
                self._rating_select.hide()
            snap_id, snap_name = self._snap_rating_identity()
            revision = appstream_cache.get_snap_installed_revision(snap_name) if installed else None
            submitted = appstream_cache.get_submitted_snap_vote(snap_id, revision)
            rated = submitted is not None
            enabled = installed and bool(snap_id and snap_name and revision) and not rated and not self._rating_submitting
            for index, button in enumerate(self._rating_buttons, start=1):
                visible = index in (1, 5)
                button.set_no_show_all(not visible)
                if visible:
                    button.show()
                    button.set_sensitive(enabled)
                    button.set_label("👎" if index == 1 else "👍")
                    button.set_tooltip_text(
                        "Do not recommend" if index == 1 else "Recommend"
                    )
                else:
                    button.hide()
            box_visible = installed
            self._sync_snap_rating_state()
        else:
            for button in self._rating_buttons:
                button.set_no_show_all(True)
                button.hide()
            rated = appstream_cache.has_submitted_odrs_rating(app_id)
            submitted_stars = appstream_cache.get_submitted_odrs_rating(app_id) if rated else None
            enabled = installed and not rated and not self._rating_submitting
            if self._rating_select is not None:
                self._rating_select.set_no_show_all(not installed)
                if installed:
                    self._rating_select.show()
                    self._set_rating_select_active(
                        int(submitted_stars)
                        if rated and submitted_stars is not None
                        else 0
                    )
                    self._rating_select.set_sensitive(enabled)
                    self._rating_select.set_tooltip_text(
                        done_tooltip if rated else rate_tooltip
                    )
                else:
                    self._rating_select.hide()
            # ODRS review lives in the top-right summary, not this row.
            box_visible = False

        self._rating_box.set_no_show_all(not box_visible)
        if box_visible:
            self._rating_box.show_all()
            # show_all() can reveal the Snap-only hidden buttons; restore
            # their visibility after the parent is shown.
            if snap:
                for index, button in enumerate(self._rating_buttons, start=1):
                    if index not in (1, 5):
                        button.hide()
        else:
            self._rating_box.hide()
        self._rating_box.set_tooltip_text(done_tooltip if rated else None)
        self._schedule_name_line_fit()

    def _on_rating_clicked(self, _button, stars):
        if self._install_state != "installed" or self._rating_submitting:
            return

        if self._selected_is_snap():
            snap_id, snap_name = self._snap_rating_identity()
            revision = appstream_cache.get_snap_installed_revision(snap_name)
            if not snap_id or not snap_name or revision is None:
                return
            if appstream_cache.get_submitted_snap_vote(snap_id, revision) is not None:
                self._refresh_rating_state()
                return
            vote_up = int(stars) == 5
            vote_label = "👍 Recommend" if vote_up else "👎 Do not recommend"
            response = run_message_dialog(
                self.parent,
                title=self.translations.get("app_page_rate_confirm_title", "Submit Rating?"),
                secondary_text=vote_label,
                message_type=Gtk.MessageType.OTHER,
                buttons=[
                    (self.translations.get("cancel_btn_label", "Cancel"), Gtk.ResponseType.CANCEL),
                    (self.translations.get("app_page_rate_submit", "Submit"), Gtk.ResponseType.OK),
                ],
            )
            if response != Gtk.ResponseType.OK:
                return
            self._rating_submitting = True
            self._rating_submission_backend = "snap"
            self._refresh_rating_state()
            def worker():
                success, error = appstream_cache.submit_snap_vote(snap_id, snap_name, vote_up)
                GLib.idle_add(self._finish_rating_submission, success, error)
            threading.Thread(target=worker, daemon=True).start()
            return

        app_id = self._rating_app_id()
        if not app_id or appstream_cache.has_submitted_odrs_rating(app_id):
            self._refresh_rating_state()
            return

        presets = {
            5: self.translations.get("app_page_rate_5", "Excellent, this app is a must have!!"),
            4: self.translations.get("app_page_rate_4", "Very good app. Give it a try."),
            3: self.translations.get("app_page_rate_3", "Decent pick."),
            2: self.translations.get("app_page_rate_2", "Needs improvements..."),
            1: self.translations.get("app_page_rate_1", "Had issues."),
        }
        summary = presets[int(stars)]
        confirm_template = self.translations.get(
            "app_page_rate_confirm_message",
            "This rating cannot be changed or retracted after it is submitted.",
        ).replace("\\n", "\n")
        confirm_warning = confirm_template.split("\n\n", 1)[0].strip()
        star_rating = f"{int(stars)}/5  " + "★" * int(stars) + "☆" * (5 - int(stars))

        dialog = Gtk.MessageDialog(
            transient_for=self.parent,
            modal=True,
            message_type=Gtk.MessageType.OTHER,
            buttons=Gtk.ButtonsType.NONE,
            text=self.translations.get("app_page_rate_confirm_title", "Submit Rating?"),
        )
        dialog.format_secondary_text(confirm_warning)
        star_label = Gtk.Label(label=star_rating)
        star_label.set_halign(Gtk.Align.CENTER)
        star_label.set_xalign(0.5)
        star_label.set_margin_top(12)
        star_label.set_margin_bottom(4)
        star_label.get_style_context().add_class("title-2")
        dialog.get_message_area().pack_start(star_label, False, False, 0)
        star_label.show()
        dialog.add_button(self.translations.get("cancel_btn_label", "Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(self.translations.get("app_page_rate_submit", "Submit"), Gtk.ResponseType.OK)
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.OK:
            self._refresh_rating_state()
            return

        self._rating_submitting = True
        self._rating_submission_backend = "odrs"
        self._refresh_rating_state()
        description = self.translations.get("app_page_rate_signature", "Submitted via LinuxToys")
        version = str(self._selected_install_info.get("appstream_version", "") or "unknown")
        def worker():
            success, error = appstream_cache.submit_odrs_rating(
                app_id, stars, summary, description, version
            )
            GLib.idle_add(self._finish_rating_submission, success, error)
        threading.Thread(target=worker, daemon=True).start()

    def _finish_rating_submission(self, success, error):
        self._rating_submitting = False
        self._refresh_rating_state()
        if self._destroyed:
            return False
        if success:
            title = self.translations.get("app_page_rate_success_title", "Rating Submitted")
            if self._rating_submission_backend == "snap":
                message = self.translations.get("app_page_rate_success_message_snap", "Thank you! Your vote was submitted to Canonical Snap ratings.")
            else:
                message = self.translations.get("app_page_rate_success_message", "Thank you! Your rating was submitted to ODRS.")
            message_type = Gtk.MessageType.INFO
        else:
            title = self.translations.get("app_page_rate_failed_title", "Rating Failed")
            message = self.translations.get("app_page_rate_failed_message", "Could not submit the rating. Please try again later.")
            if error:
                message = f"{message}\n\n{error}"
            message_type = Gtk.MessageType.ERROR
        run_message_dialog(
            self.parent,
            title=title,
            secondary_text=message,
            message_type=message_type,
            buttons_type=Gtk.ButtonsType.OK,
        )
        return False


    def _developer_badge_path(self, info):
        """Return the source badge artwork for one entry's developer line."""
        badge_path = ""
        if info.get("is_official", False):
            badge_path = get_icon_path("ltverified.webp") or ""
        elif info.get("is_verified", False):
            badge_path = get_icon_path("verified.svg") or ""
        elif info.get("is_appstream_entry", False):
            distro_badge = str(info.get("native_distro_badge", "") or "")
            appstream_badge = str(info.get("appstream_badge", "") or "")
            if distro_badge:
                badge_path = get_icon_path(distro_badge) or ""
            elif appstream_badge:
                badge_path = get_icon_path(appstream_badge) or ""
        elif info.get("is_repo_entry", False):
            badge_path = get_icon_path("distros/linuxtoys.svg") or ""
        elif (info.get("is_script", False)
              and not info.get("is_subcategory", False)
              and ".local/linuxtoys/scripts" not in str(info.get("path", ""))):
            badge_path = get_icon_path("distros/linuxtoys.svg") or ""
        return badge_path if badge_path and os.path.exists(badge_path) else ""

    def _refresh_developer_badge(self):
        """Update the developer badge after the install source changes."""
        badge = gui_rs.card_child(
            self.header.vbox_infos, "linuxtoys-app-developer-badge"
        )
        if not isinstance(badge, Gtk.Image):
            return
        badge_path = self._developer_badge_path(self._selected_install_info)
        if not badge_path:
            badge.hide()
            return
        pixbuf = load_scaled_pixbuf(badge_path, 16, 16, True)
        if pixbuf is None:
            badge.hide()
            return
        badge.set_from_pixbuf(pixbuf)
        badge.set_tooltip_text(
            badge_tooltip_text(badge_path, self.translations) or None
        )
        badge.show()

    def _build_developer_line(self):
        info = self._selected_install_info
        developer = str(info.get("developer", "") or "").strip()
        if not developer:
            return

        badge_path = self._developer_badge_path(info)
        badge_tooltip = badge_tooltip_text(badge_path, self.translations)
        if not gui_rs.add_app_page_developer_line(self.header.vbox_infos, developer, badge_path):
            raise RuntimeError("Native app-page developer line construction failed")
        if badge_tooltip:
            badge = gui_rs.card_child(
                self.header.vbox_infos, "linuxtoys-app-developer-badge"
            )
            if isinstance(badge, Gtk.Image):
                badge.set_tooltip_text(badge_tooltip)


    def _format_price(self, option):
        symbol = option.get("currency_symbol") or "$"
        return f"{symbol}{option['price']:.2f}"

    def _commerce_button_label(self, kind, options):
        if kind == "purchase":
            plain_key, plain_fallback = "app_page_purchase", " Purchase "
            price_key, price_fallback = "app_page_purchase_price", " Purchase · ${price} "
        else:
            plain_key, plain_fallback = "app_page_subscribe", " Subscribe "
            price_key, price_fallback = "app_page_subscribe_price", " Subscribe · ${price} "

        if not options:
            return self.translations.get(plain_key, plain_fallback)

        lowest = min(options, key=lambda option: option["price"])
        price_text = self._format_price(lowest)
        if len(options) > 1:
            from_template = self.translations.get("app_page_from_price", "from ${price}")
            price_text = from_template.replace("${price}", price_text)

        template = self.translations.get(price_key, price_fallback)
        return template.replace("${price}", "{price}").format(price=price_text)

    def _subscription_option_label(self, option):
        pieces = []
        name = str(option.get("name") or "").strip()
        if name:
            pieces.append(name)

        months = option.get("months")
        if isinstance(months, int) and months > 0:
            if months == 1:
                unit = self.translations.get("app_page_month", "month")
            else:
                unit = self.translations.get("app_page_months", "months")
            pieces.append(f"{months} {unit}")

        pieces.append(self._format_price(option))
        return " · ".join(pieces)

    def _set_action_button_content(self, button, label, icon_name, dropdown=False):
        """Build consistent action-button contents with explicit horizontal padding."""
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        content.set_margin_start(8)
        content.set_margin_end(8)

        content.pack_start(
            Gtk.Image.new_from_icon_name(
                resolve_symbolic_icon(icon_name), Gtk.IconSize.BUTTON
            ),
            False,
            False,
            0,
        )

        text = Gtk.Label(label=str(label).strip())
        content.pack_start(text, False, False, 0)

        if dropdown:
            content.pack_start(
                Gtk.Image.new_from_icon_name(
                    resolve_symbolic_icon("pan-down-symbolic"), Gtk.IconSize.BUTTON
                ),
                False,
                False,
                0,
            )

        button.add(content)

    @staticmethod
    def _commerce_icon_name():
        """Best available glyph for the buy / subscribe / website button.

        XSI has no web/globe icon, so prefer the Adwaita name, then XSI's link
        glyph (via resolve_symbolic_icon), then the Adwaita browser icon.
        """
        theme = Gtk.IconTheme.get_default()
        for candidate in (
            "emblem-web-symbolic",
            resolve_symbolic_icon("emblem-web-symbolic"),
            "web-browser-symbolic",
        ):
            if theme.has_icon(candidate):
                return candidate
        return "web-browser-symbolic"

    def _build_commerce_button(self, kind, options, fallback_url=""):
        label = self._commerce_button_label(kind, options)

        # Tiered purchases and subscriptions with multiple tiers/time frames use
        # a highlighted MenuButton so every choice stays inside the main action.
        if len(options) > 1:
            button = Gtk.MenuButton()
            self._set_action_button_content(
                button, label, self._commerce_icon_name(), dropdown=True
            )
            menu = Gtk.Menu()
            for option in options:
                if kind == "subscription":
                    option_label = self._subscription_option_label(option)
                else:
                    name = str(option.get("name") or "").strip()
                    option_label = " · ".join(
                        part for part in (name, self._format_price(option)) if part
                    )
                item = Gtk.MenuItem(label=option_label)
                item.connect("activate", self._open_url, option["url"])
                menu.append(item)
            menu.show_all()
            button.set_popup(menu)
        else:
            button = Gtk.Button()
            self._set_action_button_content(button, label, self._commerce_icon_name())
            target_url = options[0]["url"] if options else fallback_url
            button.connect("clicked", self._open_url, target_url)

        button.get_style_context().add_class("suggested-action")
        return button

    def _source_label(self, entry):
        source = str(entry.get("appstream_source", "") or "").strip()
        if source == "flatpak":
            scope = str(entry.get("flatpak_scope", "") or "").strip()
            label = flatpak_remote_label(entry)
            if scope == "system" and self._has_multiple_flatpak_scopes():
                system = self.translations.get("app_page_source_system", "system")
                return f"{label} ({system})"
            return label
        if source == "native":
            return self.translations.get("app_page_source_native", "Native")
        if source == "snap":
            return "Snap"
        if source == "aur":
            return "AUR"
        if source == "homebrew":
            return "Homebrew"
        if source == "nix":
            scope = str(entry.get("nix_scope", "") or "").strip()
            if entry.get("nix_hardware"):
                return self.translations.get(
                    "app_page_source_nix_hardware_system",
                    "Nix hardware (system)",
                )
            service_scope = nix_services.service_scope_for_entry(entry)
            if service_scope:
                if service_scope == "system":
                    return self.translations.get(
                        "app_page_source_nix_service_system",
                        "Nix service (system)",
                    )
                return self.translations.get(
                    "app_page_source_nix_service_home_manager",
                    "Nix service (home-manager)",
                )
            if scope == "system":
                return self.translations.get(
                    "app_page_source_nix_system", "Nix (system)"
                )
            return self.translations.get(
                "app_page_source_nix_home_manager", "Nix (home-manager)"
            )
        if source == "appimage":
            package_name = entry.get("package-name")
            if isinstance(package_name, (list, tuple)):
                package_name = next((value for value in package_name if value), "")
            package_name = str(package_name or "").strip()
            return f"AppImage ({package_name})" if package_name else "AppImage"
        return source.capitalize() or self.translations.get("app_page_source_native", "Native")

    @staticmethod
    def _source_key(entry):
        source = str(entry.get("appstream_source", "") or "").strip()
        if source == "nix":
            scope = str(entry.get("nix_scope", "") or "").strip()
            return f"nix:{scope}"
        if source == "appimage":
            identity = str(entry.get("appstream_id") or entry.get("id") or "").strip().lower()
            if identity.endswith(".desktop"):
                identity = identity[:-8]
            package_name = str(entry.get("package-name") or "").strip().lower()
            normalized_package = "".join(character for character in package_name if character.isalnum())
            if identity:
                return f"appimage:{identity}:{normalized_package}" if normalized_package else f"appimage:{identity}"
            return f"appimage:{normalized_package}" if normalized_package else source
        if source != "flatpak":
            return source
        scope = str(entry.get("flatpak_scope", "") or "").strip()
        installation = str(entry.get("flatpak_installation", "") or "").strip()
        remote = str(entry.get("flatpak_remote", "") or "").strip()
        return f"flatpak:{scope}:{installation}:{remote}"

    def _has_multiple_flatpak_scopes(self):
        options = self.script_info.get("source_options") or ()
        scopes = {
            str(option.get("flatpak_scope", "") or "").strip()
            for option in options
            if isinstance(option, dict)
            and str(option.get("appstream_source", "") or "").strip() == "flatpak"
        }
        scopes.discard("")
        return len(scopes) > 1

    def _set_source_button_content(self, button, entry):
        child = button.get_child()
        if child is not None:
            button.remove(child)
        self._set_action_button_content(
            button,
            self._source_label(entry),
            "package-x-generic-symbolic",
            dropdown=True,
        )
        button.show_all()

    def _source_popover_item(self, entry, recommended_source, popover):
        button = Gtk.Button()
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_halign(Gtk.Align.FILL)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        source = self._source_key(entry)
        if source == recommended_source:
            badge_path = get_icon_path("distros/linuxtoys.svg")
            if badge_path:
                pixbuf = load_scaled_pixbuf(badge_path, 16, 16, True)
                if pixbuf is not None:
                    row.pack_start(
                        Gtk.Image.new_from_pixbuf(pixbuf), False, False, 0
                    )

        label = Gtk.Label(label=self._source_label(entry))
        label.set_halign(Gtk.Align.START)
        label.set_xalign(0.0)
        row.pack_start(label, True, True, 0)
        button.add(row)

        def activate(_button):
            popover.popdown()
            self._on_source_selected(_button, entry)

        button.connect("clicked", activate)
        return button

    def _build_source_button(self):
        options = self.script_info.get("source_options") or ()
        if len(options) < 2:
            return None

        recommended_source = str(
            self.script_info.get("recommended_source")
            or self.script_info.get("appstream_source")
            or ""
        )

        button = Gtk.MenuButton()
        self._set_source_button_content(button, self._selected_install_info)

        popover = Gtk.Popover.new(button)
        popover.set_position(Gtk.PositionType.BOTTOM)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.set_margin_top(4)
        box.set_margin_bottom(4)
        box.set_margin_left(4)
        box.set_margin_right(4)

        for option in options:
            if isinstance(option, dict):
                box.pack_start(
                    self._source_popover_item(option, recommended_source, popover),
                    False,
                    False,
                    0,
                )

        popover.add(box)
        box.show_all()
        button.set_popover(popover)

        self._source_button = button
        return button

    def _on_source_selected(self, _item, entry):
        self._selected_install_info = entry
        self.header.update_repository(entry)
        self._refresh_developer_badge()
        if self._source_button is not None:
            self._set_source_button_content(self._source_button, entry)

        requester = getattr(self.parent, "_request_nix_app_metadata", None)
        if requester is not None:
            requester(self, entry)

        # A source change may reparent _content_scroller between the bare body and
        # a Details/Extensions Gtk.Stack. Do not let Featured keep geometry measured
        # against the previous body hierarchy while GTK is reallocating the scroller.
        if self._featured_fill_box is not None:
            self._featured_fill_box.hide()
        self._clear_featured_fill()
        self._featured_fill_signature = None

        self._sync_extensions_tabs()
        self.refresh_install_state()
        if self._deferred_content_built:
            self._refresh_privacy_notice()
            self._refresh_pkgbuild_holder()

        # Re-measure only after the new body hierarchy has been attached and GTK has
        # had an idle turn to allocate the persistent content scroller in its new
        # parent. _schedule_featured_fill adds the normal settling debounce itself.
        GLib.idle_add(self._schedule_featured_fill)

    def _on_body_visible_child_changed(self, stack, _pspec):
        """Populate the Extensions/Services/Hardware tab only when opened."""
        child = stack.get_visible_child()
        extensions_view = self._extensions_view
        if extensions_view is not None and child is extensions_view:
            extensions_view.ensure_populated()
        services_view = self._services_view
        if services_view is not None and child is services_view:
            services_view.ensure_populated()
        hardware_view = self._hardware_view
        if hardware_view is not None and child is hardware_view:
            hardware_view.ensure_populated()

    def _sync_extensions_tabs(self):
        """Show Details/Extensions/Services/Hardware when the source has addons."""
        if self._body_holder is None:
            return
        service = None
        hardware = None
        if self._selected_install_info.get("appstream_source") == "nix":
            try:
                extensions = nix_extensions.extensions_for(
                    self._selected_install_info
                )
            except Exception:
                extensions = []
            try:
                service = nix_services.service_for(self._selected_install_info)
            except Exception:
                service = None
            try:
                hardware = nix_hardware.hardware_for(self._selected_install_info)
            except Exception:
                hardware = None
        else:
            extensions = appstream_cache.get_flatpak_extensions(
                self._selected_install_info
            )
        # _content_scroller is persistent across source changes. Detach it from
        # whichever temporary body container currently owns it before destroying
        # the old body hierarchy; otherwise the no-extensions layout destroys the
        # scroller itself and the next source selection reuses an invalid widget.
        content_parent = self._content_scroller.get_parent()
        if content_parent is not None:
            content_parent.remove(self._content_scroller)

        for child in list(self._body_holder.get_children()):
            self._body_holder.remove(child)
            child.destroy()

        if not extensions and service is None and hardware is None:
            self._body_stack = None
            self._body_switcher = None
            self._extensions_view = None
            self._services_view = None
            self._hardware_view = None
            self._body_holder.pack_start(self._content_scroller, True, True, 0)
            self._body_holder.show_all()
            return

        stack = _WidthNeutralStack()
        # Keep initialization transition-free. Gtk.Stack only considers visible
        # children when settling its initial visible child, and show_all() below
        # changes child visibility during realization.
        stack.set_transition_type(Gtk.StackTransitionType.NONE)
        stack.set_transition_duration(140)
        stack.add_titled(
            self._content_scroller, "details",
            self.translations.get("app_page_details", "Details"),
        )
        extensions_view = None
        if extensions:
            extensions_view = appstream_extensions.AppStreamExtensionsView(
                self.parent, self._selected_install_info, extensions
            )
            stack.add_titled(
                extensions_view, "extensions",
                self.translations.get("app_page_extensions", "Extensions"),
            )
        services_view = None
        if service is not None:
            services_view = nix_services_view.NixServicesView(
                self.parent, self._selected_install_info
            )
            stack.add_titled(
                services_view, "services",
                self.translations.get("app_page_services", "Services"),
            )
        hardware_view = None
        if hardware is not None:
            hardware_view = nix_services_view.NixServicesView(
                self.parent, self._selected_install_info, kind="hardware"
            )
            stack.add_titled(
                hardware_view, "hardware",
                self.translations.get("app_page_hardware", "Hardware"),
            )
        switcher = _WidthNeutralStackSwitcher()
        switcher.set_stack(stack)
        switcher.set_halign(Gtk.Align.FILL)
        switcher.set_hexpand(True)
        switcher.set_margin_top(2)
        switcher.set_margin_bottom(2)

        # Gtk.StackSwitcher itself can expand while its internal toggle buttons
        # keep their natural widths. Expand those too so Details/Extensions/
        # Services read as equal-width tabs across the app page.
        for child in switcher.get_children():
            child.set_hexpand(True)
            child.set_halign(Gtk.Align.FILL)

        self._body_holder.pack_start(switcher, False, False, 0)
        self._body_holder.pack_start(stack, True, True, 0)
        self._body_stack = stack
        self._body_switcher = switcher
        self._extensions_view = extensions_view
        self._services_view = services_view
        self._hardware_view = hardware_view
        stack.connect("notify::visible-child", self._on_body_visible_child_changed)

        # Realize/show both stack children first, then choose Details while
        # transitions are disabled. This prevents GTK from settling on the
        # already-visible Extensions/Services child during show_all().
        self._body_holder.show_all()
        stack.set_visible_child(self._content_scroller)

        # User-driven tab changes can animate normally from this point onward.
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

    def set_install_state(self, state):
        """Render the install action without affecting the rest of the page."""
        button = self._install_button
        if button is None:
            return

        self._install_state = state
        context = button.get_style_context()
        context.remove_class("destructive-action")

        if state == "installed":
            label = self.translations.get("skills_remove_label", "Remove")
            icon = resolve_symbolic_icon("edit-delete-symbolic")
            # Dependency protection overlay: the app stays recognized as
            # installed, but its removal is switched off while dependents exist.
            blockers = installed_packages.dependency_blockers(
                self._selected_install_info
            )
            homebrew_blocked = bool(
                (
                    installed_packages.homebrew_dependency_details(
                        self._selected_install_info
                    )
                    or {}
                ).get("dependents")
            )
            # Homebrew dependency blocks stay clickable so the removal handler
            # can explain the formula's dependents instead of failing silently.
            sensitive = not blockers or homebrew_blocked
            button.set_tooltip_text(
                installed_packages.dependency_block_tooltip(
                    self._selected_install_info, self.translations
                )
                if blockers
                else None
            )
            context.add_class("destructive-action")
        elif state == "removing":
            label = self.translations.get("skills_removing", "Removing…")
            icon = resolve_symbolic_icon("folder-download-symbolic")
            sensitive = False
            context.add_class("destructive-action")
        elif state == "queued":
            label = self.translations.get("app_page_queued", "Queued")
            icon = resolve_symbolic_icon("folder-download-symbolic")
            sensitive = False
        elif state == "nix_queued":
            label = self.translations.get("nix_added_to_queue", "Added to queue")
            icon = resolve_symbolic_icon("appointment-soon-symbolic")
            sensitive = True
        else:
            label = self.translations.get("skills_install_label", "Install")
            icon = resolve_symbolic_icon("emblem-system-symbolic")
            sensitive = True

        button.set_label(label)
        button.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
        button.set_sensitive(sensitive)
        if self._source_button is not None:
            self._source_button.set_sensitive(sensitive)

        if self._open_button is not None:
            can_launch = False
            if state == "installed":
                resolver = getattr(self.parent, "_can_launch_appstream_app", None)
                can_launch = bool(
                    resolver is not None
                    and resolver(self._selected_install_info)
                )

            if can_launch:
                self._open_button.set_sensitive(True)
                self._open_button.show()
                child = self._open_button.get_child()
                if child is not None:
                    child.show_all()
            else:
                self._open_button.hide()

        button.show_all()
        self._refresh_rating_state()

    def _on_page_mapped(self, *_args):
        """Build deferred body once on map, then re-derive install state."""
        if self._destroyed:
            return False
        self._ensure_deferred_content()
        # __init__ already refreshes the install state for the freshly built
        # page. Only remaps after the page has been hidden (for example behind
        # the terminal/queue views) can observe a changed state; skip the
        # duplicate first-map probe, which can spawn probes and parse modules.
        if self._initial_map_refresh_done:
            self.refresh_install_state()
        else:
            self._initial_map_refresh_done = True
        return False

    def refresh_install_state(self):
        """Refresh Available/Queued/Installed from the window's session/registry state."""
        if not self.script_info.get("is_appstream_entry"):
            # LinuxToys-curated feature: installed means a reversible
            # transaction is registered for this entry (ScriptCache removable
            # state; registry + revert capability underneath).
            removable_check = getattr(self.parent, "_is_script_removable", None)
            if removable_check is None:
                return
            installed = bool(removable_check(self._selected_install_info))
            self.set_install_state("installed" if installed else "available")
            return
        resolver = getattr(self.parent, "_get_appstream_install_state", None)
        state = resolver(self._selected_install_info) if resolver is not None else "available"
        self.set_install_state(state)
        self._refresh_snap_revert_state()
        self._refresh_flatpak_data_state()
        if self._extensions_view is not None:
            self._extensions_view.refresh()
        if self._services_view is not None:
            self._services_view.refresh()

    @staticmethod
    def _flatpak_data_identity(info):
        """Return a safe Flatpak application ID for ~/.var/app/<ID>."""
        return flatpak_residue.flatpak_data_identity(info)

    @staticmethod
    def _flatpak_data_path(app_id):
        """Build, but never resolve through, the only directory we may remove."""
        return flatpak_residue.flatpak_data_path(app_id)

    def _refresh_flatpak_data_state(self):
        """Offer cleanup only for an uninstalled app with residual user data."""
        button = self._flatpak_data_button
        if button is None:
            return

        self._flatpak_data_probe_generation += 1
        generation = self._flatpak_data_probe_generation
        button.hide()
        button.set_no_show_all(True)

        info = self._selected_install_info
        if self._install_state != "available":
            return

        def worker():
            paths = flatpak_residue.residual_data_paths(info)
            token = tuple(str(path) for path in paths)
            GLib.idle_add(
                self._finish_flatpak_data_probe,
                generation,
                info,
                token,
            )

        threading.Thread(
            target=worker,
            daemon=True,
            name="linuxtoys-flatpak-data-probe",
        ).start()

    def _finish_flatpak_data_probe(self, generation, info, token):
        if self._destroyed or generation != self._flatpak_data_probe_generation:
            return False
        if (
            not token
            or self._install_state != "available"
            or self._selected_install_info is not info
        ):
            return False
        current = tuple(
            str(path)
            for path in flatpak_residue.residual_data_paths(self._selected_install_info)
        )
        if current != token:
            return False

        self._flatpak_data_button.set_no_show_all(False)
        self._flatpak_data_button.set_sensitive(True)
        self._flatpak_data_button.show_all()
        return False

    def _on_flatpak_data_remove_clicked(self, _button):
        if self._install_state != "available":
            return

        info = self._selected_install_info
        paths = flatpak_residue.residual_data_paths(info)
        if not paths:
            self._refresh_flatpak_data_state()
            return

        app_name = str(info.get("name") or paths[0].name)
        response = run_message_dialog(
            self.parent,
            title=self.translations.get(
                "app_page_remove_data_confirm_title",
                "Remove app data?",
            ),
            secondary_text=self.translations.get(
                "app_page_remove_data_confirm_message",
                "This will permanently remove the remaining user data for "
                "'{app_name}'. This action cannot be undone.",
            ).format(app_name=app_name),
            message_type=Gtk.MessageType.WARNING,
            buttons=[
                (self.translations.get("cancel_btn_label", "Cancel"),
                 Gtk.ResponseType.CANCEL),
                (self.translations.get("app_page_remove_data", "Remove data"),
                 Gtk.ResponseType.YES, "destructive-action"),
            ],
            default_response=Gtk.ResponseType.CANCEL,
        )
        if response != Gtk.ResponseType.YES:
            return

        self._flatpak_data_button.set_sensitive(False)
        self._flatpak_data_probe_generation += 1
        generation = self._flatpak_data_probe_generation

        def worker():
            # Removal rules live in flatpak_residue, shared with the MCP
            # server, so the GUI and agents behave identically. Never
            # follows a symlink at the boundary: the link itself is residual
            # data and is unlinked instead.
            errors = []
            for path in paths:
                error = flatpak_residue.remove_residual_data(path)
                if error:
                    errors.append(error)
            GLib.idle_add(
                self._finish_flatpak_data_removal,
                generation,
                info,
                "; ".join(errors),
            )

        threading.Thread(
            target=worker,
            daemon=True,
            name="linuxtoys-flatpak-data-remove",
        ).start()

    def _finish_flatpak_data_removal(self, generation, info, error):
        if self._destroyed or generation != self._flatpak_data_probe_generation:
            return False
        if self._selected_install_info is not info:
            return False

        if error:
            self._flatpak_data_button.set_sensitive(True)
            run_message_dialog(
                self.parent,
                title=self.translations.get(
                    "app_page_remove_data_failed_title",
                    "Could not remove app data",
                ),
                secondary_text=error,
                message_type=Gtk.MessageType.ERROR,
                buttons_type=Gtk.ButtonsType.CLOSE,
            )
            return False

        self._flatpak_data_button.hide()
        self._flatpak_data_button.set_no_show_all(True)
        return False

    def _refresh_snap_revert_state(self):
        """Probe Snap revision history off the GTK thread and expose Revert if usable."""
        button = self._snap_revert_button
        if button is None:
            return

        self._snap_revert_probe_generation += 1
        generation = self._snap_revert_probe_generation
        button.hide()
        button.set_no_show_all(True)

        if self._install_state != "installed" or not self._selected_is_snap():
            return

        info = self._selected_install_info
        snap_name = str(info.get("snap_name") or info.get("package-name") or "").strip()
        if not snap_name:
            return

        def worker():
            available = False
            try:
                env = os.environ.copy()
                env["LC_ALL"] = "C"
                result = subprocess.run(
                    ["snap", "list", "--all", snap_name],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    env=env,
                    timeout=5,
                    check=False,
                )
                if result.returncode == 0:
                    rows = [line.split() for line in result.stdout.splitlines()[1:] if line.strip()]
                    available = any(
                        len(row) >= 2 and "disabled" in row[-1].split(",")
                        for row in rows
                    )
            except (OSError, subprocess.SubprocessError):
                available = False
            GLib.idle_add(self._finish_snap_revert_probe, generation, snap_name, available)

        threading.Thread(
            target=worker, daemon=True, name="linuxtoys-snap-revert-probe"
        ).start()

    def _finish_snap_revert_probe(self, generation, snap_name, available):
        if self._destroyed or generation != self._snap_revert_probe_generation:
            return False
        current_name = str(
            self._selected_install_info.get("snap_name")
            or self._selected_install_info.get("package-name")
            or ""
        ).strip()
        if (
            not available
            or self._install_state != "installed"
            or not self._selected_is_snap()
            or current_name != snap_name
        ):
            return False
        self._snap_revert_button.set_no_show_all(False)
        self._snap_revert_button.set_sensitive(True)
        self._snap_revert_button.show_all()
        return False

    def _on_snap_revert_clicked(self, _button):
        if self._install_state != "installed" or not self._selected_is_snap():
            return

        info = self._selected_install_info
        snap_name = str(info.get("snap_name") or info.get("package-name") or "").strip()
        if not snap_name:
            return

        response = run_message_dialog(
            self.parent,
            title=self.translations.get("app_page_snap_revert_confirm_title", "Revert Snap?"),
            secondary_text=self.translations.get(
                "app_page_snap_revert_confirm_message",
                "LinuxToys will revert '{app_name}' to its previously installed Snap revision. "
                "Do you want to continue?",
            ).format(app_name=str(info.get("name") or snap_name)),
            message_type=Gtk.MessageType.WARNING,
            buttons=[
                (self.translations.get("cancel_btn_label", "Cancel"), Gtk.ResponseType.CANCEL),
                (self.translations.get("yes", "Yes"), Gtk.ResponseType.YES),
            ],
            default_response=Gtk.ResponseType.CANCEL,
        )
        if response != Gtk.ResponseType.YES:
            return

        runner = getattr(self.parent, "_appstream_runner", None)
        if runner is None:
            return
        if runner.enqueue_snap_revert(info) is not None:
            self.refresh_install_state()

    def _screenshot_variants(self, screenshot):
        """Normalize new AppStream variant groups and legacy string screenshots."""
        if isinstance(screenshot, dict):
            raw = screenshot.get("images") or []
        else:
            raw = [{"url": screenshot, "width": 0, "height": 0}]
        variants = []
        seen = set()
        for item in raw:
            if isinstance(item, dict):
                value = str(item.get("url", "") or "").strip()
                try:
                    width = max(0, int(item.get("width", 0) or 0))
                    height = max(0, int(item.get("height", 0) or 0))
                except (TypeError, ValueError):
                    width = height = 0
            else:
                value = str(item or "").strip()
                width = height = 0
            if not value or value in seen:
                continue
            seen.add(value)
            variants.append({"url": value, "width": width, "height": height})
        variants.sort(key=lambda item: (item["width"], item["height"]))
        return variants

    def _remote_screenshot_format_supported(self, url):
        """Kept for callers that validate source formats without native code."""
        value = str(url or "").strip()
        if not value.startswith(("https://", "http://")):
            return True
        suffix = value.split("?", 1)[0].rsplit(".", 1)[-1].lower()
        format_name = {
            "jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp",
            "avif": "avif", "jxl": "jxl", "svg": "svg",
        }.get(suffix)
        if format_name is None:
            return True
        supported = getattr(self, "_pixbuf_format_names", None)
        if supported is None:
            supported = {
                str(f.get_name()).lower()
                for f in GdkPixbuf.Pixbuf.get_formats()
            }
            self._pixbuf_format_names = supported
        return format_name in supported

    @staticmethod
    def _choose_screenshot_variant(variants, target_width):
        if not variants:
            return None
        sized = [item for item in variants if item.get("width", 0) > 0]
        if not sized:
            return variants[0]
        for item in sized:
            if item["width"] >= target_width:
                return item
        return sized[-1]

    def _screenshot_target_width(self, frame, allocation=None):
        width = allocation.width if allocation is not None else frame.get_allocated_width()
        try:
            scale = max(1, int(frame.get_scale_factor()))
        except Exception:
            scale = 1
        return max(1120, max(0, int(width)) * scale)

    @staticmethod
    def _fit_screenshot_to_frame(frame, allocation=None):
        """Delegate presentation scaling to the native screenshot binder."""
        width = allocation.width if allocation is not None else 0
        return gui_rs.screenshot_fit(frame, width)

    def _on_screenshot_size_allocate(self, frame, allocation):
        # Native Rust owns fitting and settled source-variant selection. Active
        # lazy slides only: an unrequested frame must never start loading merely
        # because it received an allocation.
        if getattr(self.parent, "_window_resize_pending", False):
            return gui_rs.screenshot_frame_allocate(frame, allocation.width, False)
        return gui_rs.screenshot_frame_allocate(frame, allocation.width, True)

    def _build_screenshot_viewer(self, screenshots):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        native = gui_rs.build_screenshot_viewer(
            outer,
            list(screenshots or []),
            zoom_tooltip=self.translations.get(
                "app_page_screenshot_zoom", "Click to zoom"
            ),
            previous_tooltip=self.translations.get(
                "app_page_previous_screenshot", "Previous screenshot"
            ),
            next_tooltip=self.translations.get(
                "app_page_next_screenshot", "Next screenshot"
            ),
        )
        if native is None:
            self._screenshot_frames = []
            self._screenshot_count = 0
            self.screenshot_stack = None
            return outer

        self.screenshot_stack = native["stack"]
        self._screenshot_frames = native["frames"]
        self._screenshot_count = native["count"]
        self.screenshot_counter = native["counter"]
        self._screenshot_previous_button = native["previous"]
        self._screenshot_next_button = native["next"]
        self.screenshot_index = 0

        # Native code owns click-to-zoom, focus styling and cursor changes. The
        # Python focus hook is kept for keyboard ownership bookkeeping.
        for click_box in self.screenshot_stack.get_children():
            click_box.connect(
                "focus-in-event", self._on_screenshot_canvas_focus, True
            )
            click_box.connect(
                "focus-out-event", self._on_screenshot_canvas_focus, False
            )
            frame = click_box.get_child()
            if frame is not None:
                frame.connect(
                    "size-allocate", self._on_screenshot_size_allocate
                )
        self._screenshot_previous_button.connect(
            "clicked", self._on_screenshot_nav_clicked, -1
        )
        self._screenshot_next_button.connect(
            "clicked", self._on_screenshot_nav_clicked, 1
        )
        self.screenshot_stack.connect(
            "notify::visible-child", self._on_visible_screenshot_changed
        )
        if self._screenshot_count == 1:
            self._screenshot_previous_button.set_sensitive(False)
            self._screenshot_next_button.set_sensitive(False)
        else:
            self._start_screenshot_autoplay()
        self._attach_initial_screenshot_gate(self._screenshot_frames[0])
        gui_rs.screenshot_update_counter(self.screenshot_stack)
        return outer

    def _attach_initial_screenshot_gate(self, frame):
        """Mirror the native one-shot initial-load gate for Featured measurement."""
        frame._linuxtoys_python_initial_gate = False
        if not gui_rs.screenshot_initial_pending(frame):
            return
        frame._linuxtoys_python_initial_gate = True
        self._remote_screenshots_pending += 1
        overlay = next(
            (child for child in frame.get_children() if isinstance(child, Gtk.Overlay)),
            None,
        )
        if overlay is None:
            return
        spinner = next(
            (child for child in overlay.get_children() if isinstance(child, Gtk.Spinner)),
            None,
        )
        if spinner is not None:
            spinner.connect("notify::visible", self._on_screenshot_spinner_visibility, frame)

    def _ensure_screenshot_loaded(self, frame, *, initial=False):
        """Request a frame's first source through the native loader."""
        return gui_rs.screenshot_ensure_loaded(frame, initial)

    def _request_screenshot_variant(self, frame, variant, *, initial=False):
        """Compatibility wrapper: native code selects and binds variants."""
        path = str((variant or {}).get("url", "") or "").strip()
        if not path:
            return False
        return bool(gui_rs.screenshot_ensure_loaded(frame, initial))

    @staticmethod
    def _screenshot_cache_target(url):
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        xdg_cache = str(os.environ.get("XDG_CACHE_HOME") or "").strip()
        if xdg_cache:
            cache_root = Path(xdg_cache)
        else:
            home = str(os.environ.get("HOME") or "").strip()
            cache_root = Path(home) / ".cache" if home else Path(tempfile.gettempdir())
        return (
            cache_root / "linuxtoys" / "appstream" / "screenshots" / digest
        )

    def _remote_screenshot_settled(self, frame):
        if not getattr(frame, "_linuxtoys_python_initial_gate", False):
            return
        frame._linuxtoys_python_initial_gate = False
        self._remote_screenshots_pending = max(
            0, self._remote_screenshots_pending - 1
        )
        if self._remote_screenshots_pending == 0 and not self._destroyed:
            GLib.timeout_add(80, self._schedule_featured_fill)

    def _on_screenshot_spinner_visibility(self, spinner, _pspec, frame):
        if not spinner.get_visible():
            self._remote_screenshot_settled(frame)

    def _on_screenshot_pixbuf_changed(self, _image, _pspec, _frame, expected_url=""):
        # The native binder owns master/display pixbuf state and scaling.
        return

    def _visible_screenshot_index(self):
        stack = self.screenshot_stack
        if stack is not None:
            name = str(stack.get_visible_child_name() or "")
            if name.startswith("shot_") and name[5:].isdigit():
                return int(name[5:])
        return self.screenshot_index

    def _screenshot_initial_pending(self):
        if self._remote_screenshots_pending > 0:
            return True
        frames = self._screenshot_frames
        return bool(frames) and gui_rs.screenshot_initial_pending(frames[0])

    def _on_visible_screenshot_changed(self, _stack, _pspec):
        self.screenshot_index = self._visible_screenshot_index()
        if 0 <= self.screenshot_index < len(self._screenshot_frames):
            self._ensure_screenshot_loaded(
                self._screenshot_frames[self.screenshot_index]
            )
        gui_rs.screenshot_update_counter(self.screenshot_stack)

    def _on_screenshot_nav_clicked(self, _button, direction):
        self._screenshot_user_navigated = True
        self._stop_screenshot_autoplay()
        self.cycle_screenshot(direction)

    def _start_screenshot_autoplay(self):
        if (
            self._screenshot_autoplay_source is None
            and getattr(self, "_screenshot_count", 0) >= 2
            and not getattr(self, "_screenshot_user_navigated", False)
        ):
            self._screenshot_autoplay_source = GLib.timeout_add_seconds(
                7, self._auto_cycle_screenshot
            )

    def _auto_cycle_screenshot(self):
        if (
            not self.screenshot_stack
            or getattr(self, "_screenshot_count", 0) < 2
            or self.is_screenshot_zoomed()
            or not self.get_mapped()
        ):
            self._screenshot_autoplay_source = None
            return False
        self.cycle_screenshot(1)
        return True

    def _on_screenshot_unmap(self, *_args):
        self._stop_screenshot_autoplay()
        return False

    def _on_screenshot_map(self, *_args):
        self._start_screenshot_autoplay()
        return False

    def _on_destroy(self, *_args):
        self._destroyed = True
        self._stop_screenshot_autoplay()
        if self._featured_fill_source is not None:
            GLib.source_remove(self._featured_fill_source)
            self._featured_fill_source = None
        if self._screenshot_lightbox is not None:
            gui_rs.screenshot_lightbox_close()

    def _stop_screenshot_autoplay(self, *_args):
        if self._screenshot_autoplay_source is not None:
            GLib.source_remove(self._screenshot_autoplay_source)
            self._screenshot_autoplay_source = None

    def cycle_screenshot(self, direction):
        if not self.screenshot_stack or getattr(self, "_screenshot_count", 0) < 2:
            return
        self.screenshot_stack.set_transition_type(
            Gtk.StackTransitionType.SLIDE_LEFT
            if direction > 0 else Gtk.StackTransitionType.SLIDE_RIGHT
        )
        gui_rs.cycle_screenshot(self.screenshot_stack, direction)
        self.screenshot_index = self._visible_screenshot_index()
        gui_rs.screenshot_update_counter(self.screenshot_stack)

    def _update_screenshot_counter(self):
        gui_rs.screenshot_update_counter(self.screenshot_stack)
        if self.screenshot_counter is not None:
            self.screenshot_counter.set_text(
                f"{self.screenshot_index + 1} / {self._screenshot_count}"
            )

    # --- Screenshot lightbox -------------------------------------------------

    def _visible_screenshot_frame(self):
        child = (
            self.screenshot_stack.get_visible_child()
            if self.screenshot_stack
            else None
        )
        if child is None:
            return None
        return child.get_child() if isinstance(child, Gtk.EventBox) else child

    def is_screenshot_zoomed(self):
        return (
            self._screenshot_lightbox is not None
            and self._screenshot_lightbox.get_visible()
        )

    def _screenshot_viewer_has_focus(self):
        if self.screenshot_stack is None:
            return False
        focus = self._window_focused_widget()
        if focus is None:
            return False
        if self.is_screenshot_zoomed():
            return True
        for button in (
            self._screenshot_previous_button,
            self._screenshot_next_button,
        ):
            if button is not None and self._widget_in_subtree(focus, button):
                return True
        for click_box in self.screenshot_stack.get_children():
            if self._widget_in_subtree(focus, click_box):
                return True
        return False

    def _window_focused_widget(self):
        toplevel = self.get_toplevel()
        if toplevel is self:
            return None
        try:
            return toplevel.get_focus()
        except (AttributeError, RuntimeError):
            return None

    @staticmethod
    def _widget_in_subtree(widget, root):
        return widget_within(widget, root)

    def _on_screenshot_canvas_focus(self, click_box, _event, has_focus):
        style = click_box.get_style_context()
        if has_focus:
            style.add_class("linuxtoys-screenshot-canvas-focus")
        else:
            style.remove_class("linuxtoys-screenshot-canvas-focus")
        return False

    def close_screenshot_lightbox(self):
        gui_rs.screenshot_lightbox_close()
        if self._screenshot_lightbox is not None:
            self._screenshot_lightbox.hide()
        self._lightbox_request_id += 1
        self._lightbox_pixbuf = None
        self._lightbox_scaled = None
        self._lightbox_frame = None

    def _on_screenshot_frame_realize(self, event_box):
        window = event_box.get_window()
        if window is None:
            return
        try:
            window.set_cursor(
                Gdk.Cursor.new_from_name(window.get_display(), "zoom-in")
            )
        except Exception:
            pass

    def _on_screenshot_clicked(self, _event_box, event, frame):
        if (
            event.button == Gdk.BUTTON_PRIMARY
            and event.type == Gdk.EventType.BUTTON_PRESS
        ):
            self._open_screenshot_lightbox(frame)
            return True
        return False

    def _open_screenshot_lightbox(self, frame):
        if frame is None or self._destroyed:
            return
        self._screenshot_user_navigated = True
        self._stop_screenshot_autoplay()
        self._lightbox_frame = frame
        self._lightbox_request_id += 1
        if not gui_rs.screenshot_lightbox_open_frame(frame):
            return
        self._screenshot_lightbox.grab_focus()
        self._lightbox_pixbuf = None
        self._lightbox_scaled = None

    def _queue_lightbox_fullres(self, frame):
        # Native lightbox opening already selects and queues the largest known
        # variant through the shared bounded screenshot fetch pool.
        return

    def _finish_lightbox_load(self, target, request_id):
        if self._destroyed or request_id != self._lightbox_request_id:
            return False
        if not self.is_screenshot_zoomed():
            return False
        return gui_rs.screenshot_lightbox_finish(target, 0)

    def _sync_lightbox_to_visible_frame(self):
        if not self.is_screenshot_zoomed():
            return
        frame = self._visible_screenshot_frame()
        if frame is None:
            return
        # Native visible-child tracking already rebinds an open lightbox. This
        # explicit call also covers programmatic/synchronous tests.
        if gui_rs.screenshot_lightbox_open_frame(frame):
            self._stop_screenshot_autoplay()
            self._screenshot_user_navigated = True

    def _on_screenshot_lightbox_realize(self, widget):
        window = widget.get_window()
        if window is not None:
            window.set_background_rgba(Gdk.RGBA(0.0, 0.0, 0.0, 0.0))

    def _on_lightbox_image_allocate(self, _image, allocation):
        if allocation.width <= 64 or allocation.height <= 64:
            return
        gui_rs.screenshot_lightbox_allocate(allocation.width, allocation.height)

    def _refresh_lightbox_image(self):
        allocation = self._lightbox_image.get_allocation()
        gui_rs.screenshot_lightbox_allocate(allocation.width, allocation.height)
        self._lightbox_image.queue_draw()

    def _on_lightbox_clicked(self, _widget, _event):
        self.close_screenshot_lightbox()
        return True

    def _on_lightbox_key_press(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape:
            self.close_screenshot_lightbox()
            return True
        return False


    def _on_open_clicked(self, _button):
        launcher = getattr(self.parent, "_launch_appstream_app", None)
        if launcher is not None:
            launcher(self._selected_install_info)

    def _on_install_clicked(self, _button):
        if self._install_state == "nix_queued":
            opener = getattr(self.parent, "_open_appstream_queue", None)
            if opener is not None:
                opener()
            return
        if self._install_state == "installed":
            remover = getattr(self.parent, "_on_item_remove_clicked", None)
            if remover is not None:
                remover(_button, self._selected_install_info)
            return
        if not self._confirm_install_available():
            return
        if self.on_install_callback:
            self.on_install_callback(self._selected_install_info)

    def _confirm_install_available(self):
        """Stop an install the upstream source can no longer serve.

        AppImage community entries carry forge links that may have been
        deleted or renamed since the feed was published (Fluxer-World's
        repository is one such case). Checking here costs at most one release
        lookup for the single entry the user is installing — never a bulk scan,
        which would hit forge rate limits — and turns a doomed install with no
        explanation into an immediate, explicit answer.
        """
        info = self._selected_install_info
        if not isinstance(info, dict) or info.get("appstream_source") != "appimage":
            return True
        try:
            from . import appimage_catalog

            if not appimage_catalog.repository_gone(info):
                return True
        except Exception:
            return True
        run_message_dialog(
            self.parent,
            title=self.translations.get(
                "appimage_upstream_gone_title", "AppImage no longer available"
            ),
            secondary_text=self.translations.get(
                "appimage_upstream_gone_message",
                "The upstream repository for '{name}' no longer exists, so there "
                "is nothing to download. The project was likely renamed or "
                "removed after this app was listed.",
            ).format(name=info.get("name", "")),
            message_type=Gtk.MessageType.ERROR,
            buttons=[("OK", Gtk.ResponseType.OK)],
            default_response=Gtk.ResponseType.OK,
        )
        return False

    def _open_url(self, _button, url):
        try:
            Gtk.show_uri_on_window(self.parent, url, Gdk.CURRENT_TIME)
        except Exception:
            webbrowser.open(url)
