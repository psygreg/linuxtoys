"""Entry point of the LinuxToys TUI.

``LinuxToys`` is the Textual app. It shows ``SplashScreen`` while the
search and category index is built in a background thread, then switches
to ``HomeScreen``, which holds almost all the interface and is composed of
the mixins from the other modules.

Run it as a module, because the imports are relative.

Constants:
    HOMEBREW_WATCH_INTERVAL: Seconds between checks for a change in
        Homebrew availability.
    HOMEBREW_STARTUP_DELAY: Seconds after startup before the first
        Homebrew catalog refresh.
    HOMEBREW_PAGE_SIZE: Items mounted per page in lazy lists. It is used
        by every lazy list (search results, Homebrew, AUR and Other Packages),
        not only by Homebrew.
    RENDER_CHUNK_SIZE: Items mounted per batch while rendering.
    SCROLL_LOAD_MARGIN: Distance from the end of the list, in rows,
        that triggers loading the next page.
"""

import asyncio
import os
from functools import partial

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.theme import Theme
from textual.timer import Timer
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    Link,
    ListItem,
    ListView,
    LoadingIndicator,
    Static,
    Tab,
    Tabs,
)

from app import (
    adult_content,
    appstream_parser,
    homebrew_catalog,
    native_catalog,
    nix_catalog,
    nix_hardware,
    package_sources,
    search_filters,
)
from app.lang_utils import detect_system_language
from app.registry_utils import parse_registry_file
from app.updater import version_gate

from .about_helper import load_ansi_art
from .adult_warning import AdultWarningScreen
from .app_page_translate import (
    load_cached_translation,
    save_cached_translation,
    translate_description_blocks,
)
from .dialog_screen import ReportBugDialog
from .helper import (
    SEARCH_DEBOUNCE_SECONDS,
    get_categories,
    get_category_cache,
    get_specials_root_item,
    homebrew_category_info,
    invalidate_search_caches,
    is_installed_entry,
    is_native_path,
    is_nix_path,
    is_other_packages_path,
    is_search_ready,
    make_widget_id,
    native_category_info,
    nix_category_info,
    search_scripts_fast,
    translations,
    warm_search_and_category_index,
)
from .menu_helper import MenuSelectionMixin
from .my_widgets import (
    FocusableLabel,
    InfoButton,
    Terminal,
)
from .search_filter_screen import FilterChoice, SearchFilterScreen
from .runner_helper import (
    AppstreamRunnerMixin,
    ManifestRunnerMixin,
    ScriptRunnerMixin,
    UpdateRunnerMixin,
)
from .startup_recommendation import StartupRecommendationsMixin
from .theme_store import load_theme, save_theme
from .tui_app_page import AppPageWidget, hide_app_page, show_app_page

HOMEBREW_WATCH_INTERVAL = 3.0
HOMEBREW_STARTUP_DELAY = 15.0
HOMEBREW_PAGE_SIZE = 60
RENDER_CHUNK_SIZE = 100
SCROLL_LOAD_MARGIN = 5


def _menu_items(translations) -> list:
    """The home menu entries — single source for compose() and language refreshes."""
    items = [
        ListItem(
            Label(f"{translations.get('load_manifest', 'Load manifest')}"),
            id="manifest",
        ),
    ]
    if nix_catalog.enabled():
        items.append(
            ListItem(
                Label(
                    translations.get(
                        "import_nix_flake", "Import Nix flake"
                    )
                ),
                id="nix_flake",
            )
        )
        items.append(
            ListItem(
                Label(
                    translations.get(
                        "nix_generations_title", "Nix generations"
                    )
                ),
                id="nix_generations",
            )
        )
    items.extend([
        ListItem(
            Label(
                f"{translations.get('select_language', 'Select language')}"
            ),
            id="language",
        ),
        ListItem(
            Label(f"{translations.get('about', 'About')}"),
            id="about",
        ),
        ListItem(
            Label(f"{translations.get('action_registry')}"),
            id="registry",
        ),
        ListItem(Label("Update LinuxToys"), id="update"),
        ListItem(
            Label(
                f"{translations.get('scripts_resync', 'Scripts resync')}"
            ),
            id="scripts_resync",
        ),
    ])
    return items


def _link_bar_items(translations) -> list:
    """The home link bar — single source for compose() and language refreshes."""
    return [
        Link("Wiki", url="https://linux.toys/documentation.html"),
        Static("│", classes="link-sep"),
        FocusableLabel(
            f"[u]{translations.get('report_label', 'Report Bug')}[/u]",
            id="report-bug",
            classes="report-bug",
        ),
        Static("│", classes="link-sep"),
        Link(
            f"{translations.get('devportal_label', 'Credits')}",
            url="https://dev.linux.toys",
        ),
        Static("│", classes="link-sep"),
        Link(
            f"{translations.get('support_footer', 'Support this project')}",
            url="https://ko-fi.com/psygreg",
        ),
    ]


