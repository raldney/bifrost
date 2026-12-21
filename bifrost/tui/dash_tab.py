"""The Dash tab: one project's pulse, or every project on this machine."""

from contextlib import suppress

from rich.text import Text
from textual import on
from textual.widgets import DataTable, Static, TabbedContent
from textual.widgets.data_table import RowDoesNotExist

from bifrost import overview
from bifrost.tui import actions, dash, load
from bifrost.tui import format as fmt
from bifrost.tui.tables import TablesMixin


class DashMixin(TablesMixin):
    def _reset_dash(self) -> None:
        """A new project: its pulse is read again, at once when the Dash tab is the one shown."""
        self._dash_read = None
        if self._dash_active():
            self._render_dash()
            self._load_dash()

    def _toggle_dash_scope(self) -> None:
        self._dash_all = not self._dash_all
        self._render_dash()
        self._table("#dash-projects-table" if self._dash_all else "#dash-attn-table").focus()
        if self._dash_all and self._dash_projects is None:
            self._load_dash()

    def action_open_dash(self) -> None:
        self.query_one(TabbedContent).active = "dash"
        self._render_dash()
        if self._dash_read is None:
            self._load_dash()
        target = "#dash-projects-table" if self._dash_all else "#dash-attn-table"
        self._table(target).focus()

    def _load_dash(self) -> None:
        project = self.selected
        generation = self._generation
        all_projects = self._dash_all
        projects = tuple(self.projects)
        now = self._clock()
        if project is None and not all_projects:
            self._render_dash()
            return

        def work() -> None:
            read = load.load_dash(project, now=now) if project is not None else load.DashRead()
            summary = load.load_projects_summary(projects, now=now) if all_projects else None
            self._post(self._apply_dash, generation, read, summary)

        self.run_worker(work, thread=True, exclusive=True, group="dash", exit_on_error=False)

    def _apply_dash(
        self,
        generation: int,
        read: load.DashRead,
        summary: load.ProjectsSummaryRead | None,
    ) -> None:
        if generation != self._generation:
            return
        self._dash_read = read
        if summary is not None:
            self._dash_projects = summary
        self._render_dash()

    def _render_dash(self) -> None:
        state = self.query_one("#dash-state", Static)
        kpis_widget = self.query_one("#dash-kpis", Static)
        body = self.query_one("#dash-body")
        fronts_box = self.query_one("#dash-fronts")
        proj_table = self._table("#dash-projects-table")
        body.display = not self._dash_all
        fronts_box.display = not self._dash_all
        proj_table.display = self._dash_all
        if self._dash_all:
            state.update("")
            kpis_widget.update(f"Scope: all ({len(self.projects)} projects)   (v: proj, r: reload)")
            self._render_dash_projects()
            return
        project = self.selected
        if project is None or not project.has_db:
            state.update(actions.NOT_INITIALIZED if project is not None else "")
            kpis_widget.update("")
            self._table("#dash-fronts-table").clear()
            self._table("#dash-attn-table").clear()
            self._table("#dash-stats-table").clear()
            return
        read = self._dash_read
        raw_errs = (
            read.stats_error if read else None,
            read.brain_error if read else None,
        )
        errs = [e for e in raw_errs if e]
        state.update(f"partial: {'; '.join(errs)}" if errs else "")
        kpis = dash.compute_kpis(
            self._data.queue,
            self._data.pending,
            self._data.agents,
            len(self._data.memory),
            read.brain_recent if read else None,
        )
        kpis_widget.update(
            dash.format_kpi_rich(
                kpis,
                scope=project.name,
                wide=self._wide,
                ascii_only=self._appearance.ascii_only,
            )
        )
        self._render_dash_fronts()
        self._render_dash_attn()
        self._render_dash_stats(read.stats if read else ())

    def _render_dash_fronts(self) -> None:
        table = self._table("#dash-fronts-table")
        fronts = dash.compute_fronts(self._data.queue)
        bar_w = 14 if self._wide else 8
        with self._cursor_kept(table):
            table.clear()
            for f in fronts:
                bar = dash.progress_bar(
                    f.merged, f.alive, width=bar_w, ascii_only=self._appearance.ascii_only
                )
                wip = f.in_progress + f.review
                table.add_row(
                    Text(f.front, style="bold" if f.left > 0 else "dim"),
                    Text(bar, style="green" if f.left == 0 else "cyan"),
                    Text(str(f.left), style="bold yellow" if f.left > 0 else "green"),
                    Text(str(wip), style="cyan" if wip > 0 else "dim"),
                    Text(str(f.blocked), style="bold red" if f.blocked > 0 else "dim"),
                    Text(str(f.open), style="" if f.open > 0 else "dim"),
                    key=f.front,
                )

    def _render_dash_attn(self) -> None:
        table = self._table("#dash-attn-table")
        items = dash.build_attention(
            self._data.queue,
            self._data.pending,
            ascii_only=self._appearance.ascii_only,
        )
        kind_style = {
            "REVIEW": "bold cyan",
            "MERGE": "bold green",
            "CHANGES": "bold yellow",
            "BLOCKED": "bold red",
            "ABANDONED": "bold red",
        }
        with self._cursor_kept(table):
            table.clear()
            for item in items:
                table.add_row(
                    Text(item.kind, style=kind_style.get(item.kind, "")),
                    Text(item.ref),
                    Text(item.detail),
                    key=f"{item.target_tab}:{item.target_id}",
                )

    def _render_dash_stats(self, stats: tuple[overview.AgentStat, ...]) -> None:
        table = self._table("#dash-stats-table")
        rows = dash.merge_agent_rows(
            self._data.agents, stats, self._clock(), ascii_only=self._appearance.ascii_only
        )
        off = "-" if self._appearance.ascii_only else "—"
        with self._cursor_kept(table):
            table.clear()
            for agent, on, mrg, ret_p, blk in rows:
                table.add_row(
                    Text(agent, style="bold" if on != off else "dim"),
                    Text(on, style="green" if on != off else "dim"),
                    Text(mrg),
                    Text(ret_p),
                    Text(blk, style="red" if blk != "0" else "dim"),
                    key=agent,
                )

    def _render_dash_projects(self) -> None:
        table = self._table("#dash-projects-table")
        summary = self._dash_projects
        with self._cursor_kept(table):
            table.clear()
            if summary is None:
                return
            for p in summary.pulses:
                bar = dash.progress_bar(
                    p.merged, p.alive, width=8, ascii_only=self._appearance.ascii_only
                )
                table.add_row(
                    Text(p.name),
                    Text(bar),
                    Text(str(p.pending)),
                    Text(str(p.approved)),
                    Text(str(p.blocked)),
                    Text(str(p.online)),
                    Text(p.last_event_age),
                    key=p.slug,
                )

    @on(DataTable.RowSelected, "#dash-attn-table")
    def _open_dash_attention(self, event: DataTable.RowSelected) -> None:
        target_tab, _, target_id = str(event.row_key.value).partition(":")
        if target_tab == "reviews":
            self.query_one(TabbedContent).active = "reviews"
            table = self._table("#pending-table")
            with suppress(RowDoesNotExist):
                table.move_cursor(row=table.get_row_index(target_id))
            table.focus()
        elif target_tab == "queue":
            self._filter = ""
            self._clear_filter_box()
            if fmt.is_history(self._queue_status(target_id)):
                self._show_history = True
            self._render_queue()
            self.query_one(TabbedContent).active = "queue"
            table = self._table("#queue-table")
            with suppress(RowDoesNotExist):
                table.move_cursor(row=table.get_row_index(target_id))
            table.focus()
