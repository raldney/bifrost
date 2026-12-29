"""The writes: claim, grant, ack, merge, abandon and plan sync. One at a time, each in a thread
worker with its own connection; the shown data is read again afterwards."""

import os
import queue
import sqlite3
from collections.abc import Callable, Mapping

from rich.text import Text
from textual.widgets import RichLog

from bifrost import config as config_module
from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import actions, dialogs, load
from bifrost.tui.actions import Done
from bifrost.tui.base import NO_SELECTION, WRITE_TAB
from bifrost.tui.dialogs import Field
from bifrost.tui.live import LiveMixin

_CLAIM_TABS = frozenset({"queue", "reviews"})
_ACK_TABS = frozenset({"reviews"})
_GRANT_TABS = frozenset({"queue"})
_ANSWER_POLL_S = 0.25  # how often a worker waiting for the owner checks that the app still runs


class WritesMixin(LiveMixin):
    def _on_its_tab(self, action: str) -> bool:
        """True when the write key belongs to the active tab; otherwise it says where it works."""
        tab_id = WRITE_TAB[action]
        if tab_id is None or self._active_tab() == tab_id:
            return True
        self._refuse(f"{action} works on the {tab_id} tab")
        return False

    def _writable(self, action: str, *, needs_repo: bool) -> overview.Project | None:
        if not self._on_its_tab(action):
            return None
        if self._writing:
            self._refuse(actions.BUSY)
            return None
        project = self.selected
        if project is None:
            self._refuse(NO_SELECTION)
            return None
        reason = actions.blocker(project, needs_repo=needs_repo)
        if reason is not None:
            self._refuse(reason)
            return None
        return project

    def _ask(
        self, dialog: dialogs.ConfirmScreen, on_confirm: Callable[[dict[str, str]], None]
    ) -> None:
        def answered(values: dict[str, str] | None) -> None:
            if values is not None:  # cancelled: nothing is written
                on_confirm(values)

        self.push_screen(dialog, callback=answered)

    def action_claim(self) -> None:
        project = self._writable("claim", needs_repo=False)
        if project is None:
            return
        cells = self._cursor_cells("#pending-table")
        if cells is None:
            self._refuse(actions.NO_REVIEW)
            return
        review, phase = int(cells[0]), cells[1]

        def describe(values: Mapping[str, str]) -> actions.Preview:
            return actions.claim_preview(
                project.db, project.repo, review, phase, values["agent"].strip()
            )

        def check(values: Mapping[str, str]) -> str | None:
            return None if values["agent"].strip() else "the reviewing agent is required"

        identity = os.environ.get("BIFROST_AGENT", "")

        dialog = dialogs.ConfirmScreen(
            title=f"claim review {review}",
            fields=(Field("agent", "reviewing agent (--agent)", identity),),
            describe=describe,
            check=check,
        )  # fmt: skip

        def run(values: dict[str, str]) -> None:
            agent = values["agent"].strip()
            self._start_write(
                "claim",
                lambda: actions.claim(
                    project.db, agent, review, repo=project.repo, opener=self._opener
                ),
                _CLAIM_TABS,
            )

        self._ask(dialog, run)

    def action_grant(self) -> None:
        project = self._writable("grant", needs_repo=True)
        if project is None or project.repo is None:
            return
        repo = project.repo
        phase = self._phase_under_cursor(actions.NO_PHASE)
        if phase is None:
            return

        def describe(values: Mapping[str, str]) -> actions.Preview:
            return actions.grant_form_preview(project.db, repo, phase, values["n"])

        def check(values: Mapping[str, str]) -> str | None:
            return actions.count_error(values["n"])

        dialog = dialogs.ConfirmScreen(
            title=f"grant returns on {phase}",
            fields=(Field("n", "returns to allow (--n)", "1"),),
            describe=describe,
            check=check,
        )

        def run(values: dict[str, str]) -> None:
            n = actions.parse_count(values["n"])
            self._start_write(
                "grant",
                lambda: actions.grant(project.db, repo, phase, n, opener=self._opener),
                _GRANT_TABS,
            )

        self._ask(dialog, run)

    def action_ack(self) -> None:
        project = self._writable("ack", needs_repo=False)
        if project is None:
            return
        cells = self._cursor_cells("#verdicts-table")
        if cells is None:
            self._refuse(actions.NO_VERDICT)
            return
        review, author = int(cells[0]), cells[3]
        dialog = dialogs.ConfirmScreen(
            title=f"acknowledge the verdict on review {review}",
            fields=(),
            describe=lambda _values: actions.ack_preview(project.db, author, review),
            check=lambda _values: None,
        )
        self._ask(
            dialog,
            lambda _values: self._start_write(
                "ack",
                lambda: actions.ack(project.db, author, review, opener=self._opener),
                _ACK_TABS,
            ),
        )

    def action_pr_sync(self) -> None:
        """Runs `bifrost pr sync` on the selected project and reloads all tabs."""
        project = self._writable("pr_sync", needs_repo=True)
        if project is None or project.repo is None:
            return
        repo = project.repo
        self._start_write(
            "pr sync",
            lambda: actions.pr_sync(project.db, repo, opener=self._opener),
            load.ALL_TABS,
        )

    def action_merge(self) -> None:
        """Merges the selected phase after the owner's yes (the modal, shown by the worker at the
        point of the CLI's confirmation). Offered on the queue only."""
        project = self._writable("merge", needs_repo=True)
        if project is None or project.repo is None:
            return
        phase = self._phase_under_cursor(actions.NO_PHASE_TO_MERGE)
        if phase is None:
            return
        status = self._queue_status(phase)
        if status != "APPROVED":
            self._refuse(actions.not_approved(phase, status))
            return
        repo = project.repo
        self._open_log(f"merge {phase}")
        self._start_write(
            "merge",
            lambda: actions.merge(
                project.db,
                repo,
                phase,
                ask=self._ask_owner,
                opener=self._opener,
                log=self._log_from_worker,
            ),
            load.ALL_TABS,
            pane=True,
        )

    def action_abandon(self) -> None:
        project = self._writable("abandon", needs_repo=False)
        if project is None:
            return
        phase = self._phase_under_cursor(actions.NO_PHASE_TO_MERGE)
        if phase is None:
            return

        def describe(values: Mapping[str, str]) -> actions.Preview:
            return actions.abandon_preview(project.db, project.repo, phase, values["reason"])

        def check(values: Mapping[str, str]) -> str | None:
            return None if values["reason"].strip() else "the reason is required"

        dialog = dialogs.ConfirmScreen(
            title=f"abandon phase {phase}? (no review, no merge)",
            fields=(Field("reason", "reason (--reason, required)"),),
            describe=describe,
            check=check,
            explicit_y=True,
        )

        def run(values: dict[str, str]) -> None:
            reason = values["reason"].strip()
            self._open_log(f"abandon {phase}")
            self._start_write(
                "abandon",
                lambda: actions.abandon(project.db, phase, reason, opener=self._opener),
                load.ALL_TABS,
                pane=True,
            )

        self._ask(dialog, run)

    def _ask_owner(self, question: str, preview: actions.Preview) -> bool:
        """The owner's answer, asked from a worker thread: the modal opens on the UI loop and the
        worker waits for `y` (True) or a cancel (False). If the app stops meanwhile: False."""
        answer: queue.SimpleQueue[bool] = queue.SimpleQueue()
        self._post(self._present_owner, question, preview, answer)
        while True:
            try:
                return answer.get(timeout=_ANSWER_POLL_S)
            except queue.Empty:
                if not self.is_running:
                    return False

    def _present_owner(
        self, question: str, preview: actions.Preview, answer: queue.SimpleQueue[bool]
    ) -> None:
        if preview.typed:  # a critical phase: its id must be typed exactly before `y` counts
            typed = preview.typed

            def check_typed(values: Mapping[str, str]) -> str | None:
                if values["typed"].strip() == typed:
                    return None
                return f"type {typed} exactly to confirm the merge"

            dialog = dialogs.ConfirmScreen(
                title=question,
                fields=(Field("typed", f"type the phase id ({typed}) to confirm"),),
                describe=lambda _values: preview,
                check=check_typed,
                explicit_y=True,
            )
        else:
            dialog = dialogs.ConfirmScreen(
                title=question,
                fields=(),
                describe=lambda _values: preview,
                check=lambda _values: None,
                explicit_y=True,
            )
        self.push_screen(dialog, callback=lambda values: answer.put(values is not None))

    def _open_log(self, header: str) -> None:
        log = self.query_one("#action-log", RichLog)
        log.clear()
        log.display = True
        log.write(Text(header))

    def _log_line(self, text: str) -> None:
        self.query_one("#action-log", RichLog).write(Text(text))

    def _log_from_worker(self, text: str) -> None:
        self._post(self._log_line, text)

    def action_plan_sync(self) -> None:
        project = self._writable("plan_sync", needs_repo=True)
        if project is None or project.repo is None:
            return
        repo = project.repo
        try:
            default_units = actions.default_units_dir(repo, config_module.load(repo))
        except BifrostError as exc:
            self._refuse(str(exc))
            return

        def describe(values: Mapping[str, str]) -> actions.Preview:
            units = actions.units_path(repo, values["units"])
            return actions.plan_sync_preview(project.db, repo, units, values["base"].strip())

        dialog = dialogs.ConfirmScreen(
            title="sync the queue with the plan",
            fields=(
                Field(
                    "units", "units folder (relative to the repository, or absolute)", default_units
                ),
                Field("base", "integration branch", "main"),
            ),
            describe=describe,
            check=lambda values: actions.sync_error(repo, values["units"], values["base"]),
        )

        def run(values: dict[str, str]) -> None:
            units = actions.units_path(repo, values["units"])
            base = values["base"].strip()
            self._start_write(
                "plan sync",
                lambda: actions.plan_sync(project.db, repo, units, base, opener=self._opener),
                load.ALL_TABS,
            )

        self._ask(dialog, run)

    def _start_write(
        self,
        label: str,
        operation: Callable[[], Done],
        tabs: frozenset[str],
        *,
        pane: bool = False,
    ) -> None:
        """One write at a time, in a thread worker with its own connection (`operation`). `pane`
        shows the steps and the result in the output pane (the critical actions)."""
        self._writing = True
        generation = self._generation
        self._write_ctx = (label, generation, tabs, pane)
        self.run_worker(
            lambda: self._write(label, operation, generation, tabs, pane),
            thread=True,
            group="write",
            exit_on_error=False,
        )

    def _write_failed(self, message: str) -> None:
        if self._write_ctx is None:
            return
        label, generation, tabs, pane = self._write_ctx
        if pane:
            self._log_line(f"failed: {message}")
        self._finish_write(label, generation, tabs, None, message)

    def _write(
        self,
        label: str,
        operation: Callable[[], Done],
        generation: int,
        tabs: frozenset[str],
        pane: bool,
    ) -> None:
        try:
            done = operation()
        except BifrostError as exc:
            message = str(exc)
            tag = "" if exc.code in message else f" [{exc.code}]"
            if pane:
                self._post(self._log_line, f"failed{tag}: {message}")
            self._post(self._finish_write, label, generation, tabs, None, message)
            return
        except sqlite3.Error as exc:
            if pane:
                self._post(self._log_line, f"failed: {exc}")
            self._post(self._finish_write, label, generation, tabs, None, str(exc))
            return
        if pane:
            self._post(self._log_line, f"done: {done.message}")
        self._post(self._finish_write, label, generation, tabs, done, None)

    def _finish_write(
        self,
        label: str,
        generation: int,
        tabs: frozenset[str],
        done: Done | None,
        error: str | None,
    ) -> None:
        self._writing = False
        self._write_ctx = None
        if done is None:
            self.notify(f"{label} failed: {error}", title="bifrost", severity="error", timeout=10)
        else:
            self._clear_refusal()
            self.notify(done.message, title="bifrost", severity="information")
        # Shown data is reloaded even after a failure: a partial write must not look unchanged.
        if generation == self._generation:
            self._reload(tabs)

    def _reload(self, tabs: frozenset[str]) -> None:
        """The reload after a write: the tabs it touched, read again with the same reads as the
        poll. A reload that is overtaken by a newer one is dropped."""
        project = self.selected
        if project is None:
            return
        self._reload_seq += 1
        seq, generation = self._reload_seq, self._generation
        self.run_worker(
            lambda: self._read_affected(project, generation, seq, tabs),
            thread=True, group="reload", exit_on_error=False,
        )  # fmt: skip

    def _read_affected(
        self, project: overview.Project, generation: int, seq: int, tabs: frozenset[str]
    ) -> None:
        data = load.load_tabs(project, now=self._clock(), tabs=tabs)
        self._post(self._show_affected, generation, seq, data, tabs)

    def _show_affected(
        self, generation: int, seq: int, data: load.TabData, tabs: frozenset[str]
    ) -> None:
        if generation != self._generation or seq != self._reload_seq:
            return
        self._data = load.merge(self._data, data, tabs)
        self._render_tabs(tabs)
