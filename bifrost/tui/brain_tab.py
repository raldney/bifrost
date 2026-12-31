"""The Brain tab: the Second Brain vault, searched and written in workers."""

from rich.text import Text
from textual import on
from textual.widgets import DataTable, Input, MarkdownViewer, Static

from bifrost import brain, overview
from bifrost.brain import index as brain_index
from bifrost.errors import BifrostError
from bifrost.tui import format as fmt
from bifrost.tui import load
from bifrost.tui.base import DOC_TITLE_WIDTH, LOADING
from bifrost.tui.brain_modal import NewNoteScreen
from bifrost.tui.tables import TablesMixin, is_header


class BrainMixin(TablesMixin):
    def _reset_brain(self) -> None:
        self._brain = None
        self._brain_shown = None
        self._brain_filter = ""
        box = self.query_one("#brain-filter", Input)
        box.value = ""
        box.display = False
        self._table("#brain-table").clear()
        self.query_one("#brain-meta", Static).update(Text(""))
        self.query_one("#brain-view", MarkdownViewer).document.update("")
        self._refresh_brain_state()
        if self._brain_active():
            self._load_brain()

    def _load_brain(self, *, force_reindex: bool = False) -> None:
        project = self.selected
        generation = self._generation
        query = self._brain_filter
        kind = self._brain_kind
        all_projects = self._brain_all
        self.run_worker(
            lambda: self._read_brain(project, generation, query, kind, all_projects, force_reindex),
            thread=True, group="brain", exclusive=True, exit_on_error=False,
        )  # fmt: skip

    def _read_brain(
        self,
        project: overview.Project | None,
        generation: int,
        query: str,
        kind: str | None,
        all_projects: bool,
        force_reindex: bool,
    ) -> None:
        read = load.load_brain(
            project, query=query, kind=kind, all_projects=all_projects, force_reindex=force_reindex
        )
        self._post(self._show_brain, generation, read)

    def _show_brain(self, generation: int, read: load.BrainRead) -> None:
        if generation != self._generation:
            return
        self._brain = read
        self._render_brain()

    def _render_brain(self) -> None:
        table = self._table("#brain-table")
        table.clear()
        read = self._brain
        if read is None or read.state != "ok":
            self._brain_shown = None
            self.query_one("#brain-meta", Static).update(Text(""))
            self.query_one("#brain-view", MarkdownViewer).document.update("")
            self._refresh_brain_state()
            return
        for hit in read.notes:
            tag = "[superseded] " if hit.status == "superseded" else ""
            phase_tag = f"[{hit.phase}] " if hit.phase else ""
            title = fmt.clip(
                f"{tag}{phase_tag}{hit.title}",
                DOC_TITLE_WIDTH,
                ascii_only=self._appearance.ascii_only,
            )
            table.add_row(Text(fmt.brain_kind_short(hit.kind)), Text(title), key=hit.path)
        if read.notes:
            self._show_brain_note(read.notes[0])
        else:
            self._brain_shown = None
            self.query_one("#brain-meta", Static).update(Text(""))
            self.query_one("#brain-view", MarkdownViewer).document.update("")
        self._refresh_brain_state()

    def _refresh_brain_state(self) -> None:
        read = self._brain
        if read is None:
            text, error = LOADING, False
        elif read.state == "unconfigured":
            text, error = "brain not configured: run `bifrost brain init <vault_path>`", False
        elif read.state == "missing":
            text, error = f"vault directory missing: {read.scope}", True
        elif read.state == "error":
            text, error = f"error: {read.error}", True
        elif not read.notes:
            bar = fmt.brain_status_bar(read.scope, self._brain_kind, self._brain_filter)
            text, error = f"no notes ({bar}); press `n` to create one", False
        else:
            bar = fmt.brain_status_bar(read.scope, self._brain_kind, self._brain_filter)
            text, error = bar, False
        self._set_state("brain", text, error=error)
        self._refresh_footer()

    @on(DataTable.RowHighlighted, "#brain-table")
    @on(DataTable.RowSelected, "#brain-table")
    def _select_brain_row(self, event: DataTable.RowHighlighted | DataTable.RowSelected) -> None:
        if self._brain is None or event.row_key.value is None:
            return
        key = str(event.row_key.value)
        hit = next((h for h in self._brain.notes if h.path == key), None)
        if hit is not None:
            self._show_brain_note(hit)

    def _show_brain_note(self, hit: brain_index.Hit) -> None:
        self._brain_shown = hit
        meta = fmt.brain_meta_line(
            hit.kind, hit.status, hit.date, hit.id, hit.tags, phase=hit.phase
        )
        self.query_one("#brain-meta", Static).update(Text(meta))
        self.query_one("#brain-view", MarkdownViewer).document.update(
            f"# {hit.title}\n\n{hit.body}\n"
        )

    def _queue_branch(self, phase_id: str) -> str:
        for item in self._data.queue:
            if item.id == phase_id:
                return item.branch
        return ""

    def _queue_note_context(self) -> tuple[str, str]:
        table = self._table("#queue-table")
        if not 0 <= table.cursor_row < table.row_count:
            return "", ""
        key = str(table.ordered_rows[table.cursor_row].key.value)
        return ("", "") if is_header(key) else (key, self._queue_branch(key))

    def _live_note_context(self) -> tuple[str, str]:
        snap = self._live_snapshot
        if snap is None or not snap.worktrees:
            return "", ""
        for wt in snap.worktrees:
            if wt.phase_id == self._live_selected_phase:
                return wt.phase_id, wt.branch
        wt = snap.worktrees[0]
        return wt.phase_id, wt.branch

    def _reviews_note_context(self) -> tuple[str, str]:
        order = (
            ("#verdicts-table", "#pending-table")
            if self.focused is self._table("#verdicts-table")
            else ("#pending-table", "#verdicts-table")
        )
        for selector in order:
            cells = self._cursor_cells(selector)
            if cells is not None and len(cells) > 1:
                phase_id = cells[1]
                return phase_id, self._queue_branch(phase_id)
        return "", ""

    def _note_context(self) -> tuple[str, str]:
        """`(phase_id, branch)` for the highlighted Norn on the active tab, or `('', '')`."""
        tab = self._active_tab()
        if tab == "queue":
            return self._queue_note_context()
        if tab == "live":
            return self._live_note_context()
        if tab == "reviews":
            return self._reviews_note_context()
        return "", ""

    def action_new_brain_note(self) -> None:
        label = self.selected.name if self.selected is not None else "inbox"
        phase, branch = self._note_context()
        default_kind = "note" if phase else "decision"
        self.push_screen(
            NewNoteScreen(label, phase=phase, default_kind=default_kind),
            lambda values: self._on_new_brain_note(values, phase=phase, branch=branch),
        )

    def _on_new_brain_note(
        self, values: dict[str, str] | None, *, phase: str = "", branch: str = ""
    ) -> None:
        if values is None:
            return
        project = self.selected
        tags = tuple(t.strip() for t in values["tags"].split(",") if t.strip())
        self.run_worker(
            lambda: self._write_brain_note(
                project,
                values["kind"],
                values["title"],
                values["body"],
                tags,
                phase=phase,
                branch=branch,
            ),
            thread=True, group="brain-write", exclusive=True, exit_on_error=False,
        )  # fmt: skip

    def _write_brain_note(
        self,
        project: overview.Project | None,
        kind: str,
        title: str,
        body: str,
        tags: tuple[str, ...],
        *,
        phase: str = "",
        branch: str = "",
    ) -> None:
        try:
            rel, warning = load.create_brain_note(
                project,
                kind=kind,
                title=title,
                body=body,
                tags=tags,
                phase=phase,
                branch=branch,
            )
        except BifrostError as exc:
            self._post(self.notify, str(exc), severity="error")
            return
        suffix = f" [{phase}]" if phase else ""
        msg = f"Saved {rel}{suffix}" + (f" ({warning})" if warning else "")
        self._post(self.notify, msg)
        self._post(self._load_brain)

    def _toggle_brain_scope(self) -> None:
        self._brain_all = not self._brain_all
        self._load_brain()

    def action_cycle_brain_kind(self) -> None:
        if not self._brain_active():
            return
        order: tuple[str | None, ...] = (None, *brain.KINDS)
        idx = order.index(self._brain_kind) if self._brain_kind in order else 0
        self._brain_kind = order[(idx + 1) % len(order)]
        self._load_brain()
