"""GTK view listing features that LinuxToys can currently remove."""

import os

from . import get_icon_path, gui_rs, installed_packages, nix_catalog, nix_queue, parser, registry_utils
from .gtk_common import Gtk, resolve_symbolic_icon
from .revert_helper import _get_executed_script_names


def _searchable_text(info):
    """Return the case-folded text used by the view-local search filter."""
    values = [
        info.get("name"),
        info.get("description"),
        info.get("repo"),
        info.get("developer"),
        info.get("registry_name"),
        info.get("nix_name"),
        info.get("nix_flake_reference"),
        info.get("appstream_id"),
        info.get("appstream_source"),
        info.get("appstream_canonical_name"),
        info.get("appstream_launchable"),
    ]
    for key in (
        "package-name",
        "nix_scopes",
        "nix_categories",
        "keywords",
        "appstream_categories",
    ):
        value = info.get(key)
        if isinstance(value, (list, tuple, set)):
            values.extend(value)
        else:
            values.append(value)
    return " ".join(str(value) for value in values if value).casefold()


def _matches_search_query(info, tokens):
    """Match every whitespace-separated token against an installed entry."""
    haystack = _searchable_text(info)
    return all(token in haystack for token in tokens)


class InstalledFeaturesView(Gtk.ScrolledWindow):
    def __init__(self, parent):
        super().__init__()
        self.parent_window = parent
        self._filter_query = ""
        self._keyed_entries = []
        self._loaded = False
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.content.set_margin_start(32)
        self.content.set_margin_end(32)
        self.content.set_margin_top(18)
        self.content.set_margin_bottom(18)
        self.add(self.content)
        self.refresh()

    def set_search_query(self, query):
        """Filter the rendered installed entries without leaving this view."""
        query = str(query or "").strip()
        if query == self._filter_query:
            return
        self._filter_query = query
        if self._loaded:
            self._render_entries()

    def refresh(self):
        cache = self.parent_window.script_cache
        if not cache.is_populated:
            self._loaded = False
            self._keyed_entries = []
            gui_rs.reconcile_list_rows(self.content, state="loading")
            self.show_all()
            return

        cache.refresh_removable_cache()
        installed = [
            info for info in cache.get_all_scripts()
            if cache.is_script_removable(info)
        ]

        snapshot = installed_packages.snapshot()
        flatpak_ids = snapshot.get("flatpak", {}).keys()
        appstream_installed = parser.get_installed_appstream_entries(
            snapshot.get("native", ()),
            flatpak_ids,
            executed_names=_get_executed_script_names(),
            translations=self.parent_window.translations,
        )
        seen = {
            info.get("path") or (info.get("name", ""), info.get("repo", ""))
            for info in installed
        }
        for info in appstream_installed:
            key = info.get("path") or (info.get("name", ""), info.get("repo", ""))
            if key in seen or not cache.is_script_removable(info):
                continue
            seen.add(key)
            installed.append(info)

        # External packages installed through the package view have no catalog
        # entry backing them. Their registry transactions record a package-file
        # or AppImage install, so surface them here to stay removable.
        known_registry_names = {
            str(item.get("registry_name") or item.get("name") or "").strip()
            for item in cache.get_all_scripts()
        }
        known_registry_names.discard("")
        for registry_name in registry_utils.get_local_package_entries():
            if registry_name in known_registry_names:
                continue
            info = {
                "name": registry_name,
                "description": "",
                "icon": "package-x-generic",
                "repo": "",
                "path": "",
                "is_script": True,
                "is_local_package": True,
                "registry_name": registry_name,
            }
            key = self._stable_key(info)
            if key in seen:
                continue
            seen.add(key)
            installed.append(info)

        # Nix packages and imported flakes carry their own declarative
        # transactions; surface them here so the standard removal flow
        # applies to them too.
        if nix_catalog.linux_arch():
            for info in installed_packages.installed_nix_entries():
                key = self._stable_key(info)
                if key in seen:
                    continue
                seen.add(key)
                installed.append(info)

        installed.sort(key=lambda info: str(info.get("name", "")).casefold())
        self._keyed_entries = [
            (self._stable_key(info), info) for info in installed
        ]
        self._loaded = True
        self._render_entries()

    def _render_entries(self):
        """Render the complete list or the rows matching the active filter."""
        tokens = tuple(
            token for token in self._filter_query.casefold().split() if token
        )
        if tokens:
            keyed = [
                item
                for item in self._keyed_entries
                if _matches_search_query(item[1], tokens)
            ]
        else:
            keyed = self._keyed_entries

        if not self._keyed_entries:
            empty_text = self.parent_window.translations.get(
                "installed_features_empty",
                "No removable features are currently installed.",
            )
            gui_rs.reconcile_list_rows(
                self.content, state="empty", empty_text=empty_text
            )
            self.show_all()
            return

        if not keyed:
            empty_text = self.parent_window.translations.get(
                "installed_features_no_search_results",
                "No installed features match your search.",
            )
            gui_rs.reconcile_list_rows(
                self.content, state="empty", empty_text=empty_text
            )
            self.show_all()
            return

        specs = [self._row_spec(info, key) for key, info in keyed]
        rows = gui_rs.reconcile_list_rows(self.content, specs)
        for key, info in keyed:
            self._bind_row(rows[key], info)

        self.show_all()

    @staticmethod
    def _stable_key(info):
        path = str(info.get("path") or "").strip()
        if path:
            return f"path:{path}"
        appstream_id = str(info.get("appstream_id") or "").strip()
        source = str(info.get("appstream_source") or "").strip()
        package = info.get("package-name") or ""
        if isinstance(package, (list, tuple, set)):
            package = ",".join(sorted(str(value) for value in package))
        if appstream_id or package:
            return f"appstream:{source}:{appstream_id}:{package}"
        return "entry:{}:{}".format(
            str(info.get("name", "")).casefold(),
            str(info.get("repo", "")).casefold(),
        )

    def _bind_row(self, row, info):
        launch = gui_rs.card_child(row, "linuxtoys-list-row-launch")
        if launch is not None:
            launch.set_tooltip_text(
                self.parent_window.translations.get("app_page_open", "Open")
            )
            launch.connect("clicked", self._launch, info)
        action = gui_rs.card_child(row, "linuxtoys-list-row-action")
        if action is not None:
            # Dependency protection overlay: the row stays listed as installed,
            # and removal is switched off while dependents exist. Homebrew
            # formula blocks stay clickable so the reason can be explained.
            blockers = installed_packages.dependency_blockers(info)
            pending = nix_queue.removal_pending(info)
            homebrew_blocked = bool(
                (
                    installed_packages.homebrew_dependency_details(info) or {}
                ).get("dependents")
            )
            # Homebrew dependency blocks stay clickable so the user can read
            # the reason and the packages that need the formula.
            action.set_sensitive(not blockers or homebrew_blocked)
            self._set_action_mode(action, pending and not blockers)
            if blockers:
                action.set_tooltip_text(
                    installed_packages.dependency_block_tooltip(
                        info, self.parent_window.translations
                    )
                )
            elif pending:
                action.set_tooltip_text(
                    self.parent_window.translations.get(
                        "queue_tooltip_active",
                        "Operations are waiting in the queue",
                    )
                )
            else:
                action.set_tooltip_text(
                    self.parent_window.translations.get(
                        "term_view_remove", "Remove installed components"
                    )
                )
            action.connect("clicked", self._remove, info)

    @staticmethod
    def _set_action_mode(action, queue_mode):
        """Switch one row action between Remove and the queue entry point."""
        queue_mode = bool(queue_mode)
        icon_name = resolve_symbolic_icon(
            "system-run-symbolic" if queue_mode else "edit-delete-symbolic"
        )
        image = action.get_image()
        if not isinstance(image, Gtk.Image):
            image = Gtk.Image()
            action.set_image(image)
        image.set_from_icon_name(icon_name, Gtk.IconSize.BUTTON)
        context = action.get_style_context()
        context.remove_class("suggested-action")
        context.remove_class("destructive-action")
        context.remove_class("queue-remove")
        if queue_mode:
            context.add_class("suggested-action")
        else:
            context.add_class("destructive-action")
            context.add_class("queue-remove")

    def _row_spec(self, info, key):
        icon_value = str(info.get("icon") or "application-x-executable")
        icon_path = ""
        icon_name = icon_value
        if os.path.isabs(icon_value) and os.path.isfile(icon_value):
            # AppStream may use any image format supported by GdkPixbuf,
            # including JXL on current Arch/CachyOS catalogs.
            icon_path = icon_value
            icon_name = "application-x-executable"
        elif "/" not in icon_value and icon_value.lower().endswith((".png", ".svg", ".webp")):
            path = get_icon_path(icon_value)
            if path and os.path.isfile(path):
                icon_path = path
                icon_name = "application-x-executable"

        launch = bool(
            info.get("is_appstream_entry")
            and self.parent_window._can_launch_appstream_app(info)
        )
        queue_action = nix_queue.removal_pending(info)
        return {
            "key": key,
            "name": str(info.get("name", "")),
            "secondary": "",
            "secondary_visible": False,
            "icon_path": icon_path,
            "icon_name": icon_name,
            "status_icon": "",
            "spinner": False,
            "launch": launch,
            "action_kind": 2,
            "destructive_action": not queue_action,
            "action_tooltip": (
                self.parent_window.translations.get(
                    "queue_tooltip_active",
                    "Operations are waiting in the queue",
                )
                if queue_action
                else self.parent_window.translations.get(
                    "term_view_remove", "Remove installed components"
                )
            ),
        }

    def _launch(self, _button, info):
        self.parent_window._launch_appstream_app(info)

    def _remove(self, button, info):
        self.parent_window._on_item_remove_clicked(button, dict(info))
