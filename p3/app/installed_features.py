"""GTK view listing features that LinuxToys can currently remove."""

import os

from . import fuzzy_search, get_icon_path, gui_rs, installed_packages, nix_catalog, nix_queue, parser, registry_utils
from .gtk_common import Gtk, resolve_symbolic_icon
from .revert_helper import _get_executed_script_names


def _searchable_fields(info):
    """Return ``(text, weight)`` pairs for direct and fuzzy installed search."""
    fields = []

    def add(value, weight):
        if isinstance(value, (list, tuple, set)):
            for item in value:
                add(item, weight)
            return
        if value is not None and str(value).strip():
            fields.append((str(value), weight))

    add(info.get("name"), 100)
    add(info.get("description"), 30)
    add(info.get("repo"), 50)
    add(info.get("developer"), 55)
    add(info.get("registry_name"), 90)
    add(info.get("nix_name"), 90)
    add(info.get("nix_flake_reference"), 80)
    add(info.get("appstream_id"), 80)
    add(info.get("appstream_source"), 40)
    add(info.get("appstream_canonical_name"), 90)
    add(info.get("appstream_launchable"), 70)
    add(info.get("package-name"), 85)
    add(info.get("nix_scopes"), 40)
    add(info.get("nix_categories"), 40)
    add(info.get("keywords"), 60)
    add(info.get("appstream_categories"), 40)
    return fields


def _searchable_text(info):
    """Return the case-folded text used by the view-local direct filter."""
    return " ".join(text for text, _weight in _searchable_fields(info)).casefold()


def _matches_search_query(info, tokens):
    """Match every whitespace-separated token against an installed entry."""
    haystack = _searchable_text(info)
    return all(token in haystack for token in tokens)


def _fuzzy_search_entries(keyed_entries, query):
    """Rank installed entries with the typo-tolerant fallback."""
    prepared = fuzzy_search.FuzzyQuery(query)
    if not prepared.eligible:
        return []
    scored = []
    for key, info in keyed_entries:
        score = prepared.score(_searchable_fields(info))
        if score > 0:
            scored.append((score, key, info))
    scored.sort(
        key=lambda item: (
            -item[0],
            str(item[2].get("name", "")).casefold(),
        )
    )
    return [(key, info) for _score, key, info in scored]


class InstalledFeaturesView(Gtk.ScrolledWindow):
    def __init__(self, parent):
        super().__init__()
        self.parent_window = parent
        self._filter_query = ""
        self._keyed_entries = []
        self._row_states = {}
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
            self._row_states = {}
            gui_rs.reconcile_list_rows(self.content, state="loading")
            self.show_all()
            return

        get_removable = getattr(cache, "get_removable_scripts", None)
        if callable(get_removable):
            installed = get_removable()
        else:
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
        local_packages = registry_utils.get_local_package_entries()
        if local_packages:
            get_registry_names = getattr(cache, "get_registry_names", None)
            if callable(get_registry_names):
                known_registry_names = get_registry_names()
            else:
                known_registry_names = {
                    str(item.get("registry_name") or item.get("name") or "").strip()
                    for item in cache.get_all_scripts()
                }
                known_registry_names.discard("")
        else:
            known_registry_names = ()
        for registry_name in local_packages:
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
        keyed_entries = []
        seen_keys = set()
        for info in installed:
            key = self._stable_key(info)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            keyed_entries.append((key, info))
        self._keyed_entries = keyed_entries
        self._row_states = {}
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
            if not keyed:
                keyed = _fuzzy_search_entries(
                    self._keyed_entries, self._filter_query
                )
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
            self._bind_row(rows[key], info, key)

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

    def _state_for(self, info, key):
        """Return the per-row derived removal state, computing it only once.

        Dependency checks, Homebrew graph walks, queue snapshots and launch
        eligibility are all independent of search filtering; rebuilding them
        on every render made typing in the installed search field sluggish.
        """
        state = self._row_states.get(key)
        if state is not None:
            return state

        translations = self.parent_window.translations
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

        homebrew = installed_packages.homebrew_dependency_details(info)
        blockers = installed_packages.dependency_blockers(
            info, homebrew_details=homebrew
        )
        pending = nix_queue.removal_pending(info)
        homebrew_blocked = bool((homebrew or {}).get("dependents"))
        queue_tooltip = translations.get(
            "queue_tooltip_active",
            "Operations are waiting in the queue",
        )
        remove_tooltip = translations.get(
            "term_view_remove", "Remove installed components"
        )
        if blockers:
            if homebrew_blocked:
                tooltip = translations.get(
                    "homebrew_dependency_block_button_tooltip",
                    "Removal blocked: other installed Homebrew packages depend on this one",
                )
            else:
                tooltip = translations.get(
                    "dependency_block_button_tooltip",
                    "Removal blocked: installed software still depends on this feature",
                )
        elif pending:
            tooltip = queue_tooltip
        else:
            tooltip = remove_tooltip

        state = {
            "icon_path": icon_path,
            "icon_name": icon_name,
            "launch": bool(
                info.get("is_appstream_entry")
                and self.parent_window._can_launch_appstream_app(info)
            ),
            "pending": pending,
            "sensitive": not blockers or homebrew_blocked,
            "queue_mode": pending and not blockers,
            "tooltip": tooltip,
            "spec_tooltip": queue_tooltip if pending else remove_tooltip,
        }
        self._row_states[key] = state
        return state

    def _bind_row(self, row, info, key):
        state = self._state_for(info, key)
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
            action.set_sensitive(state["sensitive"])
            self._set_action_mode(action, state["queue_mode"])
            action.set_tooltip_text(state["tooltip"])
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
        state = self._state_for(info, key)
        return {
            "key": key,
            "name": str(info.get("name", "")),
            "secondary": "",
            "secondary_visible": False,
            "icon_path": state["icon_path"],
            "icon_name": state["icon_name"],
            "status_icon": "",
            "spinner": False,
            "launch": state["launch"],
            "action_kind": 2,
            "destructive_action": not state["pending"],
            "action_tooltip": state["spec_tooltip"],
            "embedded": True,
        }

    def _launch(self, _button, info):
        self.parent_window._launch_appstream_app(info)

    def _remove(self, button, info):
        self.parent_window._on_item_remove_clicked(button, dict(info))
