"""The state every part of the app shares, and the helpers with no dependency on a tab.

`BifrostApp` (`app.py`) is built in layers, each one a module: this base, the tables
(`tables.py`), one module per tab read from outside the database (`docs_tab.py`, `brain_tab.py`,
`dash_tab.py`, `clients_tab.py`), the reads and the live poll (`live.py`) and the writes
(`writes.py`). A layer only calls the ones below it.
"""

import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

from rich.text import Text
from textual.app import App
from textual.css.query import NoMatches
from textual.widgets import DataTable, Input, Static, TabbedContent, Tree
from textual.worker import Worker

from bifrost import connect, core, overview
from bifrost.brain import index as brain_index
from bifrost.errors import BifrostError
from bifrost.tui import actions, activity, clients, load, norse, themes
from bifrost.tui import format as fmt
from bifrost.tui.bridge import Bridge
from bifrost.tui.themes import DEFAULT_POLL_INTERVAL, Appearance

STRIP_PADDING = 2  # the strip's side padding, in cells
DATA_KEYS = ("queue", "pending", "verdicts", "agents", "memory", "events")
NO_PROJECTS = "no projects on this machine"
NEW_PROJECT_HINT = "N: new project from a task"
NO_SELECTION = "pick a project on the left (enter)"
# The write keys, and the tab each one belongs to (None: any tab of the project).
WRITE_TAB: dict[str, str | None] = {
    "claim": "reviews", "ack": "reviews", "grant": "queue", "plan_sync": None,
    "pr_sync": None, "merge": "queue", "reject": "queue", "start_phase": "queue",
    "abandon": "queue", "connect": "agents", "disconnect": "agents", "new_project": None,
}  # fmt: skip
DOC_TITLE_WIDTH = 30
LOADING = "loading..."
# What a read of the database can raise when the file is gone, locked, corrupted or unreadable.
UNREADABLE = (BifrostError, OSError, sqlite3.Error, ValueError)


