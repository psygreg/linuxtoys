"""Full-screen warning shown before opening an adult-only category."""

from __future__ import annotations

from collections.abc import Mapping

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, Static


class AdultWarningScreen(Screen[bool]):
    """Interstitial that gates entry to an adult-only category.

    Dismisses with True when the user chooses Continue, and with False on
    Go Back or Escape. ``info`` is the metadata of the category being
    opened, kept for the caller that acknowledges the warning.
    """

    BINDINGS = [Binding("escape", "go_back", "Go Back")]

    DEFAULT_CSS = """
    AdultWarningScreen {
        align: center middle;
        background: $surface;
    }

    AdultWarningScreen > #adult-content-warning-screen {
        width: 70;
        max-width: 90%;
        height: auto;
        padding: 1 2;
        border: round $warning;
        align: center middle;
    }

    AdultWarningScreen Static {
        width: 1fr;
        height: auto;
    }

    AdultWarningScreen #adult-content-warning-title {
        text-style: bold;
        content-align: center middle;
    }

    AdultWarningScreen #adult-content-warning-message {
        margin: 1 0;
    }

    AdultWarningScreen #adult-content-warning-buttons {
        height: auto;
        align: center middle;
    }

    AdultWarningScreen Button {
        margin: 0 1;
    }
    """

    def __init__(
        self,
        info: Mapping | None = None,
        translations: Mapping | None = None,
    ) -> None:
        super().__init__()
        self.info = info
        self.translations = translations or {}

    def compose(self) -> ComposeResult:
        with Vertical(id="adult-content-warning-screen"):
            yield Static(
                self.translations.get(
                    "adult_content_warning_title", "Adult Content Warning"
                ),
                id="adult-content-warning-title",
            )
            yield Static(
                self.translations.get(
                    "adult_content_warning_message",
                    "The following category contains applications intended "
                    "for adults only (18+). It may include sexually explicit "
                    "material or other mature content. Viewer discretion is "
                    "advised.",
                ),
                id="adult-content-warning-message",
            )
            with Horizontal(id="adult-content-warning-buttons"):
                yield Button(
                    self.translations.get(
                        "adult_content_warning_back", "Go Back"
                    ),
                    id="adult-warning-back",
                )
                yield Button(
                    self.translations.get(
                        "adult_content_warning_continue", "Continue"
                    ),
                    variant="primary",
                    id="adult-warning-continue",
                )

    def on_mount(self) -> None:
        self.query_one("#adult-warning-continue", Button).focus()

    @on(Button.Pressed, "#adult-warning-back")
    def _on_back_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(False)

    @on(Button.Pressed, "#adult-warning-continue")
    def _on_continue_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(True)

    def action_go_back(self) -> None:
        self.dismiss(False)
