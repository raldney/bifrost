"""The phase detail: a read-only screen pushed over the app. `esc` pops it.

The card is read in a thread worker with the same read-only connection as the tabs; a failing read
shows its message here and the app stays up.
"""

import sqlite3
from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Header, Static
from textual.worker import WorkerCancelled

from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import format as fmt
from bifrost.tui import themes


class PhaseScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "back", "back")]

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
        self.dismiss()