class HomeScreen(
    MenuSelectionMixin,
    ScriptRunnerMixin,
    AppstreamRunnerMixin,
    UpdateRunnerMixin,
    ManifestRunnerMixin,
    StartupRecommendationsMixin,
    Screen,
):
    """main screen for linuxtoys TUI"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._nav_stack: list[tuple[str, str]] = []
        self._render_lock = asyncio.Lock()
        self._render_generation = 0
        self._homebrew_refresh_running = False
        self._homebrew_awaiting_refresh = False
        self._homebrew_source_fingerprint = None
        self._nix_refresh_running = False
        self._nix_awaiting_refresh = False
        self._nix_search_timer = None
        self._nix_top_kind = "package"
        self._nix_startup_refresh_started = False
        self._nix_startup_refresh_finished = False
        self._lazy_items = None
        self._lazy_loaded = 0
        self._registry_data = None
        self._skills_search_timer = None
        self._homebrew_search_timer = None
        self._aur_search_timer = None
        self._other_packages_search_timer = None
        self._native_search_timer = None
        self._skills_prev_display: dict[str, bool] = {}
        self._skills_prev_placeholder = ""
        self._skills_prev_panel_title = ""
        self._search_filters = search_filters.empty_filters()

    CSS_PATH = "style.tcss"
    _search_timer: asyncio.TimerHandle | None = None
    _SKILLS_HIDDEN = ("#logo_lt", "#home-menu", "#terminal-conteiner")

    BINDINGS = [
        Binding("q", "app.quit", "Exit"),
        Binding("tab", "app.focus_next", "Next"),
        Binding("shift+tab", "app.focus_previous", "Previous"),
        Binding("h", "reset_to_home", "Home"),
        Binding("escape", "go_back", "Go Back"),
        Binding("f1", "noop", "🔴 Uninstall   🟡 New", key_display=" "),
    ]

    def action_noop(self) -> None:
        """Empty action for purely informational captions in the footer."""

    def compose(self) -> ComposeResult:
        linuxtoys_art = load_ansi_art("linuxtoystui.ansi")
        yield Header(id="lt-header")

        with Horizontal(id="body-home"):
            with Vertical(id="left-column-home"):
                with Horizontal(id="search-row"):
                    yield Input(
                        placeholder=translations.get(
                            "search_placeholder", "Search features"
                        ),
                        id="search-input",
                    )
                    yield Button(
                        "▾",
                        id="search-filter-button",
                        tooltip=translations.get(
                            "search_filter_title", "Filter search results"
                        ),
                    )
                yield Tabs(
                    Tab(translations.get("nix_tab_packages", "Packages"), id="packages"),
                    Tab(translations.get("nix_tab_services", "Services"), id="services"),
                    *(
                        [Tab(translations.get("nix_tab_hardware", "Hardware"), id="hardware")]
                        if nix_hardware.enabled()
                        else []
                    ),
                    id="nix-top-tabs",
                )
                with VerticalScroll(id="left-panel-home"):
                    registry_data = parse_registry_file()
                    for item in self._home_items():
                        yield self._make_info_button(item, registry_data)
            with VerticalScroll(id="menu-panel"):
                yield Static(linuxtoys_art, id="logo_lt")
                yield ListView(*_menu_items(translations), id="home-menu")
                with Vertical(id="terminal-conteiner"):
                    yield Terminal(id="terminal")

        with Horizontal(classes="home-links"):
            yield from _link_bar_items(translations)

        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#terminal-conteiner").display = False
        self.query_one("#nix-top-tabs").display = False
        self.query_one("#left-panel-home").border_title = "LinuxToys"
        self.query_one("#menu-panel").border_title = "Menu"
        self._sync_search_filter_button()
        self._warm_search_filter_options()
        self._homebrew_source_fingerprint = (
            homebrew_catalog.availability_fingerprint()
        )
        self.set_interval(HOMEBREW_WATCH_INTERVAL, self._check_homebrew_source)
        self.set_timer(HOMEBREW_STARTUP_DELAY, self._request_homebrew_refresh)
        self.watch(
            self.query_one("#left-panel-home", VerticalScroll),
            "scroll_y",
            self._on_items_scroll,
        )

        left_panel = self.query_one("#left-panel-home", VerticalScroll)
        first_button = left_panel.query(InfoButton).first()
        if first_button is not None:
            first_button.focus()

        self.call_after_refresh(self.check_startup_recommendations)

        # Warm the outdated-version gate cache early so script runs later in
        # the session have data ready; checks only ever read the cache.
        self.run_worker(
            version_gate.refresh,
            thread=True,
            exclusive=False,
            group="version-gate-refresh",
        )

    @property
    def _is_app_page_showing(self) -> bool:
        return bool(self.query(AppPageWidget))

    def _sync_nix_top_tabs(self) -> bool:
        """Show the Packages/Services tabs only inside the Nix category."""
        tabs = self.query_one("#nix-top-tabs", Tabs)
        active = self._nix_view_active()
        tabs.display = active
        if active:
            wanted = (
                "services"
                if self._nix_top_kind == "service"
                else "hardware"
                if self._nix_top_kind == "hardware"
                else "packages"
            )
            if tabs.active != wanted:
                tabs.active = wanted
        return active

    def _finish_startup_nix_refresh(self, _success: bool = False) -> None:
        self._nix_startup_refresh_finished = True
        if self._nix_view_active():
            self._load_nix_items()

    @on(Tabs.TabActivated)
    def _on_nix_top_tab_activated(self, event: Tabs.TabActivated) -> None:
        if event.tabs.id != "nix-top-tabs" or not self._nix_view_active():
            return
        self._nix_top_kind = (
            "service"
            if event.tab.id == "services"
            else "hardware"
            if event.tab.id == "hardware"
            else "package"
        )
        query = self.query_one("#search-input", Input).value.strip()
        if query:
            self._schedule_nix_search(query)
        else:
            self._load_nix_items()

    @property
    def is_skills_seeker_showing(self) -> bool:
        return bool(self.query("SkillsSeekerView"))

    async def _open_skills_seeker(self) -> None:
        from .skills_view_tui import SkillsSeekerView

        if self.is_skills_seeker_showing:
            return

        panel = self.query_one("#menu-panel")
        self._skills_prev_panel_title = panel.border_title
        panel.border_title = "Skills Seeker"

        self._skills_prev_display = {
            sel: self.query_one(sel).display for sel in self._SKILLS_HIDDEN
        }
        for sel in self._SKILLS_HIDDEN:
            self.query_one(sel).display = False

        search = self.query_one("#search-input", Input)
        self._skills_prev_placeholder = search.placeholder
        search.placeholder = translations.get(
            "skills_search_placeholder", "Search skills"
        )
        with search.prevent(Input.Changed):
            search.value = ""

        await self.query_one("#menu-panel").mount(SkillsSeekerView())
        self._sync_search_filter_button()

    async def _close_skills_seeker(self) -> None:
        if self._skills_search_timer:
            self._skills_search_timer.stop()
            self._skills_search_timer = None
        await self.query("SkillsSeekerView").remove()
        self.query_one(
            "#menu-panel"
        ).border_title = self._skills_prev_panel_title

        for sel, was_displayed in self._skills_prev_display.items():
            self.query_one(sel).display = was_displayed

        search = self.query_one("#search-input", Input)
        search.placeholder = self._skills_prev_placeholder
        with search.prevent(Input.Changed):
            search.value = ""
        self._sync_search_filter_button()

    def _make_info_button(self, item: dict, registry_data) -> InfoButton:
        return InfoButton(
            adult_content.rich_display_name(item["name"], item),
            item["description"],
            item["path"],
            item["is_script"],
            is_new=item.get("is_new", False),
            is_installed=is_installed_entry(item, registry_data),
            is_repo_entry=item.get("is_repo_entry", False),
            is_appstream_entry=item.get("is_appstream_entry", False),
            has_app_page=item.get("has_app_page", False),
            info=item,
            id=make_widget_id(item["path"]),
        )

    async def _render_items(self, items, *, lazy: bool = False) -> None:
        """Replace the items panel with new items.

        Only the latest request renders. A call that was superseded while
        waiting for the lock returns at once, and one in progress stops at
        its next chunk. The loading state is cleared and the registry is
        read again. Items are mounted in batches of ``RENDER_CHUNK_SIZE``.

        Args:
            items: Item dicts to show.
            lazy: True to mount only the first ``HOMEBREW_PAGE_SIZE``
                items and load the rest on scroll.
        """
        self._render_generation += 1
        generation = self._render_generation
        self._sync_nix_top_tabs()
        self._sync_search_filter_button()

        async with self._render_lock:
            if generation != self._render_generation:
                return

            self._set_items_loading(False)
            self._lazy_items = items if lazy else None
            self._lazy_loaded = 0
            left_panel = self.query_one("#left-panel-home", VerticalScroll)
            await left_panel.remove_children()
            self._registry_data = parse_registry_file()

            total = len(items)
            first = min(total, HOMEBREW_PAGE_SIZE) if lazy else total
            await self._mount_range(items, 0, first, generation)

    async def _mount_range(
        self, items, start: int, stop: int, generation: int
    ) -> None:
        """Mount ``items[start:stop]`` in batches.

        Must run with ``_render_lock`` held. Stops as soon as
        ``generation`` is no longer current, and updates ``_lazy_loaded``
        after each batch.
        """
        left_panel = self.query_one("#left-panel-home", VerticalScroll)
        for lo in range(start, stop, RENDER_CHUNK_SIZE):
            if generation != self._render_generation:
                return
            hi = min(lo + RENDER_CHUNK_SIZE, stop)
            buttons = [
                self._make_info_button(item, self._registry_data)
                for item in items[lo:hi]
            ]
            await left_panel.mount_all(buttons)
            self._lazy_loaded = hi

    def _on_items_scroll(self, scroll_y: float) -> None:
        """Load the next page when the list is scrolled near its end.

        Only lazy lists are paged. The load runs in an exclusive worker
        of the ``items-page`` group, and an error in it does not close
        the app.
        """
        if self._lazy_items is None or self._lazy_loaded >= len(
            self._lazy_items
        ):
            return
        panel = self.query_one("#left-panel-home", VerticalScroll)
        if scroll_y >= panel.max_scroll_y - SCROLL_LOAD_MARGIN:
            self.run_worker(
                self._load_next_page(),
                exclusive=True,
                group="items-page",
                exit_on_error=False,
            )

    async def _load_next_page(self) -> None:
        generation = self._render_generation
        async with self._render_lock:
            items = self._lazy_items
            if items is None or generation != self._render_generation:
                return
            start = self._lazy_loaded
            stop = min(len(items), start + HOMEBREW_PAGE_SIZE)
            if start >= stop:
                return
            await self._mount_range(items, start, stop, generation)

    def _set_items_loading(self, loading: bool) -> None:
        self.query_one("#left-panel-home", VerticalScroll).loading = loading

    async def _show_items_message(self, text: str) -> None:
        """Empty the items panel and show a persistent message."""
        await self._render_items([])
        await self.query_one("#left-panel-home", VerticalScroll).mount(
            Static(text)
        )

    @on(FocusableLabel.Pressed, "#report-bug")
    def handle_report_bug(self) -> None:
        self.app.push_screen(ReportBugDialog())

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button
        if not isinstance(button, InfoButton):
            return
        if self._is_about_showing:
            self._toggle_about_panel(force_hide=True)
            logo = self.query_one("#logo_lt")
            menu = self.query_one("#home-menu")
            menu_panel = self.query_one("#menu-panel")
            logo.display = True
            menu.display = True
            menu_panel.border_title = "Menu"
            self._is_about_showing = False

        if self.is_skills_seeker_showing:
            await self.action_go_back()

        script_path = button.path
        script_name = str(button.label)
        if (
            script_path.endswith("skills-seeker.sh")
            or script_name == "Skills Seeker"
        ):
            self.query_one("#logo_lt").display = False
            self.query_one("#home-menu").display = False
            await self._open_skills_seeker()
            return

        if button.info.get("is_aur_entry") or (
            button.is_repo_entry and button.has_app_page
        ):
            info = button.info
            if info is None:
                self.notify(
                    f"app_page: sem info | label={button.label!r}",
                    severity="warning",
                )
                return
            # Nix category rows come from the standalone Nix snapshot. Keep the
            # merged app's other sources available while selecting Nix here.
            info = appstream_parser.nix_entry_with_source_options(info)
            info = appstream_parser.native_entry_with_source_options(info)
            await show_app_page(
                self,
                info,
                translations=translations,
                featured=None,
                installed=button.is_installed,
            )
            return

        if button.is_script and self._is_app_page_showing:
            await hide_app_page(self)
        await self.handle_desc_button(button)

    async def on_app_page_widget_back_requested(
        self, message: AppPageWidget.BackRequested
    ) -> None:
        """Go back when the app page asks to leave (same as Escape)."""
        await self.action_go_back()

    def on_app_page_widget_url_requested(
        self, message: AppPageWidget.UrlRequested
    ) -> None:
        """Open the requested URL in the default browser."""
        self.app.open_url(message.url)

    def on_app_page_widget_translate_requested(
        self, message: AppPageWidget.TranslateRequested
    ) -> None:
        """Translate the page description in a thread worker.

        The worker is exclusive in the ``translate`` group. The target
        language comes from ``detect_system_language``, and
        ``message.target_language`` is not used.
        """
        page = self.query_one(AppPageWidget)
        self.run_worker(
            partial(self._translate_description, page, message.blocks),
            thread=True,
            exclusive=True,
            group="translate",
        )

    def _translate_description(self, page: AppPageWidget, blocks) -> None:
        """Translate a description and deliver it to the page.
        BLOCKING: thread worker (network).
        """
        target = (
            detect_system_language().split("-")[0].split("_")[0].casefold()
        )
        try:
            translated = load_cached_translation(
                page.script_info, blocks, target
            )
            if translated is None:
                translated = translate_description_blocks(blocks, target)
                save_cached_translation(
                    page.script_info, blocks, target, translated
                )
        except Exception:
            translated = None

        def deliver() -> None:
            if page.is_attached:
                page.set_translated_blocks(translated)

        self.app.call_from_thread(deliver)

    @on(AppPageWidget.InstallRequested)
    async def _on_app_page_install_requested(
        self, message: AppPageWidget.InstallRequested
    ) -> None:
        """Start the install requested by the app page."""
        if type(message) is not AppPageWidget.InstallRequested:
            return
        entry = message.script_info
        if str(entry.get("path", "")).startswith("aur://"):
            await self.run_appstream_aur_install(entry)
        else:
            self.run_appstream_install(message.script_info)

    @on(AppPageWidget.UninstallRequested)
    def _on_app_page_uninstall_requested(
        self, message: AppPageWidget.UninstallRequested
    ) -> None:
        """Start the removal requested by the app page."""
        self.run_appstream_uninstall(message.script_info)

    def _search_filter_scope(self) -> str:
        if self.is_skills_seeker_showing or self._is_app_page_showing:
            return search_filters.SCOPE_NONE
        if self._other_packages_view_active():
            return search_filters.SCOPE_OTHER
        if self._native_view_active():
            return search_filters.SCOPE_NATIVE
        if self._homebrew_view_active():
            return search_filters.SCOPE_HOMEBREW
        if self._nix_view_active():
            return search_filters.SCOPE_NIX
        if self._aur_view_active():
            return search_filters.SCOPE_AUR
        return search_filters.SCOPE_STANDARD

    def _adult_search_mode_active(self) -> bool:
        """Whether search runs inside an adult-only category."""
        if self.is_skills_seeker_showing or self._is_app_page_showing:
            return False
        nav_stack = getattr(self, "_nav_stack", None)
        if not nav_stack:
            return False
        current = nav_stack[-1]
        path = (
            current[0]
            if isinstance(current, (tuple, list)) and current
            else current
        )
        return adult_content.is_adult_category_key(path)

    def _active_search_filters(self) -> dict[str, str]:
        filters = search_filters.filters_for_scope(
            self._search_filters, self._search_filter_scope()
        )
        if self._adult_search_mode_active():
            current = self._nav_stack[-1]
            path = (
                current[0]
                if isinstance(current, (tuple, list)) and current
                else current
            )
            relative = adult_content.relative_category_key(path)
            if not relative:
                normalized = str(path or "").replace("\\", "/").casefold()
                relative = (
                    "media/adult"
                    if "media/adult" in normalized
                    else "game/adult"
                )
            filters["category"] = relative
        return filters

    def _reset_search_filters(self) -> None:
        """Forget the active filter set when leaving the search view."""
        self._search_filters = search_filters.empty_filters()
        self._sync_search_filter_button()

    def _sync_search_filter_button(self) -> None:
        try:
            button = self.query_one("#search-filter-button", Button)
            query = self.query_one("#search-input", Input).value.strip()
        except Exception:
            return
        allowed = search_filters.availability(self._search_filter_scope())
        visible = bool(query) and any(allowed.values())
        button.display = visible
        button.disabled = not visible
        button.tooltip = (
            translations.get("search_filter_title", "Filter search results")
            if visible
            else translations.get(
                "search_filter_unavailable", "Filters are unavailable here"
            )
        )

    def _warm_search_filter_options(self) -> None:
        """Prepare the filter inventory ahead of the first dropdown open."""
        category_cache = get_category_cache()
        translations_snapshot = translations

        def worker() -> None:
            try:
                search_filters.available_category_options(
                    category_cache, translations_snapshot
                )
            except Exception:
                pass
            try:
                search_filters.available_source_options(translations_snapshot)
            except Exception:
                pass

        self.run_worker(
            worker,
            thread=True,
            exclusive=False,
            group="search-filter-warmup",
        )

    def _open_search_filter_screen(self) -> None:
        scope = self._search_filter_scope()
        allowed = search_filters.availability(scope)
        if not any(allowed.values()):
            return
        category_options = []
        source_options = []
        if allowed.get("category"):
            try:
                category_options = search_filters.available_category_options(
                    get_category_cache(), translations
                )
            except Exception:
                category_options = []
        if allowed.get("source"):
            try:
                source_options = search_filters.available_source_options(
                    translations
                )
            except Exception:
                source_options = []
        self.app.push_screen(
            SearchFilterScreen(
                translations,
                self._search_filters,
                allowed,
                category_options,
                source_options,
            ),
            callback=self._on_search_filter_choice,
        )

    def _on_search_filter_choice(self, choice: FilterChoice | None) -> None:
        if choice is None:
            return
        self._search_filters[choice.group] = choice.value
        self._sync_search_filter_button()
        self._rerun_active_search()

    def _rerun_active_search(self) -> None:
        query = self.query_one("#search-input", Input).value.strip()
        if not query:
            return
        if self._other_packages_view_active():
            self._schedule_other_packages_search(query)
        elif self._native_view_active():
            self._schedule_native_search(query)
        elif self._homebrew_view_active():
            self._schedule_homebrew_search(query)
        elif self._nix_view_active():
            self._schedule_nix_search(query)
        elif self._aur_view_active():
            self._schedule_aur_search(query)
        else:
            if self._search_timer:
                self._search_timer.cancel()
            filters = self._active_search_filters()
            self.run_worker(
                lambda: self._execute_search_worker(query, filters),
                thread=True,
                exclusive=True,
                name="search_filter",
            )

    @on(Button.Pressed, "#search-filter-button")
    def _on_search_filter_button(self, _event: Button.Pressed) -> None:
        self._open_search_filter_screen()

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "search-input":
            return

        query = event.value.strip()
        self._sync_search_filter_button()

        if self.is_skills_seeker_showing:
            self._schedule_skills_search(query)
            return

        if self._other_packages_view_active():
            self._schedule_other_packages_search(query)
            return

        if self._native_view_active():
            self._schedule_native_search(query)
            return

        if self._homebrew_view_active():
            if not self._homebrew_awaiting_refresh:
                self._schedule_homebrew_search(query)
            return

        if self._nix_view_active():
            if not self._nix_awaiting_refresh:
                self._schedule_nix_search(query)
            return

        if self._aur_view_active():
            self._schedule_aur_search(query)
            return

        if self._search_timer:
            self._search_timer.cancel()
        if not query:
            await self.action_reset_to_home()
            return

        filters = self._active_search_filters()
        loop = asyncio.get_running_loop()
        self._search_timer = loop.call_later(
            SEARCH_DEBOUNCE_SECONDS,
            lambda: self.run_worker(
                lambda: self._execute_search_worker(query, filters),
                thread=True,
                exclusive=True,
                name="search_filter",
            ),
        )

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input" and self.is_skills_seeker_showing:
            for view in self.query("SkillsSeekerView"):
                view.focus_results()

    def _schedule_skills_search(self, query: str) -> None:
        """Run a skills search after the shared debounce without new input.

        Each skills search is a network call, so it must never run once per
        keystroke.
        """
        if self._skills_search_timer:
            self._skills_search_timer.stop()
        self._skills_search_timer = self.set_timer(
            SEARCH_DEBOUNCE_SECONDS, partial(self._run_skills_search, query)
        )

    def _run_skills_search(self, query: str) -> None:
        for view in self.query("SkillsSeekerView"):
            view.do_search(query)

    @on(AppPageWidget.ExtensionInstallRequested)
    def _on_app_page_extension_install_requested(
        self, message: AppPageWidget.ExtensionInstallRequested
    ) -> None:
        """Install the extension requested by the app page."""
        self.run_appstream_extension(message.info, remove=False)

    @on(AppPageWidget.ExtensionRemoveRequested)
    def _on_app_page_extension_remove_requested(
        self, message: AppPageWidget.ExtensionRemoveRequested
    ) -> None:
        """Remove the extension requested by the app page.

        ``message.record_id`` is not used.
        """
        self.run_appstream_extension(message.info, remove=True)

    @on(AppPageWidget.ExtensionCancelRequested)
    def _on_app_page_extension_cancel_requested(
        self, message: AppPageWidget.ExtensionCancelRequested
    ) -> None:
        """Cancel a queued Nix extension operation."""
        self.cancel_appstream_extension(message.record_id)

    @on(AppPageWidget.ServiceOptionsSaveRequested)
    def _on_app_page_service_options_save_requested(
        self, message: AppPageWidget.ServiceOptionsSaveRequested
    ) -> None:
        """Save the Services tab options and run the declarative apply."""
        self.save_nix_service_options(message.info, message.values)

    @on(AppPageWidget.HardwareOptionsSaveRequested)
    def _on_app_page_hardware_options_save_requested(
        self, message: AppPageWidget.HardwareOptionsSaveRequested
    ) -> None:
        """Save the Hardware tab options and run the declarative apply."""
        self.save_nix_hardware_options(message.info, message.values)

    def _execute_search_worker(
        self, query: str, filters: dict[str, str] | None = None
    ) -> None:
        # If cache is still warming on first keystroke, this ensures it finishes
        if not is_search_ready():
            warm_search_and_category_index(translations)

        items = search_scripts_fast(query, filters=filters)
        self.app.call_from_thread(self._render_search_results, items, query)

    async def _render_search_results(
        self, items: list[dict], query: str
    ) -> None:
        # Guard against out-of-order race conditions when typing quickly
        if self.query_one("#search-input", Input).value.strip() != query:
            return
        await self._render_items(items, lazy=True)

    def _home_items(self) -> list[dict]:
        """Top-level items: Specials button first, then the cached categories."""
        category_snapshot = [
            get_specials_root_item(translations),
            *get_categories(translations),
        ]
        if homebrew_catalog.enabled():
            category_snapshot.append(homebrew_category_info())
        if nix_catalog.enabled():
            category_snapshot.append(nix_category_info())
        if native_catalog.enabled():
            category_snapshot.append(native_category_info())
        return package_sources.group_package_source_categories(
            category_snapshot, translations
        )

    async def action_go_back(self) -> None:
        if self._is_app_page_showing:
            await hide_app_page(self)
            return

        if self.is_skills_seeker_showing:
            await self._close_skills_seeker()
            self.query_one("#logo_lt").display = True
            self.query_one("#home-menu").display = True
            return

        if self._is_about_showing:
            self._toggle_about_panel(force_hide=True)
            logo = self.query_one("#logo_lt")
            menu = self.query_one("#home-menu")
            menu_panel = self.query_one("#menu-panel")
            logo.display = True
            menu.display = True
            menu_panel.border_title = "Menu"
            self._is_about_showing = False

        if not self._nav_stack:
            return
        self._nav_stack.pop()
        if self._nav_stack:
            current_path, _ = self._nav_stack[-1]
            if is_other_packages_path(current_path):
                self._update_breadcrumb()
                await self._render_items([])
                self._set_items_loading(True)
                self._load_other_packages_items()
                return
            if is_native_path(current_path):
                self._update_breadcrumb()
                await self._render_items([])
                self._set_items_loading(True)
                self._load_native_items()
                return
            await self._render_items(self._items_for_path(current_path))
        else:
            await self.action_reset_to_home()
            return
        self._update_breadcrumb()

    async def action_reset_to_home(self) -> None:
        if self.is_skills_seeker_showing:
            await self.action_go_back()
        self.query_one("#search-input", Input).value = ""
        self._reset_search_filters()
        self._nav_stack.clear()
        await self._render_items(self._home_items())
        self._update_breadcrumb()

    def on_adult_content_preference_changed(self) -> None:
        """Refresh cards after the adult-content preference changes."""
        if not self.is_mounted:
            return
        enabled = adult_content.is_adult_content_enabled()
        if not enabled:
            for screen in list(reversed(self.app.screen_stack)):
                if isinstance(screen, AdultWarningScreen):
                    screen.dismiss(False)
        nav_stack = getattr(self, "_nav_stack", None)
        nav_path = None
        if nav_stack:
            current = nav_stack[-1]
            nav_path = (
                current[0]
                if isinstance(current, (tuple, list)) and current
                else current
            )
        adult_page = any(
            adult_content.is_adult_app(getattr(page, "script_info", None))
            for page in self.query(AppPageWidget)
        )
        adult_nav = bool(nav_path) and adult_content.is_adult_category_key(nav_path)
        if not enabled and (adult_page or adult_nav):
            async def _leave_adult_content() -> None:
                await hide_app_page(self)
                await self.action_reset_to_home()

            self.run_worker(_leave_adult_content())
            return
        if self._adult_search_mode_active() and not enabled:
            self.run_worker(self.action_reset_to_home())
            return
        if nav_stack:
            current = nav_stack[-1]
            path = (
                current[0]
                if isinstance(current, (tuple, list)) and current
                else current
            )
            self.run_worker(self._render_items(self._items_for_path(path)))
        else:
            self.run_worker(self._render_items(self._home_items()))

    async def _refresh_fixed_ui_labels(self) -> None:
        """Rebuild the translated fixed texts.

        Redraws the search placeholder, the home menu and the link bar
        with the current translations, so a language change applies
        without restarting. Texts fixed at import time, such as the key
        bindings, are not refreshed.
        """
        self.query_one("#search-input", Input).placeholder = translations.get(
            "search_placeholder", "Search features"
        )
        self._sync_search_filter_button()
        menu = self.query_one("#home-menu", ListView)
        await menu.remove_children()
        await menu.mount(*_menu_items(translations))

        links_container = self.query_one(".home-links", Horizontal)
        await links_container.remove_children()
        await links_container.mount(*_link_bar_items(translations))


class SplashScreen(Screen):
    """Minimal screen shown while the search cache is built.

    Shows a loading indicator and the translated "loading" text.
    """

    DEFAULT_CSS = """
    SplashScreen { align: center middle; }
    SplashScreen > Vertical { width: auto; height: auto; align: center middle; }
    SplashScreen LoadingIndicator { width: 24; height: 3; }
    SplashScreen Label { width: 100%; content-align: center middle; color: $text-muted; }
    """

    def compose(self):
        with Vertical():
            yield LoadingIndicator()
            yield Label(translations.get("loading", "Loading..."))


class LinuxToys(App):
    """Textual app of the LinuxToys TUI.

    Shows ``SplashScreen``, builds the search and category index in a
    background thread and then switches to ``HomeScreen``.
    """

    CSS_PATH = "style.tcss"
    TITLE = "LinuxToys"
    _theme_save_timer: Timer | None = None

    def on_mount(self) -> None:
        """Restore the saved theme, show the splash and start the boot."""
        saved = load_theme()
        if saved in self.available_themes:
            self.theme = saved
        self.theme_changed_signal.subscribe(self, self._on_theme_changed)
        self.push_screen(SplashScreen())
        self._boot()

    def _on_theme_changed(self, _theme: Theme) -> None:
        """Save the theme shortly after it changes.

        The command palette previews a theme on every highlighted row, so
        the save is debounced (0.5 s) to write only the final choice.
        """
        if self._theme_save_timer is not None:
            self._theme_save_timer.stop()
        self._theme_save_timer = self.set_timer(0.5, self._save_theme)

    def _save_theme(self) -> None:
        """Write the current theme name to disk."""
        save_theme(self.theme)

    @work(thread=True, exclusive=True, group="boot")
    def _boot(self) -> None:
        """Build the search and category index.

        BLOCKING: thread worker. A failure is logged and does not stop
        the app: without the cache, search is slower. It always goes on
        to ``_show_home``, and then kicks off the background scripts
        synchronization and the AppStream catalog build.
        """
        try:
            warm_search_and_category_index(translations)
        except Exception as e:  # noqa: BLE001
            self.log.error(f"warm index failed: {e}")
        self.call_from_thread(self._show_home)
        self._sync_scripts_after_boot()
        self._start_appstream_after_boot()

    @work(thread=True, exclusive=True, group="boot-sync")
    def _sync_scripts_after_boot(self) -> None:
        """Synchronize the scripts tree after the TUI is running.

        BLOCKING: thread worker. Mirrors the GUI launch sequence: startup
        never waits for network or git, so the launch picked the best
        immediately available tree and the interval-based synchronization
        runs here. When it brings a new tree, the caches are invalidated,
        the index is re-warmed and an untouched home list is refreshed.
        """
        from app import git_scripts_manager, parser

        try:
            result = git_scripts_manager.synchronize_scripts()
            if not result.get("success") or not result.get("changed"):
                return

            new_root = os.path.abspath(result.get("path") or "")
            if not new_root or not os.path.isdir(new_root):
                return

            parser.set_scripts_dir(new_root)
            os.environ["CACHE_DIR"] = new_root

            invalidate_search_caches()
            try:
                warm_search_and_category_index(translations)
            except Exception as e:  # noqa: BLE001
                self.log.error(f"index re-warm failed: {e}")
        except Exception as e:  # noqa: BLE001
            self.log.error(f"background scripts sync failed: {e}")
            return
        self.call_from_thread(self._refresh_home_after_sync)

    @work(thread=True, exclusive=True, group="appstream-cache")
    def _start_appstream_after_boot(self) -> None:
        """Refresh the AppStream catalog on a background worker.

        Mirrors the GUI launch sequence: the catalog build never blocks
        the first screen. A first launch publishes the starter catalog from
        the host's native package source (native AppStream, Flatpak, or the
        Nixpkgs snapshot on NixOS) so app pages become usable quickly, and
        the full enrichment then runs here, still off the UI thread. A slow
        or failed build only means fewer catalog entries; nothing else waits
        on it.
        """
        from app import appstream_cache

        try:
            initial_build = not appstream_cache.CATALOG_PATH.is_file()
            result = appstream_cache.refresh_cache(starter=initial_build)
            if not result.get("success"):
                self.log.error(
                    "appstream cache build failed: "
                    f"{result.get('error', 'unknown error')}"
                )
                return
            if initial_build and result.get("starter"):
                appstream_cache.refresh_cache(force=True)
        except Exception as e:  # noqa: BLE001
            self.log.error(f"appstream cache refresh failed: {e}")
        finally:
            try:
                if native_catalog.supported():
                    native_changed = bool(
                        native_catalog.load_or_refresh().get("changed")
                    )
                    if native_changed:
                        self.call_from_thread(self._refresh_home_after_sync)
            except Exception as e:  # noqa: BLE001
                self.log.error(f"native package catalog refresh failed: {e}")
            # Nix package/service/extension discovery is independent from the
            # AppStream starter. Refresh it in its own daemon thread so a slow
            # nixpkgs evaluation never delays the first usable catalog.
            try:
                self._nix_startup_refresh_started = True
                if not nix_catalog.enabled():
                    self._nix_startup_refresh_finished = True
                else:
                    nix_catalog.refresh_all_async(
                        callback=lambda success: self.call_from_thread(
                            self._finish_startup_nix_refresh, success
                        )
                    )
            except Exception as e:  # noqa: BLE001
                self._nix_startup_refresh_finished = True
                self.log.error(f"nix catalog refresh failed: {e}")

    def _refresh_home_after_sync(self) -> None:
        """Re-render the home list after a boot sync changed the scripts tree.

        Runs on the UI thread. Navigation, search results and app pages keep
        the tree they were built from; only an untouched home list is
        refreshed.
        """
        try:
            screen = self.screen
            if not isinstance(screen, HomeScreen):
                return
            if screen._nav_stack or screen._is_app_page_showing:
                return
            if screen.query_one("#search-input", Input).value.strip():
                return
            screen.run_worker(screen._render_items(screen._home_items()))
        except Exception as e:  # noqa: BLE001
            self.log.error(f"home refresh after sync failed: {e}")

    def _show_home(self) -> None:
        self.switch_screen(HomeScreen())


def main() -> int:
    """Run the TUI and return the process exit code."""
    LinuxToys().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
