import asyncio
import html
import os

from .gtk_common import (
    Gdk,
    GLib,
    Gtk,
    load_scaled_pixbuf,
    resolve_symbolic_icon,
    widget_within,
)
from gi.repository import Pango
from . import (
    adult_content,
    get_icon_path,
    compat,
    homebrew_catalog,
    nix_metadata,
    nix_queue,
    revert_helper,
    official_index,
    installed_packages,
    flatpak_residue,
)
from .featured_big_card import build_featured_big_card
from .gtk_dialogs import (
    pango_bold,
    run_message_dialog,
    run_removal_confirmation_dialog,
)
from .source_badges import badge_tooltip_text
from .updater.update_dialog import scripts_blocked_by_version
from . import gui_rs


# Internal IDs whose menu cards should never display a badge.
# Physical script IDs are their filename without the extension; repository and
# AppStream entries use their explicit ``id`` when available.
BADGE_EXCLUDED_IDS = {
    "sysup",
    "pdefaults",
}

# Widget-attribute keys carrying the badge hover-override state on a card.
_BADGE_HOVER_ATTR = "_lt_badge_hover"
_BADGE_HOVER_CONNECTED_ATTR = "_lt_badge_hover_connected"


def _badge_zone_query(card, x, y, keyboard_mode, tooltip):
    """query-tooltip handler answering with the badge inside its overlap zone.

    GTK resolves the tooltip through the deepest child under the pointer and
    then walks up the ancestors; inside the badge/card overlap zone that walk
    lands on the card content, so the card's own description tooltip would
    answer before the badge's tooltip is ever consulted. This user handler
    runs before the widget's tooltip-text class closure: inside the badge
    allocation it answers with the badge description, anywhere else it falls
    through to the normal description tooltip.
    """
    if keyboard_mode:
        return False
    entry = getattr(card, _BADGE_HOVER_ATTR, None)
    if not entry:
        return False
    badge, description = entry
    try:
        translated = badge.translate_coordinates(card, 0, 0)
        allocation = badge.get_allocation()
        if (
            translated is not None
            and allocation.width > 0
            and allocation.height > 0
            and translated[0] <= x < translated[0] + allocation.width
            and translated[1] <= y < translated[1] + allocation.height
        ):
            # Returning True stops the emission before the tooltip-text class
            # closure (GTK's boolean handled accumulator), so the card's own
            # description cannot overwrite the badge description.
            tooltip.set_text(description)
            return True
    except Exception:
        return False
    return False


def attach_badge_hover_override(card, badge, description):
    """Make the badge description win inside the badge/card overlap zone.

    Cards carry their entry description as a tooltip on the EventBox, which is
    what the GTK tooltip walk answers inside the zone where the corner badge
    overlaps the card. Attaching this override to the card lets the badge
    description answer whenever the pointer is inside the badge allocation,
    while every other point keeps the entry description.

    The handler re-reads the badge and description from ``card`` on every
    query, so callers re-attach after featured-card rebinds that rebuild the
    badge and the override stays current. Connecting is idempotent per card.
    """
    if card is None or badge is None or not description:
        return
    setattr(card, _BADGE_HOVER_ATTR, (badge, str(description)))
    if not getattr(card, _BADGE_HOVER_CONNECTED_ATTR, False):
        card.connect("query-tooltip", _badge_zone_query)
        setattr(card, _BADGE_HOVER_CONNECTED_ATTR, True)


