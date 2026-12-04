"""Dropdown-style search filter tree for the Textual interface."""

from __future__ import annotations

from dataclasses import dataclass

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Static, Tree

from app import search_filters


@dataclass(frozen=True)
class FilterChoice:
    group: str
    value: str


class SearchFilterScreen(ModalScreen[FilterChoice | None]):
    """Modal tree shown from the search bar's down-arrow button."""

    BINDINGS = [Binding("escape", "cancel", "Close")]

    def __init__(
        self,
        translations: dict,
        filters: dict[str, str],
        availability: dict[str, bool],
        category_options: list[dict],
        source_options: list[dict],
    ) -> None:
        super().__init__()
        self.translations = translations
        self.filters = dict(filters)
        self.availability = dict(availability)
        self.category_options = list(category_options)
        self.source_options = list(source_options)

    def _t(self, key: str, default: str) -> str:
        return str(self.translations.get(key, default))

    def compose(self) -> ComposeResult:
        with Vertical(id="search-filter-panel"):
            yield Static(
                self._t("search_filter_title", "Filter search results"),
                id="search-filter-title",
            )
            yield Tree("", id="search-filter-tree")

    def on_mount(self) -> None:
        tree = self.query_one("#search-filter-tree", Tree)
        tree.show_root = False
        tree.root.expand()
        self._populate_tree(tree)
        tree.focus()

    def _group_label(self, group: str) -> str:
        return self._t(
            f"search_filter_{group}",
            {
                "category": "Category",
                "source": "Source",
                "installation": "Installation",
            }.get(group, group.title()),
        )

    def _choice_label(self, label: str, group: str, value: str) -> Text:
        active = self.filters.get(group, "") == value
        text = Text("✓ " if active else "  ")
        text.append(label, style="bold" if active else "")
        return text

    def _add_choice(
        self, parent, label: str, group: str, value: str
    ) -> None:
        parent.add(
            self._choice_label(label, group, value),
            data=FilterChoice(group, value),
        )

    def _populate_tree(self, tree: Tree) -> None:
        for group in ("category", "source", "installation"):
            available = self.availability.get(group, False)
            group_node = tree.root.add(
                Text(
                    self._group_label(group)
                    + (
                        ""
                        if available
                        else f" ({self._t('search_filter_locked', 'locked')})"
                    ),
                    style="" if available else "dim",
                ),
                expand=False,
                allow_expand=available,
            )
            if not available:
                continue
            if group == "category":
                self._populate_categories(group_node)
            elif group == "source":
                self._add_choice(
                    group_node,
                    self._t("search_filter_all_sources", "All sources"),
                    group,
                    "",
                )
                for option in self.source_options:
                    self._add_choice(
                        group_node,
                        str(option.get("label") or option.get("key") or ""),
                        group,
                        str(option.get("key") or ""),
                    )
            else:
                self._add_choice(
                    group_node,
                    self._t(
                        "search_filter_all_installation",
                        "Any installation state",
                    ),
                    group,
                    "",
                )
                self._add_choice(
                    group_node,
                    self._t("search_filter_installed", "Installed"),
                    group,
                    search_filters.INSTALLATION_INSTALLED,
                )
                self._add_choice(
                    group_node,
                    self._t("search_filter_available", "Available"),
                    group,
                    search_filters.INSTALLATION_AVAILABLE,
                )

    def _populate_categories(self, group_node) -> None:
        self._add_choice(
            group_node,
            self._t("search_filter_all_categories", "All categories"),
            "category",
            "",
        )
        for node in self.category_options:
            children = node.get("children") or ()
            if not children:
                self._add_choice(
                    group_node,
                    str(node.get("label") or node.get("key") or ""),
                    "category",
                    str(node.get("key") or ""),
                )
                continue
            top = group_node.add(
                Text(str(node.get("label") or node.get("key") or "")),
                expand=False,
            )
            self._add_choice(
                top,
                self._t("search_filter_all_in", "All in {name}").format(
                    name=str(node.get("label") or node.get("key") or "")
                ),
                "category",
                str(node.get("key") or ""),
            )
            for child in children:
                self._add_choice(
                    top,
                    str(child.get("label") or child.get("key") or ""),
                    "category",
                    str(child.get("key") or ""),
                )

    @on(Tree.NodeSelected, "#search-filter-tree")
    def _on_node_selected(self, event: Tree.NodeSelected) -> None:
        choice = event.node.data
        if isinstance(choice, FilterChoice):
            event.stop()
            self.dismiss(choice)

    def action_cancel(self) -> None:
        self.dismiss(None)
