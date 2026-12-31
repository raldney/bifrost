"""The phase detail: a read-only screen pushed over the app. `esc` pops it.

The card is read in a thread worker with the same read-only connection as the tabs; a failing read
shows its message here and the app stays up.
"""

import contextlib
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
from bifrost.tui import activity, themes
from bifrost.tui import format as fmt
from bifrost.tui.widgets import Table

PHASE_POLL_SECONDS = 2.0


class PhaseScreen(Screen[str | None]):
    """Dismissed with the phase id when `o` asks for the phase's document; with None on `esc`."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "back"),
        Binding("o", "open_doc", "document"),
        Binding("r", "refresh_now", "refresh"),
    ]

    def __init__(
        self,
        project: overview.Project,
        phase_id: str,
        *,
        theme: str,
        ascii_only: bool,
        poll_interval: float = PHASE_POLL_SECONDS,
    ) -> None:
        super().__init__()
        self._project = project
        self._phase_id = phase_id
        self._theme = theme
        self._ascii_only = ascii_only
        self._poll_interval = poll_interval
        self._last_text: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("", id="detail-title", classes="heading")
        with VerticalScroll(id="detail-scroll"):
            yield Static(Text("loading..."), id="detail-text")
        yield Footer()

    async def on_mount(self) -> None:
        self.relabel(self._theme)
        await self._refresh_once()
        if self._poll_interval > 0:
            self.set_interval(self._poll_interval, self._tick_refresh)

    def _tick_refresh(self) -> None:
        self.run_worker(self._read_and_post, thread=True, group="detail", exclusive=True)

    def _read_and_post(self) -> None:
        text = self._read()
        with contextlib.suppress(RuntimeError):
            self.app.call_from_thread(self._show, text)

    async def _refresh_once(self) -> None:
        worker = self.run_worker(self._read, thread=True, group="detail", exclusive=True)
        try:
            text = await worker.wait()
        except WorkerCancelled:
            return  # the screen was closed before the read finished
        self._show(text)

    def action_refresh_now(self) -> None:
        self._tick_refresh()

    def relabel(self, theme: str) -> None:
        self._theme = theme
        self.query_one("#detail-title", Static).update(Text(themes.label(theme, "detail")))

    def _read(self) -> str:
        try:
            detail = overview.phase_detail(self._project, self._phase_id)
        except (BifrostError, sqlite3.Error) as exc:
            return f"error: {exc}"
        base = fmt.detail_text(detail, ascii_only=self._ascii_only)
        wt = activity.phase_worktree(self._project, self._phase_id)
        if wt is not None and (wt.exists or wt.status in ("IN_PROGRESS", "CHANGES_REQUESTED")):
            return base + activity.format_worktree_section(wt)
        return base

    def _show(self, text: str) -> None:
        if text == self._last_text:
            return
        self._last_text = text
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
