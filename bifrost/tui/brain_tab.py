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
from bifrost.tui.tables import TablesMixin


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
            title = fmt.clip(
                f"{tag}{hit.title}", DOC_TITLE_WIDTH, ascii_only=self._appearance.ascii_only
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
        meta = fmt.brain_meta_line(hit.kind, hit.status, hit.date, hit.id, hit.tags)
        self.query_one("#brain-meta", Static).update(Text(meta))
        self.query_one("#brain-view", MarkdownViewer).document.update(
            f"# {hit.title}\n\n{hit.body}\n"
        )

    def action_new_brain_note(self) -> None:
        if not self._brain_active():
            return
        label = self.selected.name if self.selected is not None else "inbox"
        self.push_screen(NewNoteScreen(label), self._on_new_brain_note)

    def _on_new_brain_note(self, values: dict[str, str] | None) -> None:
        if values is None:
            return
        project = self.selected
        tags = tuple(t.strip() for t in values["tags"].split(",") if t.strip())
        self.run_worker(
            lambda: self._write_brain_note(
                project, values["kind"], values["title"], values["body"], tags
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
    ) -> None:
        try:
            rel, warning = load.create_brain_note(
                project, kind=kind, title=title, body=body, tags=tags
            )
        except BifrostError as exc:
            self._post(self.notify, str(exc), severity="error")
            return
        msg = f"Saved {rel}" + (f" ({warning})" if warning else "")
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
