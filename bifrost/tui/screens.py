"""The phase detail: a read-only screen pushed over the app. `esc` pops it.

The card is read in a thread worker with the same read-only connection as the tabs; a failing read
shows its message here and the app stays up.
"""

import contextlib
import sqlite3
from collections.abc import Callable, Sequence
from typing import ClassVar, cast

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, Header, Static
from textual.worker import WorkerCancelled

from bifrost import overview
from bifrost.brain import index as brain_index
from bifrost.errors import BifrostError
from bifrost.tui import activity, load, themes
from bifrost.tui import format as fmt
from bifrost.tui.brain_modal import NewNoteScreen
from bifrost.tui.widgets import Table

PHASE_POLL_SECONDS = 2.0


def _format_phase_notes(notes: Sequence[brain_index.Hit]) -> str:
    lines = ["", f"notes ({len(notes)}):"]
    for hit in notes:
        meta = f"[{hit.kind}]" + (f" {hit.date}" if hit.date else "")
        tags = f" ({', '.join(hit.tags)})" if hit.tags else ""
        lines.append(f"  {meta} {hit.title}{tags}")
        for body_line in hit.body.splitlines():
            if body_line.strip():
                lines.append(f"    {body_line.strip()}")
    return "\n".join(lines)


class PhaseScreen(Screen[str | None]):
    """Dismissed with the phase id when `o` asks for the phase's document; with None on `esc`."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "back"),
        Binding("n", "new_note", "new note"),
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
        on_note_saved: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._project = project
        self._phase_id = phase_id
        self._theme = theme
        self._ascii_only = ascii_only
        self._poll_interval = poll_interval
        self._on_note_saved = on_note_saved
        self._branch = ""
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

    def _host(self) -> App[object]:
        return cast(App[object], self.app)  # pyright: ignore[reportUnknownMemberType]

    def _tick_refresh(self) -> None:
        self.run_worker(self._read_and_post, thread=True, group="detail", exclusive=True)

    def _read_and_post(self) -> None:
        text = self._read()
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._show, text)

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
        self._branch = detail.branch
        base = fmt.detail_text(detail, ascii_only=self._ascii_only)
        wt = activity.phase_worktree(self._project, self._phase_id)
        if wt is not None and (wt.exists or wt.status in ("IN_PROGRESS", "CHANGES_REQUESTED")):
            base += activity.format_worktree_section(wt)
        notes = load.phase_brain_notes(self._project, self._phase_id)
        if notes:
            base += _format_phase_notes(notes)
        return base

    def _show(self, text: str) -> None:
        if text == self._last_text:
            return
        self._last_text = text
        self.query_one("#detail-text", Static).update(Text(text))

    def action_new_note(self) -> None:
        self._host().push_screen(
            NewNoteScreen(self._project.name, phase=self._phase_id, default_kind="note"),
            self._on_new_note,
        )

    def _on_new_note(self, values: dict[str, str] | None) -> None:
        if values is None:
            return
        tags = tuple(t.strip() for t in values["tags"].split(",") if t.strip())
        self.run_worker(
            lambda: self._write_note(values["kind"], values["title"], values["body"], tags),
            thread=True,
            group="phase-note",
            exclusive=True,
            exit_on_error=False,
        )

    def _write_note(self, kind: str, title: str, body: str, tags: tuple[str, ...]) -> None:
        try:
            rel, warning = load.create_brain_note(
                self._project,
                kind=kind,
                title=title,
                body=body,
                tags=tags,
                phase=self._phase_id,
                branch=self._branch,
            )
        except BifrostError as exc:
            with contextlib.suppress(RuntimeError):
                host = self._host()
                host.call_from_thread(host.notify, str(exc), severity="error")
            return
        msg = f"Saved {rel} [{self._phase_id}]" + (f" ({warning})" if warning else "")
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._after_note_saved, msg)

    def _after_note_saved(self, msg: str) -> None:
        self._host().notify(msg)
        self._tick_refresh()
        if self._on_note_saved is not None:
            self._on_note_saved()

    def action_back(self) -> None:
        self.dismiss(None)

    def action_open_doc(self) -> None:
        self.dismiss(self._phase_id)


class AgentScreen(Screen[None]):
    """Read-only view of one agent's review outcomes (authored and reviewed). `esc` pops it."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "back", "back"),
        Binding("r", "refresh_now", "refresh"),
    ]

    def __init__(self, project: overview.Project, agent: str) -> None:
        super().__init__()
        self._project = project
        self._agent = agent
        self._last_text: str | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"agent · {self._agent}", id="agent-detail-title", classes="heading")
        with VerticalScroll(id="agent-detail-scroll"):
            yield Static(Text("loading..."), id="agent-detail-text")
        yield Footer()

    async def on_mount(self) -> None:
        await self._refresh_once()

    def _host(self) -> App[object]:
        return cast(App[object], self.app)  # pyright: ignore[reportUnknownMemberType]

    def action_refresh_now(self) -> None:
        self.run_worker(self._read_and_post, thread=True, group="agent-detail", exclusive=True)

    def _read_and_post(self) -> None:
        text = self._read()
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._show, text)

    async def _refresh_once(self) -> None:
        worker = self.run_worker(self._read, thread=True, group="agent-detail", exclusive=True)
        try:
            text = await worker.wait()
        except WorkerCancelled:
            return
        self._show(text)

    def _read(self) -> str:
        try:
            data = overview.agent_reviews(self._project, self._agent)
        except (BifrostError, sqlite3.Error) as exc:
            return f"error: {exc}"
        return fmt.agent_review_text(data)

    def _show(self, text: str) -> None:
        if text == self._last_text:
            return
        self._last_text = text
        self.query_one("#agent-detail-text", Static).update(Text(text))

    def action_back(self) -> None:
        self.dismiss(None)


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
