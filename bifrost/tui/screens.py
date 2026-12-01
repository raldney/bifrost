"""The phase detail: a read-only screen pushed over the app. `esc` pops it.

The card is read in a thread worker with the same read-only connection as the tabs; a failing read
shows its message here and the app stays up.
"""

import sqlite3
from collections.abc import Sequence
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, Header, Static
from textual.worker import WorkerCancelled

from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import format as fmt
from bifrost.tui import themes
from bifrost.tui.widgets import Table


class PhaseScreen(Screen[str | None]):
    """Dismissed with the phase id when `o` asks for the phase's document; with None on `esc`."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "back"),
        Binding("o", "open_doc", "document"),
    ]

    def __init__(
        self, project: overview.Project, phase_id: str, *, theme: str, ascii_only: bool
    ) -> None:
        super().__init__()
        self._project = project
        self._phase_id = phase_id
        self._theme = theme
        self._ascii_only = ascii_only

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="detail-title", classes="heading")
        with VerticalScroll(id="detail-scroll"):
            yield Static(Text("loading..."), id="detail-text")
        yield Footer()

    async def on_mount(self) -> None:
        self.relabel(self._theme)
        worker = self.run_worker(self._read, thread=True, group="detail", exclusive=True)
        try:
            text = await worker.wait()
        except WorkerCancelled:
            return  # the screen was closed before the read finished
        self._show(text)

    def relabel(self, theme: str) -> None:
        self._theme = theme
        self.query_one("#detail-title", Static).update(Text(themes.label(theme, "detail")))

    def _read(self) -> str:
        try:
            detail = overview.phase_detail(self._project, self._phase_id)
        except (BifrostError, sqlite3.Error) as exc:
            return f"error: {exc}"
        return fmt.detail_text(detail, ascii_only=self._ascii_only)

    def _show(self, text: str) -> None:
        self.query_one("#detail-text", Static).update(Text(text))

    def action_back(self) -> None:
        self.dismiss(None)

    def action_open_doc(self) -> None:
        self.dismiss(self._phase_id)


class HelpScreen(ModalScreen[None]):
    """The `?` screen: one row per key, from the app's own bindings (see `BifrostApp.help_rows`),
    so it cannot drift from what the keys do. `?` or `esc` closes it."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "close"),
        Binding("question_mark", "close", "close", show=False),
    ]
    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
    }

    #help-dialog {
        width: 76;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        padding: 1 2;
        border: round $primary;
        background: $surface;
    }

    #help-table {
        height: auto;
        max-height: 20;
    }
    """

    def __init__(self, title: str, rows: Sequence[tuple[str, str, str]]) -> None:
        super().__init__()
        self._title = title
        self._rows = tuple(rows)

    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            yield Static(self._title, classes="heading")
            table = Table(id="help-table", cursor_type="row")
            table.add_columns("KEY", "ACTION", "TABS")
            for key, action, tabs in self._rows:
                table.add_row(Text(key), Text(action), Text(tabs))
            yield table
            yield Static("esc or ? closes this screen", classes="state")

    def action_close(self) -> None:
        self.dismiss(None)
