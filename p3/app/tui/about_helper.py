from pathlib import Path

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult
from textual.css.query import NoMatches
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import (
    Button,
    Checkbox,
    Rule,
    Static,
    TabbedContent,
    TabPane,
)

from app import adult_content, get_app_resource_path
from app.compat import get_system_compat_keys
from app.updater import __version__

from .helper import translations

CURRENT_DIR = Path(__file__).parent
ICONS_DIR = CURRENT_DIR.parent / "icons" / "old"


def load_ansi_art(filename: str) -> Text:
    file_path = ICONS_DIR / filename
    try:
        ansi_content = file_path.read_text(encoding="utf-8")

        ansi_content = ansi_content.replace("\\033", "\033")
        ansi_content = ansi_content.replace("\\x1b", "\x1b")
        ansi_content = ansi_content.replace("\\e", "\x1b")

        cleaned_lines = []
        for line in ansi_content.splitlines():
            cleaned_line = line.lstrip(" '")
            cleaned_lines.append(cleaned_line)

        final_ansi_content = "\n".join(cleaned_lines)

        return Text.from_ansi(final_ansi_content)

    except FileNotFoundError:
        return Text(f"Art not found: {filename}", style="bold red")
    except Exception as e:
        return Text(f"Error downloading the art: {e}", style="bold red")