class ItemWidgetFactory:
    def create_flowbox(self):
        flowbox = Gtk.FlowBox()
        flowbox.set_valign(Gtk.Align.START)
        flowbox.set_max_children_per_line(10)
        flowbox.set_activate_on_single_click(False)

        flowbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        flowbox.connect("key-press-event", self._on_flowbox_key_press)
        flowbox.connect(
            "selected-children-changed",
            self._on_flowbox_selection_changed
        )
        # Keyboard selections live on the FlowBoxChild wrapper GTK creates
        # around each card, so per-flowbox focus-out never fires. Track the
        # window's focus widget instead: selecting a card and then moving
        # focus to another section retires the retained highlight (mirrors
        # the Featured contract).
        if not getattr(self, "_flowbox_focus_exit_hooked", False):
            self._flowbox_focus_exit_hooked = True
            self._keyboard_selection_flowboxes = []
            self.connect("set-focus", self._on_window_set_focus)
        self._keyboard_selection_flowboxes.append(flowbox)

        flowbox.set_homogeneous(True)
        flowbox.set_margin_left(32)
        flowbox.set_margin_top(8)
        flowbox.set_margin_right(32)
        flowbox.set_margin_bottom(4)
        flowbox.set_column_spacing(16)
        flowbox.set_row_spacing(12)
        return flowbox

    def _on_flowbox_key_press(self, flowbox, event):
        """Activate the selected item when Enter is pressed in a FlowBox."""
        if event.keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False

        # Let focused controls inside a card, such as the removal button,
        # handle their own activation instead of running the selected item.
        if self.get_focus() is not flowbox:
            return False

        selected_children = flowbox.get_selected_children()
        if not selected_children:
            return False

        if (
            self.current_category_info
            and self.current_category_info.get("display_mode", "menu") == "checklist"
        ):
            checked_scripts = [
                check.script_info
                for check in self.check_buttons
                if check.get_active()
            ]
            if checked_scripts:
                self.on_install_checklist(None)
                return True

        self._activate_item(selected_children[0].get_child(), event)
        return True

    def _on_item_remove_focus_in(self, button, event, event_box):
        """Keep the selected card aligned with its focused removal button."""
        flowbox_child = event_box.get_parent()
        flowbox = flowbox_child.get_parent()
        if isinstance(flowbox, Gtk.FlowBox):
            flowbox.select_child(flowbox_child)
        return False

    def _on_flowbox_selection_changed(self, flowbox):
        """Repaint the selection indicator on the painted card surface.

        GTK draws `flowboxchild:selected` chrome on the outer child
        allocation, which is intentionally larger than the inset painted
        card (space for the corner badge). The visible highlight therefore
        moves onto the surface through this class.
        """
        if not isinstance(flowbox, Gtk.FlowBox):
            return
        selected_surfaces = list(
            getattr(flowbox, "_selected_card_surfaces", ()) or ()
        )
        for surface in selected_surfaces:
            try:
                surface.get_style_context().remove_class(
                    "script-item-selected"
                )
            except (AttributeError, RuntimeError):
                continue
        flowbox._selected_card_surfaces = []

        for flowbox_child in flowbox.get_selected_children():
            try:
                event_box = flowbox_child.get_child()
            except AttributeError:
                continue
            surface = getattr(event_box, "card_surface", None)
            if surface is None:
                continue
            ctx = surface.get_style_context()
            ctx.add_class("script-item-selected")
            selected_surfaces.append(surface)
        flowbox._selected_card_surfaces = selected_surfaces

    def _on_window_set_focus(self, _window, focus_widget):
        """Retire menu flowbox keyboard selections left by focus changes.

        Runs on every focus transfer inside the window: a flowbox in
        single-selection mode keeps its retained highlight only for as long
        as focus stays on the FlowBox itself or inside its card subtree.
        Batch-selection flowboxes (local scripts multi-select) are exempt so
        deliberate multi-card selections survive unrelated focus moves.
        """
        tracked = list(getattr(self, "_keyboard_selection_flowboxes", ()) or ())
        if not tracked:
            return False
        survivors = []
        for flowbox in tracked:
            try:
                survivors.append(flowbox)
                if (
                    flowbox.get_selection_mode()
                    is not Gtk.SelectionMode.SINGLE
                    or not flowbox.get_selected_children()
                ):
                    continue
                if focus_widget is None:
                    # Transient clear while the toplevel loses focus.
                    continue
                if focus_widget is flowbox or self._widget_within(
                    focus_widget, flowbox
                ):
                    continue
                flowbox.unselect_all()
            except RuntimeError:
                # A destroyed flowbox cannot hold a selection; stop tracking.
                survivors.pop()
        self._keyboard_selection_flowboxes = survivors
        return False

    @staticmethod
    def _widget_within(widget, root):
        """Whether a widget is `root` or sits inside its subtree."""
        return widget_within(widget, root)

    def animate_item_batch(
        self,
        widgets,
        *,
        duration_ms: int = 120,
        stagger_ms: int = 9,
        delay_ms: int = 0,
    ):
        """Fade cards through one shared frame-paced animation scheduler.

        New batches join the same 20 ms GTK timeout instead of creating an
        overlapping timeout for every population batch. This keeps animation
        work bounded even while a large category is still being populated.
        """
        widgets = [widget for widget in widgets if widget is not None]
        if not widgets:
            return

        duration_us = max(1, int(duration_ms)) * 1000
        stagger_us = max(0, int(stagger_ms)) * 1000
        start_us = GLib.get_monotonic_time() + max(0, int(delay_ms)) * 1000

        animations = getattr(self, "_item_fade_animations", None)
        if animations is None:
            animations = []
            self._item_fade_animations = animations

        for index, widget in enumerate(widgets):
            try:
                widget.set_opacity(0.0)
            except (RuntimeError, AttributeError):
                continue
            animations.append(
                [widget, start_us + index * stagger_us, duration_us]
            )

        if not animations or getattr(self, "_item_fade_timer_id", None):
            return

        def tick():
            now_us = GLib.get_monotonic_time()
            active = []

            for widget, widget_start_us, widget_duration_us in animations:
                progress = (now_us - widget_start_us) / widget_duration_us
                progress = max(0.0, min(1.0, progress))
                opacity = 1.0 - (1.0 - progress) ** 3
                try:
                    widget.set_opacity(opacity)
                except (RuntimeError, AttributeError):
                    continue

                if progress < 1.0:
                    active.append([widget, widget_start_us, widget_duration_us])

            animations[:] = active
            if animations:
                return True

            self._item_fade_timer_id = None
            return False

        self._item_fade_timer_id = GLib.timeout_add(20, tick)

    @staticmethod
    def _uses_linuxtoys_verified_badge(item_info):
        """Return whether this entry is first-party verified by LinuxToys."""
        if item_info.get("is_official", False):
            return True

        path = str(item_info.get("path", "") or "").strip()
        if item_info.get("is_script", False) and path and not path.startswith("repo://"):
            return official_index.is_verified_script(path)

        # Compatibility fallback for older cached/repository entries that predate
        # is_official. Repository-list entries use their name as the official-index
        # identity; AppStream's own is_verified flag remains a separate concept.
        values = [item_info.get("id"), item_info.get("script")]
        if item_info.get("is_repo_entry", False):
            values.append(item_info.get("name"))
        for value in values:
            if not value:
                continue
            candidate = os.path.splitext(os.path.basename(str(value).strip()))[0]
            if official_index.is_verified_name(candidate):
                return True
        return False

    def _native_item_spec(
        self, item_info, checklist=False, force_category=False, *, require_native=True
    ):
        """Return the native-card descriptor, or None for Python-only cards."""
        is_main_category = self.current_category_info is None
        is_subcategory = item_info.get("is_subcategory", False)
        is_category_type = item_info.get("type") == "category"
        is_not_script = not item_info.get("is_script", False)
        is_category_card = (
            force_category
            or is_subcategory
            or (is_category_type and is_not_script)
            or (is_main_category and is_not_script)
        )
        if require_native and not gui_rs.available():
            return None

        is_removable_script = self._is_script_removable(item_info)
        icon_value = str(item_info.get("icon", "application-x-executable") or "")
        icon_path = ""
        icon_name = icon_value

        # Remote icons are first-class sources for the native Rust image loader.
        # Do not classify URL paths ending in .png/.svg/.webp as local filesystem icons.
        is_remote_icon = icon_value.startswith(("https://", "http://", "/v2/"))
        if not is_remote_icon:
            if os.path.isabs(icon_value) and os.path.isfile(icon_value):
                # AppStream and other sources may use any image format supported by
                # GdkPixbuf, including JXL on current Arch/CachyOS catalogs.
                icon_path = icon_value
                icon_name = "application-x-executable"
            elif "/" not in icon_value and icon_value.endswith((".png", ".svg", ".webp")):
                # LinuxToys-bundled relative artwork.
                icon_path = get_icon_path(
                    "local-script.svg"
                    if ".local/linuxtoys/scripts" in (item_info.get("path") or "")
                    else icon_value
                ) or ""
                icon_name = "application-x-executable"

        verified = item_info.get("is_verified", False)
        distro_badge = str(item_info.get("native_distro_badge", "") or "")
        appstream_badge = str(item_info.get("appstream_badge", "") or "")
        badge_path = ""
        internal_id = str(item_info.get("id") or item_info.get("script") or "").strip()
        if not internal_id:
            item_path = str(item_info.get("path", "") or "")
            if item_path and not item_path.startswith("repo://"):
                internal_id = os.path.splitext(os.path.basename(item_path))[0]
        badge_excluded = internal_id.casefold() in {
            value.casefold() for value in BADGE_EXCLUDED_IDS
        }
        if not badge_excluded:
            if self._uses_linuxtoys_verified_badge(item_info):
                badge_path = get_icon_path("ltverified.webp") or ""
            elif verified:
                badge_path = get_icon_path("verified.svg") or ""
            elif item_info.get("is_appstream_entry", False):
                if distro_badge:
                    badge_path = get_icon_path(distro_badge) or ""
                elif appstream_badge:
                    badge_path = get_icon_path(appstream_badge) or ""
            elif item_info.get("is_repo_entry", False):
                badge_path = get_icon_path("distros/linuxtoys.webp") or ""
            elif (
                item_info.get("is_script", False)
                and not item_info.get("is_subcategory", False)
                and not item_info.get("is_nix_flake", False)
                and ".local/linuxtoys/scripts" not in str(item_info.get("path", ""))
            ):
                badge_path = get_icon_path("distros/linuxtoys.webp") or ""

        return {
            "name": adult_content.display_name(item_info.get("name", ""), item_info),
            "name_markup": adult_content.display_name_markup(
                item_info.get("name", ""), item_info
            ),
            "icon_path": icon_path,
            "icon_name": icon_name,
            "badge_path": badge_path,
            "badge_tooltip": badge_tooltip_text(badge_path, self.translations),
            "bold": bool(is_category_card),
            "removable": is_removable_script,
            "checklist": bool(checklist),
            "is_new": bool(item_info.get("is_new", False)),
            "category": bool(is_category_card),
        }

    def _finish_native_item_widget(
        self, event_box, item_info, spec, *, allow_drag=False
    ):
        """Attach Python state/callbacks to a card already constructed by Rust."""
        event_box.info = item_info

        # Nix-only cards warm their app-page metadata as soon as they become
        # visible. The fetch is queued/deduplicated and runs entirely off GTK,
        # so opening the page later builds it complete in one pass.
        if item_info.get("appstream_source") == "nix":
            nix_metadata.prefetch(item_info)

        # The native card constructor receives remote artwork as icon_name.
        # Rebind its Gtk.Image through the same URL-aware loader used by app
        # pages, rather than depending on icon-theme lookup of an HTTPS URL.
        icon_url = str(item_info.get("icon") or "").strip()
        if icon_url.startswith(("https://", "http://")):
            native_icon = gui_rs.card_child(event_box, "linuxtoys-native-icon")
            if isinstance(native_icon, Gtk.Image):
                # Preserve the size chosen by the native constructor: 38 px on
                # ordinary cards and 64 px on large Featured cards. Remote
                # artwork must not be re-bound with a different size or Snap,
                # AppImage and Nix icons end up larger than local source icons.
                icon_size = native_icon.get_pixel_size()
                if icon_size <= 0:
                    icon_size = 38
                gui_rs.set_image_source(
                    native_icon, icon_name=icon_url, size=icon_size
                )

        # Match the Python card contract: hover styling belongs to the inset
        # painted surface, not the outer EventBox whose allocation also reserves
        # room for the edge badge.
        card_surface = gui_rs.card_child(event_box, "linuxtoys-native-surface")
        if card_surface is not None:
            event_box.card_surface = card_surface

        # The source badge is drawn by Rust; its hover description is a
        # translated Python concern, attached like the remove-button tooltip.
        # The card-level override lets it answer inside the badge/card
        # overlap zone, where the card description tooltip would otherwise
        # win the GTK tooltip walk.
        badge_tooltip = str(spec.get("badge_tooltip", "") or "")
        if badge_tooltip:
            badge = gui_rs.card_child(event_box, "linuxtoys-native-badge")
            if isinstance(badge, Gtk.Image):
                badge.set_tooltip_text(badge_tooltip)
                attach_badge_hover_override(event_box, badge, badge_tooltip)

        if spec.get("checklist"):
            check = gui_rs.card_child(event_box, "linuxtoys-native-check")
            if check is not None:
                check.script_info = item_info
                check.connect("toggled", self._on_toggled_check)
                event_box.checkbox = check

        # Rust keeps this control in the card even while it is hidden, allowing
        # terminal completion to update removable state without rebuilding the card.
        remove_btn = gui_rs.card_child(event_box, "linuxtoys-native-remove")
        if remove_btn is not None:
            remove_btn.set_tooltip_text(
                self.translations.get(
                    "term_view_remove", "Remove installed components"
                )
            )
            remove_btn._card_event_box = event_box
            remove_btn.connect("clicked", self._on_item_action_clicked, item_info)
            remove_btn.connect(
                "focus-in-event", self._on_item_remove_focus_in, event_box
            )
            event_box.remove_button = remove_btn

        if remove_btn is not None and not spec.get("checklist"):
            self._set_item_removable_state(
                event_box, bool(spec.get("removable", False))
            )

        if allow_drag:
            event_box.drag_source_set(
                Gdk.ModifierType.BUTTON1_MASK,
                [Gtk.TargetEntry.new("text/uri-list", 0, 0)],
                Gdk.DragAction.COPY,
            )
            event_box.connect("drag-data-get", self.on_drag_data_get)
            event_box.connect("drag-end", self.on_drag_end)

        event_box.connect("enter-notify-event", self.on_item_enter)
        event_box.connect("leave-notify-event", self.on_item_leave)
        event_box.connect("button-press-event", self.on_item_button_press)
        return event_box

    def create_native_item_batch(
        self, flowbox, item_infos, *, checklist=False, allow_drag=False
    ):
        """Construct and insert a homogeneous ordinary-card batch in native GTK."""
        item_infos = list(item_infos)
        if not item_infos:
            return []
        specs = [self._native_item_spec(info, checklist=checklist) for info in item_infos]
        if any(spec is None for spec in specs):
            return None
        try:
            widgets = gui_rs.add_item_cards(flowbox, specs)
        except Exception as error:
            print(f"Warning: native GTK batch creation failed, using Python fallback: {error}")
            return None
        finished = [
            self._finish_native_item_widget(
                widget, info, spec, allow_drag=allow_drag
            )
            for widget, info, spec in zip(widgets, item_infos, specs)
        ]
        return finished

    def create_native_featured_grid_batch(
        self, grid, items_with_positions, card_height: int = 0
    ):
        """Construct ordinary Featured cards directly in their Gtk.Grid cells."""
        items_with_positions = list(items_with_positions)
        if not items_with_positions:
            return []

        infos = [info for info, _position in items_with_positions]
        positions = [position for _info, position in items_with_positions]
        specs = [self._native_item_spec(info) for info in infos]
        if any(spec is None or spec.get("removable") or spec.get("checklist") for spec in specs):
            return None

        try:
            widgets = gui_rs.attach_item_cards_grid(
                grid, specs, positions, card_height=card_height
            )
        except Exception as error:
            print(f"Warning: native Featured grid creation failed, using Python fallback: {error}")
            return None

        return [
            self._finish_native_item_widget(widget, info, spec)
            for widget, info, spec in zip(widgets, infos, specs)
        ]

    def create_native_featured_large_widget(
        self, grid, item_info, position, *, featured_height=0
    ):
        """Construct and attach one two-row Featured card in native GTK."""
        spec = self._native_item_spec(item_info)
        if spec is None or spec.get("checklist"):
            return None
        spec = dict(spec)
        spec["description"] = item_info.get("description", "") or ""
        try:
            widget = gui_rs.attach_featured_large_card(
                grid, spec, position, featured_height
            )
        except Exception as error:
            print(
                "Warning: native Featured large-card creation failed, "
                f"using Python fallback: {error}"
            )
            return None
        if widget is None:
            return None
        return self._finish_native_item_widget(widget, item_info, spec)

    def create_native_featured_big_widget(self, grid, item_info, position, *, featured_height=0):
        """Create and attach a 5x2 Featured big card (5 rows by 2 columns)."""
        widget = build_featured_big_card(
            item_info, featured_height, self.translations
        )
        if widget is None:
            return None
        column, row = position
        grid.attach(widget, column, row, 2, 5)
        return self._finish_native_item_widget(widget, item_info, {})

    def create_featured_big_widget(self, item_info, featured_height=0):
        """Create a standalone Featured big card widget for staging."""
        return build_featured_big_card(item_info, featured_height, self.translations)

    def create_category_slider_card(self, item_info, height):
        """Create a standalone category-slider big card with wired actions."""
        widget = build_featured_big_card(
            item_info, height, self.translations
        )
        if widget is None:
            return None
        return self._finish_native_item_widget(widget, item_info, {})

    def update_native_featured_widget(self, widget, item_info):
        """Rebind one native ordinary Featured card in place."""
        spec = self._native_item_spec(item_info)
        if spec is None or spec.get("removable") or spec.get("checklist"):
            return False
        try:
            updated = gui_rs.update_item_card(widget, spec)
        except Exception as error:
            print(f"Warning: native Featured card update failed: {error}")
            return False
        if updated:
            widget.info = item_info
            widget.set_tooltip_text(item_info.get("description", "") or None)
            # Rebuilding the badge in place drops any tooltip it carried and
            # may place a different badge artwork at the corner.
            badge_tooltip = str(spec.get("badge_tooltip", "") or "")
            if badge_tooltip:
                badge = gui_rs.card_child(widget, "linuxtoys-native-badge")
                if isinstance(badge, Gtk.Image):
                    badge.set_tooltip_text(badge_tooltip)
                    attach_badge_hover_override(widget, badge, badge_tooltip)
        return updated

    def create_item_widget(
        self,
        item_info,
        checklist: bool = False,
        allow_drag: bool = False,
        featured_large: bool = False,
        featured_height: int = 0,
        force_category: bool = False,
    ):
        if featured_large:
            return self._create_featured_large_item_widget(
                item_info, featured_height=featured_height
            )

        # All standard cards are native-only. The Rust GUI owns the complete
        # foreground/card hierarchy; Python only attaches application state,
        # callbacks, and the allocation-dependent category watermark wrapper.
        native_spec = self._native_item_spec(
            item_info,
            checklist=checklist,
            force_category=force_category,
        )
        if native_spec is None:
            raise RuntimeError(
                "Standard cards require the native Rust GUI implementation"
            )

        staging_grid = Gtk.Grid()
        try:
            native_widgets = gui_rs.attach_item_cards_grid(
                staging_grid, [native_spec], [(0, 0)]
            )
            if not native_widgets:
                raise RuntimeError("native constructor returned no widget")

            event_box = native_widgets[0]
            staging_grid.remove(event_box)
            return self._finish_native_item_widget(
                event_box,
                item_info,
                native_spec,
                allow_drag=allow_drag,
            )
        except Exception as error:
            raise RuntimeError(
                f"Native standard-card creation failed: {error}"
            ) from error


    def update_featured_normal_widget(self, widget, item_info):
        """Rebind an existing ordinary Featured card without changing its hierarchy."""
        if self.update_native_featured_widget(widget, item_info):
            return widget

        widget.info = item_info
        widget.set_tooltip_text(item_info.get("description", "") or None)

        label = getattr(widget, "_featured_name_widget", None)
        if isinstance(label, Gtk.Label):
            label.set_markup(
                adult_content.display_name_markup(item_info.get("name", ""), item_info)
            )

        icon = getattr(widget, "_featured_icon_widget", None)
        if isinstance(icon, Gtk.Image):
            icon_value = item_info.get("icon", "application-x-executable")
            icon_size = 38
            pixbuf = None
            if icon_value.endswith((".png", ".svg", ".webp", ".jxl")):
                if not os.path.isabs(icon_value) and "/" not in icon_value:
                    icon_path = get_icon_path(
                        "local-script.svg"
                        if ".local/linuxtoys/scripts" in (item_info.get("path") or "")
                        else icon_value
                    )
                else:
                    icon_path = icon_value if os.path.exists(icon_value) else None
                if icon_path and os.path.exists(icon_path):
                    pixbuf = load_scaled_pixbuf(icon_path, icon_size, icon_size, True)

            if pixbuf is not None:
                icon.set_from_pixbuf(pixbuf)
            else:
                themed = (
                    icon_value
                    if not icon_value.endswith((".png", ".svg", ".webp", ".jxl"))
                    else "application-x-executable"
                )
                icon.set_from_icon_name(themed, Gtk.IconSize.DIALOG)
                icon.set_pixel_size(icon_size)

        overlay = getattr(widget, "_featured_card_overlay", None)
        old_badge = getattr(widget, "_featured_badge_widget", None)
        if overlay is not None and old_badge is not None:
            overlay.remove(old_badge)
            widget._featured_badge_widget = None

        internal_id = str(
            item_info.get("id") or item_info.get("script") or ""
        ).strip()
        if not internal_id:
            item_path = str(item_info.get("path", "") or "")
            if item_path and not item_path.startswith("repo://"):
                internal_id = os.path.splitext(os.path.basename(item_path))[0]

        badge_excluded = internal_id.casefold() in {
            value.casefold() for value in BADGE_EXCLUDED_IDS
        }
        badge_path = ""
        if not badge_excluded:
            if self._uses_linuxtoys_verified_badge(item_info):
                badge_path = get_icon_path("ltverified.webp")
            elif item_info.get("is_verified", False):
                badge_path = get_icon_path("verified.svg")
            elif item_info.get("is_appstream_entry", False):
                distro_badge = str(item_info.get("native_distro_badge", "") or "")
                appstream_badge = str(item_info.get("appstream_badge", "") or "")
                if distro_badge:
                    badge_path = get_icon_path(distro_badge)
                elif appstream_badge:
                    badge_path = get_icon_path(appstream_badge)
            elif item_info.get("is_repo_entry", False):
                badge_path = get_icon_path("distros/linuxtoys.webp")
            elif (
                item_info.get("is_script", False)
                and not item_info.get("is_subcategory", False)
                and not item_info.get("is_nix_flake", False)
                and ".local/linuxtoys/scripts" not in str(item_info.get("path", ""))
            ):
                badge_path = get_icon_path("distros/linuxtoys.webp")

        if overlay is not None and badge_path:
            badge_pixbuf = load_scaled_pixbuf(badge_path, 20, 20, True)
            if badge_pixbuf is not None:
                badge = Gtk.Image.new_from_pixbuf(badge_pixbuf)
                badge.set_halign(Gtk.Align.END)
                badge.set_valign(Gtk.Align.START)
                badge_tooltip = badge_tooltip_text(badge_path, self.translations)
                if badge_tooltip:
                    badge.set_tooltip_text(badge_tooltip)
                    attach_badge_hover_override(widget, badge, badge_tooltip)
                overlay.add_overlay(badge)
                badge.show()
                widget._featured_badge_widget = badge

        style = widget.card_surface.get_style_context()
        if item_info.get("is_new", False):
            style.add_class("script-item-new")
        else:
            style.remove_class("script-item-new")

        return widget

    def _create_python_featured_large_widget(
        self, item_info, featured_height: int = 0
    ):
        """Build the 1x2 Featured card with GTK widgets as a native fallback."""
        spec = self._native_item_spec(item_info, require_native=False)
        if spec is None:
            return None

        outer_height = int(featured_height) if featured_height > 0 else 116
        content_height = max(1, outer_height - 30)

        event_box = Gtk.EventBox()
        event_box.set_size_request(128, outer_height)
        event_box.set_hexpand(True)
        event_box.set_vexpand(True)

        overlay = Gtk.Overlay()
        overlay.set_name("linuxtoys-native-overlay")
        event_box.add(overlay)

        surface = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        surface.set_name("linuxtoys-native-surface")
        surface.get_style_context().add_class("script-item")
        if spec.get("is_new"):
            surface.get_style_context().add_class("script-item-new")
        surface.set_margin_top(4)
        surface.set_margin_bottom(4)
        surface.set_margin_start(4)
        surface.set_margin_end(4)
        surface.set_size_request(108, content_height)
        overlay.add(surface)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.set_margin_top(12)
        row.set_margin_bottom(12)
        row.set_margin_start(12)
        row.set_margin_end(12)

        icon = Gtk.Image()
        icon.set_name("linuxtoys-native-icon")
        icon.set_valign(Gtk.Align.CENTER)
        icon_size = 64
        icon_path = str(spec.get("icon_path") or "")
        icon_name = str(spec.get("icon_name") or "")
        pixbuf = (
            load_scaled_pixbuf(icon_path, icon_size, icon_size, True)
            if icon_path
            else None
        )
        if pixbuf is not None:
            icon.set_from_pixbuf(pixbuf)
        elif icon_name and not icon_name.startswith(
            ("https://", "http://", "/v2/")
        ):
            icon.set_from_icon_name(icon_name, Gtk.IconSize.DIALOG)
        else:
            icon.set_from_icon_name(
                "application-x-executable", Gtk.IconSize.DIALOG
            )
        icon.set_pixel_size(icon_size)
        row.pack_start(icon, False, False, 0)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        text_box.set_hexpand(True)
        text_box.set_vexpand(True)
        row.pack_start(text_box, True, True, 0)

        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        name_row.set_halign(Gtk.Align.CENTER)
        leading = Gtk.Box()
        trailing = Gtk.Box()
        name_row.pack_start(leading, True, True, 0)
        name_label = Gtk.Label()
        name_label.set_name("linuxtoys-native-name")
        name_markup = str(
            spec.get("name_markup")
            or html.escape(str(spec.get("name") or ""), quote=False)
        )
        name_label.set_markup(f'<span size="large"><b>{name_markup}</b></span>')
        name_label.set_valign(Gtk.Align.CENTER)
        name_label.set_ellipsize(Pango.EllipsizeMode.END)
        name_row.pack_start(name_label, False, False, 0)

        remove_button = Gtk.Button()
        remove_button.set_name("linuxtoys-native-remove")
        remove_button.set_relief(Gtk.ReliefStyle.NONE)
        remove_button.set_valign(Gtk.Align.CENTER)
        remove_button.set_margin_start(6)
        remove_button.set_can_focus(True)
        remove_button.set_no_show_all(True)
        remove_button.get_style_context().add_class(
            "linuxtoys-featured-card-action"
        )
        remove_button.set_image(
            Gtk.Image.new_from_icon_name(
                "system-run-symbolic", Gtk.IconSize.MENU
            )
        )
        name_row.pack_start(remove_button, False, False, 0)
        name_row.pack_start(trailing, True, True, 0)
        text_box.pack_start(name_row, True, True, 0)

        description_text = str(item_info.get("description", "") or "")
        description = Gtk.Label()
        description.set_name("linuxtoys-native-description")
        description.set_markup(
            f"<span>{html.escape(description_text, quote=False)}</span>"
        )
        description.set_line_wrap(True)
        description.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        description.set_ellipsize(Pango.EllipsizeMode.END)
        description.set_lines(3)
        description.set_justify(Gtk.Justification.CENTER)
        description.set_halign(Gtk.Align.FILL)
        description.set_valign(Gtk.Align.CENTER)
        description.set_hexpand(True)
        description.set_vexpand(True)
        description.get_style_context().add_class("dim-label")
        text_box.pack_start(description, True, True, 0)

        surface.pack_start(row, True, True, 0)

        badge_path = str(spec.get("badge_path") or "")
        if badge_path:
            badge_pixbuf = load_scaled_pixbuf(badge_path, 20, 20, True)
            if badge_pixbuf is not None:
                badge = Gtk.Image.new_from_pixbuf(badge_pixbuf)
                badge.set_name("linuxtoys-native-badge")
                badge.set_halign(Gtk.Align.END)
                badge.set_valign(Gtk.Align.START)
                overlay.add_overlay(badge)

        event_box.show_all()
        event_box.set_events(
            event_box.get_events()
            | Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        return self._finish_native_item_widget(event_box, item_info, spec)

    def _create_featured_large_item_widget(self, item_info, featured_height: int = 0):
        """Create the large Featured variant, preferring the native GTK card."""
        staging_grid = Gtk.Grid()
        try:
            widget = self.create_native_featured_large_widget(
                staging_grid, item_info, (0, 0), featured_height=featured_height
            )
        except Exception as error:
            print(
                "Warning: native Featured large-card creation failed, "
                f"using Python fallback: {error}"
            )
            widget = None
        if widget is not None:
            staging_grid.remove(widget)
            return widget
        widget = self._create_python_featured_large_widget(
            item_info, featured_height=featured_height
        )
        if widget is None:
            raise RuntimeError("Large Featured cards could not be created")
        return widget

    def _is_script_removable(self, item_info, *, script_cache=None):
        """Check if a script item is installed and can be removed."""
        # Entries built by installed_packages.installed_nix_entries() come from
        # the Nix registry/modules, but a completed removal can leave the card
        # alive until the next rebuild. Verify package/service rows against the
        # current observed state so removed entries stop looking installed.
        # Imported flakes stay registry-driven: their state record removal is
        # reflected by the registry sync, not the package snapshot.
        if item_info.get("installed_nix_entry"):
            if item_info.get("is_nix_flake"):
                return installed_packages.nix_flake_installed(item_info)
            return installed_packages.installed_source(item_info) is not None
        if item_info.get("nix_hardware"):
            return installed_packages.installed_source(item_info) is not None
        if item_info.get("appstream_source") == "homebrew":
            return installed_packages.installed_source(item_info) is not None
        # Use the search cache's pre-computed removable state whenever possible.
        # While a background refresh populates its replacement, keep reading the
        # previous complete generation instead of probing every item individually.
        cache = script_cache or self.script_cache
        if not getattr(cache, "is_populated", False):
            previous = getattr(self, "_script_cache_previous", None)
            if previous is not None and getattr(previous, "is_populated", False):
                cache = previous
        if cache is not None and getattr(cache, "is_populated", False):
            return cache.is_script_removable(item_info)
        if item_info.get("is_appstream_entry"):
            return installed_packages.installed_source(item_info) is not None

        # Fallback to direct computation if the cache is not ready yet
        if item_info.get("is_repo_entry"):
            return bool(
                revert_helper._load_last_execution(
                    item_info.get("name", "")
                )
            )
        if not item_info.get("is_script"):
            return False
        script_path = item_info.get("path", "")
        if not script_path or not os.path.isfile(script_path):
            return False
        script_name = item_info.get("name", "")
        if not script_name:
            return False

        revert_capability = compat.get_revert_capability(script_path)
        if revert_capability == "no":
            return False

        # Internal revert re-runs the script itself for removal
        if revert_capability == "internal":
            return bool(revert_helper._load_last_execution(script_name))

        # Manual revert requires a registry entry and enabled manual revert
        if not compat.should_enable_manual_revert(script_path):
            return False

        return bool(revert_helper._load_last_execution(script_name))

    @staticmethod
    def _is_terminal_script_info(item_info):
        """Whether an entry runs through the deferred terminal-script batch."""
        if not isinstance(item_info, dict):
            return False
        if (
            item_info.get("is_appstream_entry")
            or str(item_info.get("appstream_source") or "").strip()
            or item_info.get("is_apt_refresh")
            or item_info.get("nix_hardware")
        ):
            return False
        if item_info.get("is_repo_entry"):
            return True
        return bool(item_info.get("is_script"))

    @staticmethod
    def _is_card_queueable(item_info):
        """Whether a not-installed card offers an install-queue action."""
        if not isinstance(item_info, dict) or item_info.get("is_apt_refresh"):
            return False
        source = str(item_info.get("appstream_source") or "").strip()
        if source == "nix-flake" or item_info.get("is_nix_flake"):
            return False
        if source == "nix":
            return bool(
                item_info.get("is_appstream_entry")
                or str(item_info.get("nix_name") or "").strip()
                or str(item_info.get("package-name") or "").strip()
            )
        if (
            any(
                item_info.get(key)
                for key in (
                    "is_subcategory",
                    "is_create_script",
                    "is_aur_category",
                    "nix_hardware",
                    "is_flatpak_extension",
                    "is_local_package",
                )
            )
            or item_info.get("type") == "category"
        ):
            return False
        if item_info.get("is_appstream_entry"):
            return True
        if ItemWidgetFactory._is_terminal_script_info(item_info):
            path = str(item_info.get("path") or "").strip()
            if item_info.get("is_repo_entry"):
                return bool(str(item_info.get("name") or "").strip() and path)
            return bool(path.lower().endswith(".sh") and os.path.isfile(path))
        return False

    def _is_card_queued(self, item_info):
        """Whether an install for this card is already pending in a queue."""
        if not isinstance(item_info, dict):
            return False
        source = str(item_info.get("appstream_source") or "").strip()
        if source == "nix":
            try:
                return nix_queue.install_queued(item_info)
            except Exception:
                return False
        runner = getattr(self, "_appstream_runner", None)
        if not runner:
            return False
        if item_info.get("is_appstream_entry"):
            appstream_id = str(item_info.get("appstream_id") or "").strip()
            if not appstream_id:
                return False
            try:
                return runner.status_for_appstream_id(appstream_id) == "queued"
            except Exception:
                return False
        if self._is_terminal_script_info(item_info):
            pending = getattr(runner, "has_pending_terminal_script", None)
            if callable(pending):
                try:
                    return bool(pending(item_info))
                except Exception:
                    return False
        return False

    @staticmethod
    def _set_remove_button_mode(
        remove_btn, queue_action, add_to_queue=False, open_queue=False
    ):
        """Switch one card's action control between Remove, Queue and Open queue."""
        queue_action = bool(queue_action)
        add_to_queue = bool(add_to_queue)
        open_queue = bool(open_queue)
        if add_to_queue:
            symbolic_icon = "list-add-symbolic"
            action_class = "suggested-action"
        elif open_queue:
            symbolic_icon = "appointment-soon-symbolic"
            action_class = "suggested-action"
        elif queue_action:
            symbolic_icon = "system-run-symbolic"
            action_class = "suggested-action"
        else:
            symbolic_icon = "edit-delete-symbolic"
            action_class = "destructive-action"
        icon_name = resolve_symbolic_icon(symbolic_icon)
        image = remove_btn.get_image()
        if not isinstance(image, Gtk.Image):
            image = Gtk.Image()
            remove_btn.set_image(image)
        image.set_from_icon_name(icon_name, Gtk.IconSize.MENU)
        context = remove_btn.get_style_context()
        context.remove_class("suggested-action")
        context.remove_class("destructive-action")
        context.add_class(action_class)

    def _set_item_removable_state(self, event_box, removable):
        """Toggle an existing card's action affordance without rebuilding it."""
        remove_btn = getattr(event_box, "remove_button", None)
        if remove_btn is None:
            remove_btn = gui_rs.card_child(event_box, "linuxtoys-native-remove")
        if remove_btn is None:
            return False

        removable = bool(removable)
        info = getattr(event_box, "info", None) or {}
        queue_action = removable and nix_queue.removal_pending(info)
        is_category = bool(
            info.get("is_subcategory", False)
            or info.get("type") == "category"
        )
        queued = (not removable) and self._is_card_queued(info)
        queueable = (
            (not removable)
            and not queued
            and not is_category
            and self._is_card_queueable(info)
        )
        show_action = removable or queued or queueable
        # Dependency protection overlay: provider features stay recognized as
        # installed (installed-card styling), but the removal control is
        # switched off while dependents exist. Homebrew formula blocks stay
        # clickable so the reason can be explained.
        block_info = info
        blockers = []
        blocked = False
        homebrew_blocked = False
        if removable:
            if info.get("is_appstream_entry"):
                block_info = installed_packages.installed_source(info) or info
            blockers = installed_packages.dependency_blockers(block_info)
            blocked = bool(blockers)
            # Homebrew dependency blocks keep the control clickable so the user
            # can read the reason and the packages that need the formula; the
            # removal handler refuses before anything runs.
            homebrew_blocked = bool(
                (
                    installed_packages.homebrew_dependency_details(block_info)
                    or {}
                ).get("dependents")
            )

        # Only ordinary cards carry the reserved left removal slot; Featured
        # large/big actions sit in a name/header row that must stay untouched.
        is_standard = (
            remove_btn.get_name() == "linuxtoys-native-remove"
            and remove_btn.get_style_context().has_class(
                "installed-card-remove-left"
            )
        )
        row = remove_btn.get_parent()
        if is_standard and row is not None:
            style = row.get_style_context()
            if removable:
                style.add_class("installed-card")
            else:
                style.remove_class("installed-card")

        label = gui_rs.card_child(event_box, "linuxtoys-native-name")
        if is_standard and isinstance(label, Gtk.Label):
            label.set_margin_start(0 if show_action else (0 if is_category else 22))

        self._set_remove_button_mode(
            remove_btn, queue_action,
            add_to_queue=queueable, open_queue=queued,
        )
        if show_action:
            remove_btn.set_no_show_all(False)
            remove_btn.show()
            remove_btn.set_sensitive(not blocked or homebrew_blocked)
            if removable:
                if blocked:
                    remove_btn.set_tooltip_text(
                        installed_packages.dependency_block_tooltip(
                            block_info, self.translations
                        )
                    )
                elif queue_action:
                    remove_btn.set_tooltip_text(
                        self.translations.get(
                            "queue_tooltip_active",
                            "Operations are waiting in the queue",
                        )
                    )
                else:
                    remove_btn.set_tooltip_text(None)
            elif queued:
                remove_btn.set_tooltip_text(
                    self.translations.get(
                        "card_open_queue_tooltip", "Open installation queue"
                    )
                )
            else:
                remove_btn.set_tooltip_text(
                    self.translations.get(
                        "add_to_queue_tooltip", "Add to installation queue"
                    )
                )
        else:
            remove_btn.hide()
            remove_btn.set_no_show_all(True)
            remove_btn.set_tooltip_text(None)

        return True

    def _refresh_flowbox_removable_states(self, flowbox):
        """Refresh removal controls on already-built cards in one FlowBox."""
        if flowbox is None:
            return
        for flowbox_child in flowbox.get_children():
            event_box = flowbox_child.get_child()
            item_info = getattr(event_box, "info", None)
            if not item_info:
                continue
            self._set_item_removable_state(
                event_box, self._is_script_removable(item_info)
            )

    def _refresh_search_result_removable_states(self):
        """Refresh removal controls on cards shown in the search results view.

        Search keeps its result cards alive across terminal/back navigation,
        like every other view. A removal that completes underneath it (an
        AppStream queue job, or any state change while the search view sits
        visible) must update these cards in place, or the stale "Remove"
        affordance would survive until a future search re-renders them.
        """
        flowboxes = getattr(self, "_search_result_flowboxes", None)
        if not flowboxes:
            return
        for flowbox in list(flowboxes):
            self._refresh_flowbox_removable_states(flowbox)

    def _refresh_card_tree_states(self, widget):
        """In-place refresh for card trees that are not plain FlowBoxes."""
        if widget is None:
            return
        info = getattr(widget, "info", None)
        if isinstance(info, dict) and getattr(widget, "remove_button", None) is not None:
            self._set_item_removable_state(widget, self._is_script_removable(info))
        get_children = getattr(widget, "get_children", None)
        if callable(get_children):
            for child in list(get_children()):
                self._refresh_card_tree_states(child)

    def _refresh_featured_card_states(self):
        """Update Featured cards, including app-page grids and big cards."""
        roots = [getattr(self, "random_scripts_flowbox", None)]
        main_stack = getattr(self, "main_stack", None)
        page = None
        if main_stack is not None:
            try:
                page = main_stack.get_child_by_name("app_page")
            except Exception:
                page = None
        if page is not None:
            roots.append(getattr(page, "_featured_fill_flowbox", None))
            roots.append(getattr(page, "_featured_fill_grid", None))
        for root in roots:
            self._refresh_card_tree_states(root)

    def _show_dependency_blocked_dialog(self, info, blockers):
        """Explain why a removal is protected, including Homebrew chains."""
        message = installed_packages.homebrew_dependency_message(
            info, self.translations, package_formatter=pango_bold
        )
        secondary_markup = message is not None
        if message is None:
            message = self.translations.get(
                "dependency_block_message",
                "Installed software still depends on '{name}'. "
                "Remove it first:\n\n{blockers}",
            ).format(
                name=info.get("name", "This feature"),
                blockers="\n".join(f"• {blocker}" for blocker in blockers),
            )
        run_message_dialog(
            self,
            title=self.translations.get(
                "dependency_block_title", "Removal Blocked"
            ),
            secondary_text=message,
            secondary_markup=secondary_markup,
            message_type=Gtk.MessageType.WARNING,
            buttons=[("OK", Gtk.ResponseType.OK)],
        )

    def _on_item_action_clicked(self, button, item_info):
        """Route a card action click to removal, queueing or the queue view."""
        if self._is_script_removable(item_info):
            self._on_item_remove_clicked(button, item_info)
            return
        if self._is_card_queued(item_info):
            self._open_appstream_queue()
            return
        if self._is_card_queueable(item_info):
            event_box = getattr(button, "_card_event_box", None)
            if event_box is None:
                event_box = button.get_parent()
            self._queue_card_install(event_box, item_info)

    def _queue_card_install(self, event_box, item_info):
        """Queue a script, repository, AppStream or Nix install without a terminal."""
        runner = getattr(self, "_appstream_runner", None)
        if runner is None or not isinstance(item_info, dict):
            return
        source = str(item_info.get("appstream_source") or "").strip()
        if source == "homebrew" and not homebrew_catalog.enabled():
            check_homebrew = getattr(self, "_check_homebrew_source", None)
            if callable(check_homebrew):
                check_homebrew()
            return

        def queue_added():
            if event_box is not None:
                self._set_item_removable_state(event_box, False)
            if callable(getattr(self, "_on_appstream_queue_changed", None)):
                self._on_appstream_queue_changed()

        def show_error(error):
            run_message_dialog(
                self,
                title=self.translations.get("queue_error_title", "Queue Error"),
                secondary_text=str(error),
                message_type=Gtk.MessageType.ERROR,
                buttons=[("OK", Gtk.ResponseType.OK)],
            )

        if source == "nix":
            try:
                nix_queue.add(item_info, action="install")
            except Exception as error:
                show_error(error)
                return
            queue_added()
            return

        if source == "homebrew":
            deps = [item_info]
        else:
            process = getattr(self, "_process_needed_scripts", None)
            if not callable(process):
                return
            try:
                deps = asyncio.run(process([item_info]))
            except Exception as error:
                print(f"Warning: could not resolve card queue dependencies: {error}")
                return
        if not deps:
            return
        terminal_deps = []
        runner_deps = []
        for dep in deps:
            if self._is_terminal_script_info(dep):
                terminal_deps.append(dep)
            else:
                runner_deps.append(dep)
        try:
            if terminal_deps:
                runner.enqueue_terminal_scripts_deferred(terminal_deps)
            if runner_deps:
                runner.enqueue_deferred(runner_deps)
        except ValueError as error:
            show_error(error)
            return
        except Exception as error:
            print(f"Warning: could not enqueue card install: {error}")
            return
        queue_added()

    def _on_item_remove_clicked(self, button, item_info):
        """Handle remove button click on a script item."""
        # Check if reboot is required before proceeding
        if self.reboot_required:
            if not self._show_reboot_warning_dialog():
                return

        # A merged AppStream card may be installed from a non-default source.
        # Remove the source that actually owns the installation.
        remove_info = item_info
        if item_info.get("is_appstream_entry"):
            remove_info = (
                installed_packages.installed_source(item_info) or item_info
            )

        # Provider features (Homebrew, Flathub, Snapcraft, Paru, Gear Lever)
        # stay listed as installed, but their removal is blocked while
        # anything installed through them still exists.
        blockers = installed_packages.dependency_blockers(remove_info)
        if blockers:
            self._show_dependency_blocked_dialog(remove_info, blockers)
            return

        # AppStream removals use the same persistent hidden PTY as installs.
        # Keep every other removal on the existing terminal-view path.
        if item_info.get("is_appstream_entry"):
            # Registry-managed AppStream removals run a generated uninstall
            # script: the outdated-version gate applies before confirmation.
            if scripts_blocked_by_version(
                self, self.translations, removable_script_info=remove_info
            ):
                return

            script_name = item_info.get("name", "Script")
            confirmed, remove_leftover = run_removal_confirmation_dialog(
                self,
                title=self.translations.get(
                    "remove_confirm_title", "Remove Installed Components?"
                ),
                message=self.translations.get(
                    "remove_confirm_message",
                    "LinuxToys will attempt to remove all components installed by "
                    "'{script_name}'. Do you want to continue?",
                ).format(script_name=script_name),
                translations=self.translations,
                confirm_label=self.translations.get("yes", "Yes"),
                leftover_paths=flatpak_residue.residual_data_paths(remove_info),
                default_response=Gtk.ResponseType.CANCEL,
            )
            if not confirmed:
                return

            remove_entry = revert_helper.build_uninstall_script_entry(
                remove_info, self.translations
            )
            if not remove_entry:
                run_message_dialog(
                    self,
                    title=self.translations.get(
                        "remove_not_available_title", "Removal Not Available"
                    ),
                    secondary_text=self.translations.get(
                        "remove_not_available_message",
                        "No removable components were detected for this script.",
                    ),
                    message_type=Gtk.MessageType.INFO,
                    buttons=[("OK", Gtk.ResponseType.OK)],
                )
                return

            self._appstream_runner.enqueue_removal(
                remove_info,
                remove_entry,
                record_id=(
                    item_info.get("_appstream_queue_record_id")
                    or remove_info.get("_appstream_queue_record_id")
                ),
                remove_leftover_data=remove_leftover,
            )
            return

        # Use a copy without auto_run so the term view waits for the removal flow
        script_copy = dict(item_info)
        script_copy.pop("auto_run", None)

        # Open the term view for the script and trigger the existing removal flow
        run_box = self.open_term_view(
            [script_copy], removable_script_info=item_info, auto_run=False
        )
        if run_box:
            run_box.on_button_remove_clicked(None)

    def on_item_enter(self, widget, event):
        """Handle mouse entering a script/category item - add hover effect."""
        try:
            # Hover effect belongs to the painted card surface; the outer
            # EventBox may include transparent room for an edge badge.
            card_surface = getattr(widget, "card_surface", widget)
            card_surface.get_style_context().add_class("script-item-hover")
            # Force a redraw
            card_surface.queue_draw()
        except Exception as e:
            print(f"Error in hover enter: {e}")

        return False

    def on_item_leave(self, widget, event):
        """Handle mouse leaving a script/category item - remove hover effect."""
        try:
            card_surface = getattr(widget, "card_surface", widget)
            style_context = card_surface.get_style_context()
            style_context.remove_class("script-item-hover")
            # Force a redraw
            card_surface.queue_draw()
        except Exception as e:
            print(f"Error in hover leave: {e}")

        return False

    def on_item_button_press(self, widget, event):
        """Handle mouse button presses on items - both left and right clicks."""
        if event.button == 1:  # Left click
            # Determine the appropriate click handler based on item type and context
            info = widget.info

            if (
                ".local/linuxtoys/scripts/" in (info.get("path") or "")
                and event.state & Gdk.ModifierType.CONTROL_MASK
            ):
                if event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS:
                    self._edit_local_script(widget.info)
                return False
            self._activate_item(widget, event)
            return True

        elif event.button == 3:  # Right click
            self._show_context_menu(widget, event)
            return True

        return False

    def _activate_item(self, widget, event):
        """Route keyboard and pointer activation through the same handlers."""
        info = widget.info

        # Route by the item's own type, not by the global search state. Search
        # remains active while an app page is open, and using it here would make
        # unrelated category cards behave like executable scripts.
        if info.get("is_homebrew_category"):
            self._activate_homebrew_category(widget, event)
        elif info.get("is_nix_category"):
            self._activate_nix_category(widget, event)
        elif info.get("is_aur_category"):
            self._activate_aur_category(info)
        elif info.get("installed_nix_entry"):
            # Installed Nix packages open their normal app page (with the Nix
            # source selected and the removal control there). Imported flakes
            # have no app page, so their management action stays on the card.
            if info.get("is_nix_package"):
                self.open_app_page(info)
            else:
                self._on_item_remove_clicked(None, info)
        elif info.get("is_script", False):
            self.on_script_clicked(widget, event)
        else:
            self.on_category_clicked(widget, event)

    def _activate_category_info(self, info):
        """Activate a category/subcategory without a source card (sidebar rows)."""
        if info.get("is_homebrew_category"):
            self._activate_homebrew_category(None, None)
        elif info.get("is_nix_category"):
            self._activate_nix_category(None, None)
        elif info.get("is_aur_category"):
            self._activate_aur_category(info)
        else:
            # Mirror on_category_clicked's reboot gate for plain categories.
            if self.reboot_required and not self._show_reboot_warning_dialog():
                return
            self._open_category_browser(info)

    def _show_context_menu(self, widget, event):
        """Show context menu for right-click on items."""
        info = widget.info

        # Only show context menu for local scripts
        if not self._is_local_script(info):
            return

        # Get all selected local scripts
        selected_children = self.scripts_flowbox.get_selected_children()
        selected_infos = []
        for child in selected_children:
            event_box = child.get_child()
            item_info = event_box.info
            if self._is_local_script(item_info):
                selected_infos.append(item_info)

        # If multiple selected, show limited menu
        if len(selected_infos) > 1:
            menu = Gtk.Menu()

            # Export option
            export_item = Gtk.MenuItem(label=self.translations.get("export", "Export"))
            export_item.connect(
                "activate", lambda item: self._export_local_scripts(selected_infos)
            )
            menu.append(export_item)

            # Delete option
            delete_item = Gtk.MenuItem(
                label=self.translations.get("delete_script", "Delete Script")
            )
            delete_item.connect(
                "activate", lambda item: self._delete_local_scripts(selected_infos)
            )
            menu.append(delete_item)

            menu.show_all()
            menu.popup_at_pointer(event)
        else:
            # Single selection menu
            menu = Gtk.Menu()

            # Export option
            export_item = Gtk.MenuItem(label=self.translations.get("export", "Export"))
            export_item.connect(
                "activate", lambda item: self._export_local_script(info)
            )
            menu.append(export_item)

            # Edit option
            edit_item = Gtk.MenuItem(
                label=self.translations.get("edit_script", "Edit Script")
            )
            edit_item.connect("activate", lambda item: self._edit_local_script(info))
            menu.append(edit_item)

            # Delete option
            delete_item = Gtk.MenuItem(
                label=self.translations.get("delete_script", "Delete Script")
            )
            delete_item.connect(
                "activate", lambda item: self._delete_local_script(info)
            )
            menu.append(delete_item)

            menu.show_all()
            menu.popup_at_pointer(event)
