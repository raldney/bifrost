"""The Docs tab: files, read in workers, never the database."""

from rich.text import Text
from textual import on
from textual.widgets import Input, MarkdownViewer, Static, TabbedContent, Tree

from bifrost import overview
from bifrost.tui import format as fmt
from bifrost.tui import load
from bifrost.tui.actions import REPO_UNKNOWN
from bifrost.tui.base import DOC_TITLE_WIDTH, LOADING
from bifrost.tui.tables import TablesMixin


class DocsMixin(TablesMixin):
    def _reset_docs(self) -> None:
        """A new project: the documents are read again when the Docs tab is shown."""
        self._docs = None
        self._docs_loading = False
        self._doc_shown = None
        self._body_error = None
        self._docs_filter = ""
        box = self.query_one("#docs-filter", Input)
        box.value = ""
        box.display = False
        self._docs_tree().clear()
        self.query_one("#docs-meta", Static).update(Text(""))
        self.query_one("#docs-view", MarkdownViewer).document.update("")
        self._refresh_docs_state()
        if self._docs_active():
            self._load_docs()

    def _load_docs(self, phase_id: str | None = None) -> None:
        project = self.selected
        if project is None:
            return
        generation = self._generation
        self._docs_loading = True
        self.run_worker(
            lambda: self._read_docs(project, generation, phase_id),
            thread=True, group="docs", exclusive=True, exit_on_error=False,
        )  # fmt: skip

    def _read_docs(self, project: overview.Project, generation: int, phase_id: str | None) -> None:
        self._post(self._show_docs, generation, load.read_docs(project, phase_id), phase_id)

    def _show_docs(self, generation: int, read: load.DocsRead, phase_id: str | None) -> None:
        if generation != self._generation:
            return
        self._docs = read
        self._docs_loading = False
        self._render_docs()
        if phase_id is not None:
            self._reveal_phase_doc(phase_id, read)
            return
        kept = next(
            (d for d in read.docs if self._doc_shown and d.path == self._doc_shown.path), None
        )
        target = kept or (read.docs[0] if read.docs else None)
        if target is not None:
            self._show_doc(target)

    def _reveal_phase_doc(self, phase_id: str, read: load.DocsRead) -> None:
        if read.revealed is None:
            self.notify(f"no document for phase {phase_id}", severity="warning")
            return
        self._show_doc(read.revealed)

    def _render_docs(self) -> None:
        tree = self._docs_tree()
        read = self._docs
        if read is None:
            self._refresh_docs_state()
            return
        visible = fmt.filter_docs(read.docs, self._docs_filter)
        tree.clear()
        for label, items in fmt.doc_groups(visible):
            group = tree.root.add(label, expand=True)
            for doc in items:
                title = fmt.clip(doc.title, DOC_TITLE_WIDTH, ascii_only=self._appearance.ascii_only)
                group.add_leaf(title, data=doc)
        if self._doc_shown is not None and any(d.path == self._doc_shown.path for d in visible):
            self._select_doc_node(self._doc_shown)
        self._refresh_docs_state()

    def _refresh_docs_state(self) -> None:
        """The one message of the Docs tab, in order: no project, loading, no repository, a
        listing error, a document that could not be read, nothing found, no match, or nothing."""
        read = self._docs
        if self.selected is None:
            text, error = self._no_selection_text(), False
        elif read is None:
            text, error = LOADING, False
        elif self.selected.repo is None:
            text, error = REPO_UNKNOWN, False
        elif read.error is not None:
            text, error = f"error: {read.error}", True
        elif self._body_error is not None:
            text, error = f"error: {self._body_error}", True
        elif not read.docs:
            text, error = f"no documents found in {read.globs}", False
        elif not fmt.filter_docs(read.docs, self._docs_filter):
            text, error = f"no document matches {self._docs_filter.strip()!r}; esc clears", False
        else:
            text, error = None, False
        self._set_state("docs", text, error=error)
        self._refresh_footer()

    def _select_doc_node(self, doc: overview.Doc) -> None:
        tree = self._docs_tree()
        # A node gets its line only when the tree lays its lines out, and a tree that was just
        # rebuilt has not done it yet: reading `last_line` does it, so the cursor lands on the
        # document and not on the first line.
        _ = tree.last_line
        for group in tree.root.children:
            for leaf in group.children:
                if isinstance(leaf.data, overview.Doc) and leaf.data.path == doc.path:
                    tree.move_cursor(leaf)
                    return

    @on(Tree.NodeSelected, "#docs-tree")
    def _open_doc_node(self, event: Tree.NodeSelected[overview.Doc | None]) -> None:
        if isinstance(event.node.data, overview.Doc):
            self._show_doc(event.node.data)

    def _show_doc(self, doc: overview.Doc) -> None:
        self._doc_shown = doc
        self._body_error = None
        self._refresh_footer()
        self.query_one("#docs-meta", Static).update(Text(fmt.doc_header(doc)))
        self._select_doc_node(doc)
        project = self.selected
        if project is None:
            return
        generation = self._generation
        self.run_worker(
            lambda: self._read_body(project, generation, doc),
            thread=True, group="doc", exclusive=True, exit_on_error=False,
        )  # fmt: skip

    def _read_body(self, project: overview.Project, generation: int, doc: overview.Doc) -> None:
        self._post(self._show_body, generation, doc, load.read_body(project, doc.path))

    def _show_body(self, generation: int, doc: overview.Doc, read: load.BodyRead) -> None:
        if generation != self._generation or doc != self._doc_shown:
            return  # the project changed, or another document was asked for meanwhile
        self._body_error = read.error
        self.query_one("#docs-view", MarkdownViewer).document.update(read.text)
        self._refresh_docs_state()

    def action_jump_to_queue(self) -> None:
        if not self._docs_active():
            return
        doc = self._doc_shown
        if doc is None or not doc.phases:
            self._refuse("this document is not a unit: it has no phase to jump to")
            return
        phase = doc.phases[0]
        if phase not in {item.id for item in self._data.queue}:
            self._refuse(f"phase {phase} is not in the queue: run `bifrost plan sync`")
            return
        self._filter = ""
        self._clear_filter_box()
        if fmt.is_history(self._queue_status(phase)):
            self._show_history = True  # the phase is in a hidden group: show it, or it has no row
        self._render_queue()
        self.query_one(TabbedContent).active = "queue"
        table = self._table("#queue-table")
        table.move_cursor(row=table.get_row_index(phase))
        table.focus()

    def _show_docs_filter(self) -> None:
        box = self.query_one("#docs-filter", Input)
        box.display = True
        box.focus()

    def _clear_docs_filter(self) -> None:
        box = self.query_one("#docs-filter", Input)
        box.value = ""
        box.display = False
        self._docs_filter = ""