class AboutWidget(Widget):
    def compose(self) -> ComposeResult:
        self._adult_warning_active = False
        linuxtoys_art = load_ansi_art("linuxtoystui.ansi")
        compat_display = self._get_compat_display_string()

        with Vertical(id="about-container"):
            with TabbedContent(initial="about", id="about-tabs"):
                with TabPane(
                    translations.get("about_tab", "About"),
                    id="about",
                ):
                    with VerticalScroll(classes="about-scroll"):
                        # logo and info
                        yield Static(linuxtoys_art, id="logo_lt")
                        with Vertical(classes="profile-text"):
                            yield Static(
                                "[bold]LinuxToys[/bold]",
                            )
                            yield Static(compat_display)
                            yield Static(
                                translations.get(
                                    "subtitle",
                                    "A collection of tools for Linux in a user-friendly way.",
                                ),
                            )

                        yield Rule()
                        # Autor
                        with Vertical(classes="profile-text"):
                            yield Static(
                                "[bold]Victor 'psygreg' Gregory[/bold]"
                            )
                            yield Static(
                                translations.get(
                                    "project_lead", "Project Lead"
                                )
                            )

                        yield Rule()

                        # contributors grid
                        with Vertical(classes="section-title"):
                            yield Static(
                                f"[bold]{translations.get('contributors_label', 'Contributors')}[/bold]",
                            )
                        yield Vertical(
                            id="contributors-list",
                            classes="contributors-grid",
                        )
                with TabPane(
                    translations.get("license_tab", "License"), id="license"
                ):
                    license_text = self.get_license_text()
                    with VerticalScroll(id="license-scroll"):
                        yield Static(
                            content=license_text, classes="license-text"
                        )
                with TabPane(
                    translations.get("options_tab", "Options"), id="options"
                ):
                    with VerticalScroll(classes="about-scroll"):
                        yield Checkbox(
                            translations.get(
                                "adult_content_toggle",
                                "Enable adult content (18+)",
                            ),
                            id="adult-content-toggle",
                            value=adult_content.is_adult_content_enabled(),
                        )
            with Vertical(id="adult-content-warning"):
                with Vertical(id="adult-content-warning-box"):
                    yield Static(
                        translations.get(
                            "adult_content_confirm_title",
                            "Enable Adult Content?",
                        ),
                        id="adult-content-warning-title",
                    )
                    yield Static(
                        translations.get(
                            "adult_content_confirm_message",
                            "Adult content includes applications intended for "
                            "adults only, which may contain sexually explicit "
                            "material or other mature themes. Only continue if "
                            "you are 18 or older and wish to see this content.",
                        ),
                        id="adult-content-warning-message",
                    )
                    with Horizontal(id="adult-content-warning-buttons"):
                        yield Button(
                            translations.get(
                                "adult_content_confirm_cancel", "Cancel"
                            ),
                            id="adult-warning-cancel",
                        )
                        yield Button(
                            translations.get(
                                "adult_content_confirm_enable",
                                "Enable Adult Content",
                            ),
                            variant="warning",
                            id="adult-warning-enable",
                        )

    @on(Checkbox.Changed, "#adult-content-toggle")
    def on_adult_content_toggle_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id != "adult-content-toggle":
            return
        if event.value == adult_content.is_adult_content_enabled():
            return

        if not event.value:
            adult_content.set_adult_content_enabled(False)
            self._notify_adult_content_preference()
            return

        self._show_adult_content_warning()

    def _notify_adult_content_preference(self) -> None:
        seen: set[int] = set()
        screens = (
            getattr(getattr(self, "app", None), "screen", None),
            getattr(self, "screen", None),
        )
        for screen in screens:
            if screen is None or id(screen) in seen:
                continue
            seen.add(id(screen))
            callback = getattr(
                screen, "on_adult_content_preference_changed", None
            )
            if callable(callback):
                callback()

    def _show_adult_content_warning(self) -> None:
        self._adult_warning_active = True
        self.query_one("#about-tabs").display = False
        self.query_one("#adult-content-warning").display = True
        self._set_panel_title(
            translations.get(
                "adult_content_confirm_title", "Enable Adult Content?"
            )
        )
        self.query_one("#adult-warning-cancel").focus()

    def _hide_adult_content_warning(self) -> None:
        self._adult_warning_active = False
        self.query_one("#adult-content-warning").display = False
        self.query_one("#about-tabs").display = True
        self._set_panel_title(
            translations.get("about_title", "About LinuxToys")
        )

    def _set_panel_title(self, title: str) -> None:
        try:
            self.screen.query_one("#menu-panel").border_title = title
        except NoMatches:
            pass

    def _cancel_adult_content_warning(self) -> None:
        self._hide_adult_content_warning()
        toggle = self.query_one("#adult-content-toggle", Checkbox)
        toggle.value = False
        toggle.focus()

    @on(Button.Pressed, "#adult-warning-cancel")
    def on_adult_warning_cancel_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._cancel_adult_content_warning()

    @on(Button.Pressed, "#adult-warning-enable")
    def on_adult_warning_enable_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        adult_content.set_adult_content_enabled(True)
        self._hide_adult_content_warning()
        self._notify_adult_content_preference()
        self.query_one("#adult-content-toggle", Checkbox).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape" and self._adult_warning_active:
            event.prevent_default()
            event.stop()
            self._cancel_adult_content_warning()

    def on_mount(self) -> None:
        self.query_one("#contributors-list").mount(
            Static("Loading contributors....")
        )
        self._load_contributor_lts()

    def _get_compat_display_string(self) -> str:
        compat_keys = get_system_compat_keys()
        os_keys = [
            "tuxedo",
            "debian",
            "ubuntu",
            "zorin",
            "cachy",
            "arch",
            "fedora",
            "rhel",
            "suse",
            "solus",
            "manjaro",
            "ostree",
            "ublue",
        ]
        primary_os = None
        for key in os_keys:
            if key in compat_keys:
                primary_os = key
                break
        display_parts = [__version__]
        if primary_os:
            display_parts.append(primary_os.capitalize())
        return " | ".join(display_parts)

    @work(exclusive=True, thread=True)
    def _load_contributor_lts(self) -> None:
        import requests
        try:
            response = requests.get(
                "https://api.github.com/repos/psygreg/linuxtoys/contributors",
                timeout=10,
            )
            response.raise_for_status()
            contributors_data = response.json()
            # Filter out 'psygreg' (project lead), 'Script Update Bot', and 'Gitea Actions'
            excluded_users = {
                "psygreg",
                "script update bot",
                "gitea actions",
            }
            filtered_contributors = [
                c
                for c in contributors_data
                if c.get("login", "").lower() not in excluded_users
            ]
            contributors = filtered_contributors[:9]
        except Exception as exc:
            self.app.call_from_thread(self._show_contributors_error, exc)
            return

        self.app.call_from_thread(self._show_contributors, contributors)

    def _show_contributors(self, contributors: list[dict]) -> None:
        container = self.query_one("#contributors-list")
        container.remove_children()
        if not contributors:
            container.mount(Static("Unable to load contributors."))
            return
        for c in contributors:
            container.mount(Static(c.get("login", "?")))

    def _show_contributors_error(self, exc: Exception) -> None:
        container = self.query_one("#contributors-list")
        container.remove_children()
        container.mount(Static(f"Error loading contributors: {exc}"))

    def get_license_text(self) -> str:
        license_path = get_app_resource_path("../LICENSE")
        try:
            with open(license_path, "r", encoding="utf-8") as f:
                return f.read()
        except Exception as e:
            return f"Error loading license. {e}"
