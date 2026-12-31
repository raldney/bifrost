"""The Live tab: real-time worktree diffs/commits for active phases and live log tails."""

from __future__ import annotations

from rich.text import Text
from textual import on
from textual.widgets import DataTable, RichLog, Static, TabbedContent

from bifrost import overview
from bifrost.tui import activity, themes
from bifrost.tui.base import LOADING
from bifrost.tui.tables import TablesMixin

_SOURCES = ("auto", "server", "runner", "both")


class LiveTabMixin(TablesMixin):
    def _live_active(self) -> bool:
        return self._active_tab() == "live"

    def action_open_live(self) -> None:
        """`l`: jump directly to the Live tab."""
        self.query_one(TabbedContent).active = "live"
        self._render_live()
        self._load_live()
        self._table("#live-wt-table").focus()

    def _reset_live(self) -> None:
        self._live_snapshot = None
        self._live_loading = False
        self._live_log_signature = None
        self._live_selected_phase = None
        self._table("#live-wt-table").clear()
        self.query_one("#live-state", Static).update("")
        self.query_one("#live-wt-detail", Static).update("")
        self.query_one("#live-log-heading", Static).update("LIVE LOG")
        self.query_one("#live-log-view", RichLog).clear()
        if self._live_active() and self.selected is not None:
            self._load_live()

    def _cycle_live_source(self) -> None:
        idx = _SOURCES.index(self._live_source) if self._live_source in _SOURCES else 0
        self._live_source = _SOURCES[(idx + 1) % len(_SOURCES)]
        self._live_log_signature = None
        self._render_live_logs()

    def _load_live(self, *, quiet: bool = False) -> None:
        project = self.selected
        if project is None or self._live_loading:
            return
        self._live_loading = True
        if not quiet and self._live_snapshot is None:
            self.query_one("#live-state", Static).update(LOADING)
        generation = self._generation
        self.run_worker(
            lambda: self._read_live(project, generation),
            thread=True,
            exclusive=True,
            group="live",
            exit_on_error=False,
        )

    def _read_live(self, project: overview.Project, generation: int) -> None:
        snap = activity.read_live(project)
        self._post(self._show_live, generation, snap)

    def _show_live(self, generation: int, snap: activity.LiveSnapshot) -> None:
        if generation != self._generation:
            return
        self._live_loading = False
        self._live_snapshot = snap
        self._render_live()

    def _render_live(self) -> None:
        snap = self._live_snapshot
        state = self.query_one("#live-state", Static)
        table = self._table("#live-wt-table")
        if snap is None:
            state.update(LOADING if self._live_loading else "")
            return
        wt_count = len(snap.worktrees)
        dirty_total = sum(wt.dirty_count for wt in snap.worktrees)
        state.update(
            f"active worktrees: {wt_count} · uncommitted files: {dirty_total} · "
            f"log: {self._live_source} (v: switch log · r: refresh · enter: phase)"
        )
        with self._cursor_kept(table):
            table.clear()
            for wt in snap.worktrees:
                status_text = Text(
                    themes.status_cell(
                        themes.phase_status_key(wt.status),
                        wide=self._wide,
                        ascii_only=self._appearance.ascii_only,
                    )
                )
                commits_col = str(len(wt.commits)) if wt.exists else "-"
                dirty_col = str(wt.dirty_count) if wt.exists else "-"
                stat_col = wt.error or (wt.summary_stat if wt.exists else "no worktree")
                table.add_row(
                    Text(wt.phase_id),
                    Text(wt.agent or "-"),
                    status_text,
                    Text(commits_col),
                    Text(dirty_col),
                    Text(stat_col),
                    key=wt.phase_id,
                )
        selected = self._current_live_phase(snap)
        self._render_live_wt_detail(selected)
        self._render_live_logs()

    def _current_live_phase(self, snap: activity.LiveSnapshot) -> activity.WorktreeActivity | None:
        if not snap.worktrees:
            return None
        if self._live_selected_phase is not None:
            for wt in snap.worktrees:
                if wt.phase_id == self._live_selected_phase:
                    return wt
        return snap.worktrees[0]

    def _render_live_wt_detail(self, wt: activity.WorktreeActivity | None) -> None:
        widget = self.query_one("#live-wt-detail", Static)
        if wt is None:
            widget.update("no active phases with worktrees right now")
            return
        section = activity.format_worktree_section(wt).lstrip("\n")
        widget.update(Text(f"{wt.phase_id} ({wt.branch}) — {wt.agent or '-'}\n{section}"))

    def _selected_log_lines(self, snap: activity.LiveSnapshot) -> tuple[str, tuple[str, ...]]:
        src = self._live_source
        if src == "auto":
            if snap.runner_log.lines:
                name = snap.runner_log.path.name if snap.runner_log.path else "runner"
                return f"LIVE LOG · runner ({name})", snap.runner_log.lines
            if snap.server_log.lines:
                return "LIVE LOG · server.log (MCP calls)", snap.server_log.lines
            return "LIVE LOG · waiting for runner or server.log", ()
        if src == "runner":
            name = snap.runner_log.path.name if snap.runner_log.path else "none"
            return f"LIVE LOG · runner ({name})", snap.runner_log.lines
        if src == "server":
            return "LIVE LOG · server.log (MCP calls)", snap.server_log.lines
        # "both"
        merged: list[str] = []
        if snap.runner_log.lines:
            name = snap.runner_log.path.name if snap.runner_log.path else "runner"
            merged.append(f"── runner: {name} ──")
            merged.extend(snap.runner_log.lines[-60:])
        if snap.server_log.lines:
            merged.append("── server.log (MCP) ──")
            merged.extend(snap.server_log.lines[-60:])
        return "LIVE LOG · runner + server.log", tuple(merged)

    def _render_live_logs(self) -> None:
        snap = self._live_snapshot
        if snap is None:
            return
        heading, lines = self._selected_log_lines(snap)
        self.query_one("#live-log-heading", Static).update(heading)
        sig = (heading, lines)
        if sig == self._live_log_signature:
            return
        self._live_log_signature = sig
        log_view = self.query_one("#live-log-view", RichLog)
        log_view.clear()
        if not lines:
            log_view.write("(no log output yet)")
            return
        for line in lines:
            log_view.write(line)

    @on(DataTable.RowHighlighted, "#live-wt-table")
    def _live_wt_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        self._live_selected_phase = str(event.row_key.value)
        if self._live_snapshot is not None:
            self._render_live_wt_detail(self._current_live_phase(self._live_snapshot))

    @on(DataTable.RowSelected, "#live-wt-table")
    def _open_live_phase(self, event: DataTable.RowSelected) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        self._open_phase(str(event.row_key.value))
