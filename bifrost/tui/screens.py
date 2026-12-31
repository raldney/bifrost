"""The phase detail: a read-only screen pushed over the app. `esc` pops it.

The card is read in a thread worker with the same read-only connection as the tabs; a failing read
shows its message here and the app stays up.
"""

import contextlib
import os
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, cast

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Footer, Header, Static
from textual.worker import WorkerCancelled

from bifrost import core, overview
from bifrost.brain import index as brain_index
from bifrost.errors import BifrostError
from bifrost.tui import actions, activity, dialogs, load, themes
from bifrost.tui import format as fmt
from bifrost.tui.brain_modal import NewNoteScreen
from bifrost.tui.dialogs import Field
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
        Binding("S", "start_phase", "start"),
        Binding("R", "reject", "reject"),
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
        on_state_changed: Callable[[], None] | None = None,
        opener: actions.Opener = core.open_db,
    ) -> None:
        super().__init__()
        self._project = project
        self._phase_id = phase_id
        self._theme = theme
        self._ascii_only = ascii_only
        self._poll_interval = poll_interval
        self._on_note_saved = on_note_saved
        self._on_state_changed = on_state_changed
        self._opener = opener
        self._branch = ""
        self._status = ""
        self._ready = False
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
            self._status = ""
            self._ready = False
            return f"error: {exc}"
        self._branch = detail.branch
        self._status = detail.status
        self._ready = detail.status == "ABANDONED" or (
            detail.status == "OPEN" and not detail.blocked_by
        )
        base = fmt.detail_text(detail, ascii_only=self._ascii_only)
        wt = activity.phase_worktree(self._project, self._phase_id)
        if wt is not None and (wt.exists or wt.status in ("IN_PROGRESS", "CHANGES_REQUESTED")):
            base += activity.format_worktree_section(wt)
        notes = load.phase_brain_notes(self._project, self._phase_id)
        if notes:
            base += _format_phase_notes(notes)
        return base

    def _show(self, text: str) -> None:
        if self.is_mounted:
            self.refresh_bindings()
        if text == self._last_text:
            return
        self._last_text = text
        self.query_one("#detail-text", Static).update(Text(text))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "start_phase":
            return self._ready and self._project.repo is not None
        if action == "reject":
            return self._status in core.REJECTABLE_STATUSES
        if action == "open_doc":
            return self._project.repo is not None
        return super().check_action(action, parameters)

    def action_start_phase(self) -> None:
        if not self._ready or self._project.repo is None:
            return
        repo = self._project.repo
        try:
            factory = actions.load_factory(repo)
        except BifrostError as exc:
            self._host().notify(str(exc), severity="error")
            return
        if factory is not None:
            dialog = dialogs.ConfirmScreen(
                title=f"start {self._phase_id} now (factory runner)",
                fields=(),
                describe=lambda _values: actions.start_phase_preview(
                    self._project.db,
                    repo,
                    self._phase_id,
                    f"factory-{self._phase_id}-impl",
                    factory=factory,
                ),
                check=lambda _values: None,
            )

            def on_factory(values: dict[str, str] | None) -> None:
                if values is None:
                    return
                self._host().notify(
                    f"Starting {self._phase_id} in background (factory-{self._phase_id}-impl)",
                    title="bifrost",
                )
                self.run_worker(
                    lambda: self._run_start_factory(repo),
                    thread=True, group=f"phase-start-{self._phase_id}", exit_on_error=False,
                )

            self._host().push_screen(dialog, on_factory)
            return

        default_agent = os.environ.get("BIFROST_AGENT", "").strip() or "owner"
        dialog = dialogs.ConfirmScreen(
            title=f"start {self._phase_id} now",
            fields=(Field("agent", "implementing agent", default_agent),),
            describe=lambda values: actions.start_phase_preview(
                self._project.db, repo, self._phase_id, values["agent"].strip() or default_agent
            ),
            check=lambda values: None if values["agent"].strip() else "agent id is required",
        )

        def on_direct(values: dict[str, str] | None) -> None:
            if values is None:
                return
            agent = values["agent"].strip()
            self.run_worker(
                lambda: self._run_start_direct(repo, agent),
                thread=True, group=f"phase-start-{self._phase_id}", exit_on_error=False,
            )

        self._host().push_screen(dialog, on_direct)

    def _run_start_factory(self, repo: overview.Path) -> None:
        try:
            done = actions.start_phase_factory(
                self._project.db, repo, self._phase_id, opener=self._opener
            )
        except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
            with contextlib.suppress(RuntimeError):
                host = self._host()
                host.call_from_thread(host.notify, str(exc), severity="error")
            return
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._after_rejected, done.message)

    def _run_start_direct(self, repo: overview.Path, agent: str) -> None:
        try:
            done = actions.start_phase(
                self._project.db, repo, agent, self._phase_id, opener=self._opener
            )
        except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
            with contextlib.suppress(RuntimeError):
                host = self._host()
                host.call_from_thread(host.notify, str(exc), severity="error")
            return
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._after_rejected, done.message)

    def action_reject(self) -> None:
        if self._status not in core.REJECTABLE_STATUSES:
            return
        attached = load.phase_brain_notes(self._project, self._phase_id)
        note_dicts = tuple({"kind": h.kind, "title": h.title, "body": h.body} for h in attached)
        label = (
            "extra reason (optional; attached Norn notes will be included)"
            if note_dicts
            else "reason (required; or add a Norn note with `n` first)"
        )

        def describe(values: Mapping[str, str]) -> actions.Preview:
            return actions.reject_preview(
                self._project.db, self._project.repo, self._phase_id,
                values["reason"], notes=note_dicts,
            )  # fmt: skip

        def check(values: Mapping[str, str]) -> str | None:
            if values["reason"].strip() or note_dicts:
                return None
            return "a reason is required (this Norn has no attached notes)"

        dialog = dialogs.ConfirmScreen(
            title=f"reject {self._phase_id} -> back to work queue?",
            fields=(Field("reason", label),),
            describe=describe,
            check=check,
            explicit_y=True,
        )

        def on_confirm(values: dict[str, str] | None) -> None:
            if values is None:
                return
            reason = values["reason"].strip()
            self.run_worker(
                lambda: self._run_reject(reason, note_dicts),
                thread=True, group="phase-reject", exclusive=True, exit_on_error=False,
            )  # fmt: skip

        self._host().push_screen(dialog, on_confirm)

    def _run_reject(self, reason: str, note_dicts: tuple[dict[str, str], ...]) -> None:
        try:
            done = actions.reject(
                self._project.db, self._phase_id, reason, notes=note_dicts, opener=self._opener
            )
        except (BifrostError, sqlite3.Error) as exc:
            with contextlib.suppress(RuntimeError):
                host = self._host()
                host.call_from_thread(host.notify, str(exc), severity="error")
            return
        with contextlib.suppress(RuntimeError):
            self._host().call_from_thread(self._after_rejected, done.message)

    def _after_rejected(self, msg: str) -> None:
        self._host().notify(msg)
        self._tick_refresh()
        if self._on_state_changed is not None:
            self._on_state_changed()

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