class AppBase(App[None]):
    def __init__(
        self,
        *,
        state_root: Path | None,
        registry: Path | None,
        appearance: Appearance,
        project: str | None = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        clock: Callable[[], float] = time.time,
        opener: actions.Opener = core.open_db,
    ) -> None:
        super().__init__()
        self._state_dir = state_root
        self._project_registry = registry
        self._appearance = appearance
        self._preselect = project
        self._poll_interval = poll_interval
        self._clock = clock
        self._opener = opener  # the write connections; tests inject a shorter busy timeout
        self._writing = False
        self._reload_seq: int = 0
        self.projects: list[overview.Project] = []
        self.selected: overview.Project | None = None
        self._projects_loaded = False
        self._generation: int = 0
        self._data = load.TabData()
        self._last_id: int | None = None  # the newest event this project's screen reflects
        self._disconnected = False
        self._poll_worker: Worker[None] | None = None
        self._filter = ""
        self._wide = True
        self._show_history = False  # merged, dropped and abandoned phases: hidden until `h`
        self._dash_all = False
        self._dash_read: load.DashRead | None = None
        self._dash_projects: load.ProjectsSummaryRead | None = None
        self._write_ctx: tuple[str, int, frozenset[str], bool] | None = None  # the write running
        self._queue_empty = False  # the queue shows its empty text: the Norse arc may show above it
        self._docs: load.DocsRead | None = None  # None: not read yet for this project
        self._docs_loading = False  # a read of the documents is on its way
        self._docs_filter = ""
        self._doc_shown: overview.Doc | None = None
        self._body_error: str | None = None  # the shown document could not be read
        self._brain: load.BrainRead | None = None
        self._brain_filter = ""
        self._brain_kind: str | None = None
        self._brain_all = False
        self._brain_shown: brain_index.Hit | None = None
        self._clients: tuple[clients.ClientRow, ...] | None = None  # None: not asked yet
        self._clients_loading = False
        self._clients_seq: int = 0  # the newest check of the clients: an older answer is dropped
        self._live_snapshot: activity.LiveSnapshot | None = None
        self._live_loading = False
        self._live_source: str = "auto"
        self._live_log_signature: tuple[object, ...] | None = None
        self._live_selected_phase: str | None = None
        # How the clients' command lines are run and found; tests put fakes here.
        self._client_runner: connect.Runner = clients.quiet_runner
        self._client_lookup: connect.Lookup | None = None
        # The write running outside the state database (a client, a new project): its label and
        # what to do when it ends.
        self._side_ctx: tuple[str, Callable[[actions.Done | None], None]] | None = None
        self._start_dir = Path.cwd()  # where the TUI was opened: the new project's default
        for theme in themes.build_textual_themes(appearance.colors):
            self.register_theme(theme)
        self.theme = appearance.theme

    def _post(self, fn: Callable[..., object], *args: object, **kwargs: object) -> None:
        """From a worker thread: run `fn` on the UI loop. A worker that finishes after the app has
        stopped (the owner quit during a merge) drops its message instead of raising."""
        try:
            self.call_from_thread(fn, *args, **kwargs)
        except RuntimeError:
            if self.is_running:
                raise

    def _set_link(self, disconnected: bool) -> None:
        self._disconnected = disconnected
        self.query_one("#link-state", Static).display = disconnected

    def _table(self, selector: str) -> DataTable[Text]:
        # Textual leaves DataTable's cell type unbound in `query_one`. Every cell this app writes is
        # a rich `Text`, so the type is named once, here.
        return cast("DataTable[Text]", self.query_one(selector, DataTable))

    def _clear_filter_box(self) -> None:
        box = self.query_one("#queue-filter", Input)
        box.value = ""
        box.display = False

    @contextmanager
    def _cursor_kept(self, table: DataTable[Text], *, follow_tail: bool = False) -> Generator[None]:
        """Keeps the highlighted row across a rebuild of `table`: the same row key if the row is
        still there, else the same position, clamped. With `follow_tail`, a cursor on the last row
        (or on an empty table) moves to the new last row."""
        before = [str(row.key.value) for row in table.ordered_rows]
        index = table.cursor_row
        key = before[index] if index < len(before) else None
        at_tail = index >= len(before) - 1
        yield
        count = table.row_count
        if count == 0:
            return
        if follow_tail and at_tail:
            table.move_cursor(row=count - 1)
            return
        after = [str(row.key.value) for row in table.ordered_rows]
        target = after.index(key) if key in after else min(index, count - 1)
        table.move_cursor(row=target)

    def _render_strip(self, width: int) -> None:
        lines = fmt.strip_lines(
            self._data.events,
            width=max(1, width - STRIP_PADDING),
            ascii_only=self._appearance.ascii_only,
        )
        self.query_one("#event-strip", Static).update(Text("\n".join(lines)))

    def _no_selection_text(self) -> str:
        if not self._projects_loaded:
            return LOADING
        return NO_PROJECTS if not self.projects else NO_SELECTION

    def _set_state(self, key: str, text: str | None, *, error: bool = False) -> None:
        widget = self.query_one(f"#{key}-state", Static)
        widget.display = text is not None
        widget.update(Text(text or ""))
        widget.set_class(error, "-error")

    def _active_tab(self) -> str | None:
        try:
            return self.query_one(TabbedContent).active
        except NoMatches:
            return None

    def _refuse(self, reason: str) -> None:
        """A key that cannot run says why: in the line above the footer and as a warning."""
        line = self.query_one("#action-state", Static)
        line.update(Text(reason))
        line.display = True
        self.notify(reason, severity="warning")

    def _clear_refusal(self) -> None:
        self.query_one("#action-state", Static).display = False

    def _refresh_footer(self) -> None:
        if self.is_running:
            self.refresh_bindings()

    def _queue_status(self, phase: str) -> str:
        for item in self._data.queue:
            if item.id == phase:
                return item.status
        return "unknown"

    def _docs_active(self) -> bool:
        return self._active_tab() == "docs"

    def _docs_tree(self) -> Tree[overview.Doc | None]:
        # The tree's node data is a document or nothing (a group); typed once, here.
        return cast("Tree[overview.Doc | None]", self.query_one("#docs-tree", Tree))

    def _brain_active(self) -> bool:
        return self._active_tab() == "brain"

    def _dash_active(self) -> bool:
        return self._active_tab() == "dash"

    def _sync_art(self, width: int, height: int) -> None:
        nordic = norse.is_nordic(self.theme, ascii_only=self._appearance.ascii_only)
        shown = self._queue_empty and nordic and norse.fits(width, height, norse.ART_FROM)
        self.query_one("#queue-art").display = shown

    def _render_bridge(self) -> None:
        merged, total = norse.progress(self._data.queue)
        active = self.selected is not None and self.selected.has_db
        palette = self.get_css_variables()
        self.query_one(Bridge).set_progress(merged, total, active=active, palette=palette)

    def _show_watch(self) -> None:
        """Heimdall's count in the header: the agents connected to the selected project."""
        if self.selected is None:
            self.sub_title = ""
            return
        self.sub_title = norse.watch_label(
            len(self._data.agents), self.theme, ascii_only=self._appearance.ascii_only
        )
