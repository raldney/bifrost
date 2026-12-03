"""The Textual app: projects on the left, five tabs on the right, the event strip at the bottom and
footer with key hints.

Every read runs in a thread worker (`load.load_tabs`, `load.poll`); the UI loop only renders the
result. A result that arrives after another project was selected is dropped. Each tab has designed
states: loading, empty (with the command that fills it), error (the core's message; the app stays
up), and not initialized (a project with no database gets no database from us).

Live: a poll reads the event log every `poll_interval` seconds. A batch of events reloads only the
tabs it touches, once. The 5 s tick refreshes the relative ages without reading. A database that
cannot be read shows a non-modal "disconnected" line; the poll keeps trying and reloads everything
when it is back.
"""

import os
import queue
import sqlite3
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import ClassVar, cast

from rich.style import Style
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    MarkdownViewer,
    OptionList,
    RichLog,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
    Tree,
)
from textual.widgets.data_table import RowDoesNotExist, RowKey
from textual.widgets.option_list import Option
from textual.worker import Worker, WorkerState

from bifrost import brain, brain_index, core, overview
from bifrost import config as config_module
from bifrost.errors import BifrostError
from bifrost.tui import actions, dash, dialogs, load, norse, themes
from bifrost.tui import format as fmt
from bifrost.tui.actions import REPO_UNKNOWN, Done
from bifrost.tui.brain_modal import NewNoteScreen
from bifrost.tui.bridge import Bridge
from bifrost.tui.dialogs import Field
from bifrost.tui.screens import HelpScreen, PhaseScreen
from bifrost.tui.themes import DEFAULT_POLL_INTERVAL, NEUTRAL, NORDIC, Appearance

MIN_WIDTH = 60
MIN_HEIGHT = 16
WIDE_FROM = 80  # below this the project list is a picker (`p`) and statuses show the glyph only
STRIP_FROM = 100  # below this the event strip is hidden; the Events tab stays
STRIP_PADDING = 2  # the strip's side padding, in cells
AGE_TICK_SECONDS = 5.0  # relative ages refresh on this tick, from the rows already read
TOO_SMALL = f"terminal too small (needs {MIN_WIDTH}x{MIN_HEIGHT})"
TABS = ("queue", "reviews", "agents", "memory", "events", "docs", "brain", "dash")
TABLE_IDS = (
    "queue-table",
    "pending-table",
    "verdicts-table",
    "agents-table",
    "memory-table",
    "events-table",
)
DATA_KEYS = ("queue", "pending", "verdicts", "agents", "memory", "events")
DATABASE_KEYS = frozenset({"queue", "pending", "verdicts", "agents", "events"})
NOT_INITIALIZED = (
    "not initialized: no state database yet (run `bifrost init`, then `bifrost plan sync`)"
)
NO_PROJECTS = "no projects on this machine"
NO_SELECTION = "pick a project on the left (enter)"
# The write keys, and the tab each one belongs to (None: any tab of the project).
_WRITE_TAB: dict[str, str | None] = {
    "claim": "reviews", "ack": "reviews", "grant": "queue", "plan_sync": None,
    "pr_sync": None, "merge": "queue", "abandon": "queue",
}  # fmt: skip
# Keys that belong to one tab without a write (for the help screen).
_VIEW_TABS: dict[str, str] = {
    "filter": "queue, docs, brain",
    "clear_filter": "queue, docs, brain",
    "reload_docs": "docs, brain, dash",
    "jump_to_queue": "docs",
    "toggle_history": "queue",
    "new_brain_note": "brain",
    "toggle_brain_scope": "brain, dash",
    "cycle_brain_kind": "brain",
    "open_dash": "all tabs",
}
_DOCS_ACTIONS = frozenset({"reload_docs", "jump_to_queue"})  # run only on the Docs tab
_DOC_TITLE_WIDTH = 30
_CLAIM_TABS = frozenset({"queue", "reviews"})
_ACK_TABS = frozenset({"reviews"})
_GRANT_TABS = frozenset({"queue"})
_ANSWER_POLL_S = 0.25  # how often a worker waiting for the owner checks that the app still runs
LOADING = "loading..."
DISCONNECTED = "disconnected: the state database cannot be read; retrying"
# What a read of the database can raise when the file is gone, locked, corrupted or unreadable.
_UNREADABLE = (BifrostError, OSError, sqlite3.Error, ValueError)
_EMPTY = {
    "queue": "no phases yet: run `bifrost plan sync`",
    "pending": "no reviews waiting",
    "verdicts": "no verdicts yet",
    "agents": "no agents connected",
    "memory": 'no durable facts yet (`bifrost remember "..."`)',
    "events": "no events yet",
}
_QUEUE_TITLE_WIDTH = 32
_MEMORY_TEXT_WIDTH = 60
# A queue group's header is a row whose key starts with a NUL: no phase id can start with one.
_GROUP_KEY_PREFIX = "\x00group:"
_HEADER_STYLE = Style(bold=True)  # the words carry the header; no color is needed


class BifrostApp(App[None]):
    TITLE = "bifrost"
    CSS_PATH = "tui.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("t", "toggle_theme", "theme"),
        Binding("p", "toggle_picker", "projects"),
        Binding("slash", "filter", "filter"),
        Binding("escape", "clear_filter", "clear", show=False),
        Binding("r", "reload_docs", "reload"),
        Binding("f", "jump_to_queue", "to queue"),
        Binding("h", "toggle_history", "history"),
        Binding("d", "open_dash", "dash"),
        Binding("n", "new_brain_note", "new note"),
        Binding("v", "toggle_brain_scope", "all/proj"),
        Binding("i", "cycle_brain_kind", "kind"),
        Binding("c", "claim", "claim"),
        Binding("g", "grant", "grant"),
        Binding("k", "ack", "ack"),
        Binding("s", "plan_sync", "sync"),
        Binding("P", "pr_sync", "pr sync", show=False),
        Binding("m", "merge", "merge"),
        Binding("a", "abandon", "abandon"),
        Binding("question_mark", "help", "help"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(  # noqa: PLR0913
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
        self._reload_seq = 0
        self.projects: list[overview.Project] = []
        self.selected: overview.Project | None = None
        self._projects_loaded = False
        self._generation = 0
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
        self._docs_filter = ""
        self._doc_shown: overview.Doc | None = None
        self._body_error: str | None = None  # the shown document could not be read
        self._brain: load.BrainRead | None = None
        self._brain_filter = ""
        self._brain_kind: str | None = None
        self._brain_all = False
        self._brain_shown: brain_index.Hit | None = None
        for theme in themes.build_textual_themes():
            self.register_theme(theme)
        self.theme = appearance.theme

    def compose(self) -> ComposeResult:
        yield Header()
        yield Bridge(id="bridge", ascii_only=self._appearance.ascii_only)
        with Horizontal(id="body"):
            yield OptionList(id="projects")
            with TabbedContent(id="tabs"):
                with (
                    TabPane(themes.label(self.theme, "queue"), id="queue"),
                    Vertical(classes="pane", id="queue-pane"),
                ):
                    with Vertical(id="queue-art"):
                        for index, row in enumerate(norse.ARC):
                            yield Static(row, classes=f"arc-{index}")
                    yield Static("", id="queue-state", classes="state")
                    yield Input(placeholder="filter: id, title or lane", id="queue-filter")
                    yield DataTable(id="queue-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "reviews"), id="reviews"),
                    VerticalScroll(classes="pane", id="reviews-pane"),
                ):
                    yield Static(
                        themes.label(self.theme, "waiting"),
                        id="pending-heading",
                        classes="heading",
                    )
                    yield Static("", id="pending-state", classes="state")
                    yield DataTable(id="pending-table", cursor_type="row")
                    yield Static(
                        themes.label(self.theme, "verdicts"),
                        id="verdicts-heading",
                        classes="heading",
                    )
                    yield Static("", id="verdicts-state", classes="state")
                    yield DataTable(id="verdicts-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "agents"), id="agents"),
                    Vertical(classes="pane", id="agents-pane"),
                ):
                    yield Static("", id="agents-state", classes="state")
                    yield DataTable(id="agents-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "memory"), id="memory"),
                    Vertical(classes="pane", id="memory-pane"),
                ):
                    yield Static("", id="memory-state", classes="state")
                    yield DataTable(id="memory-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "events"), id="events"),
                    Vertical(classes="pane", id="events-pane"),
                ):
                    yield Static("", id="events-state", classes="state")
                    yield DataTable(id="events-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "docs"), id="docs"),
                    Vertical(classes="pane", id="docs-pane"),
                ):
                    yield Static("", id="docs-state", classes="state")
                    yield Input(placeholder="filter: title or path", id="docs-filter")
                    with Horizontal(id="docs-body"):
                        yield Tree("Docs", id="docs-tree")
                        with Vertical(id="docs-reader"):
                            yield Static("", id="docs-meta", classes="state")
                            yield MarkdownViewer(show_table_of_contents=False, id="docs-view")
                with (
                    TabPane(themes.label(self.theme, "brain"), id="brain"),
                    Vertical(classes="pane", id="brain-pane"),
                ):
                    yield Static("", id="brain-state", classes="state")
                    yield Input(placeholder="search vault (FTS5)", id="brain-filter")
                    with Horizontal(id="brain-body"):
                        yield DataTable(id="brain-table", cursor_type="row")
                        with Vertical(id="brain-reader"):
                            yield Static("", id="brain-meta", classes="state")
                            yield MarkdownViewer(show_table_of_contents=False, id="brain-view")
                with (
                    TabPane(themes.label(self.theme, "dash"), id="dash"),
                    VerticalScroll(classes="pane", id="dash-pane"),
                ):
                    yield Static("", id="dash-state", classes="state")
                    yield Static("", id="dash-kpis")
                    with Vertical(id="dash-fronts"):
                        yield Static("FRONTS · REMAINING", id="dash-fronts-heading", classes="heading")
                        yield DataTable(id="dash-fronts-table", cursor_type="row")
                    with Horizontal(id="dash-body"):
                        with Vertical(id="dash-left"):
                            yield Static(
                                "NEEDS ATTENTION", id="dash-attn-heading", classes="heading"
                            )
                            yield DataTable(id="dash-attn-table", cursor_type="row")
                        with Vertical(id="dash-right"):
                            yield Static(
                                "AGENTS & STATS", id="dash-stats-heading", classes="heading"
                            )
                            yield DataTable(id="dash-stats-table", cursor_type="row")
                    yield DataTable(id="dash-projects-table", cursor_type="row")
        yield Static(DISCONNECTED, id="link-state")
        yield Static("", id="event-strip")
        yield RichLog(id="action-log", wrap=True, markup=False, max_lines=500)
        yield Static("", id="action-state")
        yield Static(TOO_SMALL, id="too-small")
        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self._relabel()
        self._sync_size(self.size.width, self.size.height)
        self.run_worker(
            self._load_projects, thread=True, exclusive=True, group="projects", exit_on_error=False
        )
        self.set_interval(self._poll_interval, self._tick_poll)
        self.set_interval(AGE_TICK_SECONDS, self.refresh_ages)

    def on_resize(self, event: events.Resize) -> None:
        self._sync_size(event.size.width, event.size.height)

    # ── actions and messages ──────────────────────────────────────────────────────────────────

    def action_toggle_theme(self) -> None:
        if self._appearance.forced:
            return
        self.theme = NEUTRAL if self.theme == NORDIC else NORDIC
        self._relabel()

    def action_help(self) -> None:
        self.push_screen(HelpScreen("keys · every tab", self.help_rows()))

    def help_rows(self) -> list[tuple[str, str, str]]:
        """(key, action, tabs) for the help screen, read from `BINDINGS` and the write map, so the
        screen cannot drift from the keys. Enter and esc belong to tables and the phase screen."""
        rows = [
            (fmt.help_key(binding.key), binding.description, _key_tabs(binding.action))
            for binding in self.BINDINGS
            if isinstance(binding, Binding)
        ]
        rows.append(
            ("", "groups: approved, review, working, ready, blocked; history last", "queue")
        )
        rows.append(("enter", "open the selected phase or review", "queue, reviews"))
        rows.append(("enter", "show the selected document", "docs"))
        rows.append(("o", "show the phase's document", "phase"))
        rows.append(("esc", "back from the phase screen", "phase"))
        return rows

    def action_toggle_picker(self) -> None:
        if self.screen.has_class("-narrow"):
            self.screen.set_class(not self.screen.has_class("-picker"), "-picker")

    def action_filter(self) -> None:
        if self._docs_active():
            self._show_docs_filter()
            return
        if self._brain_active():
            box = self.query_one("#brain-filter", Input)
            box.display = True
            box.focus()
            return
        self.query_one(TabbedContent).active = "queue"
        box = self.query_one("#queue-filter", Input)
        box.display = True
        box.focus()

    def action_toggle_history(self) -> None:
        """`h`: the merged, dropped and abandoned phases, hidden by default. The choice is kept
        when another project is selected."""
        if self._active_tab() != "queue":
            self._refuse("h works on the queue tab")
            return
        self._show_history = not self._show_history
        self._render_queue()

    def action_clear_filter(self) -> None:
        if self._docs_active() and self.query_one("#docs-filter", Input).display:
            self._clear_docs_filter()
            self._render_docs()
            self._docs_tree().focus()
            return
        if self._brain_active() and self.query_one("#brain-filter", Input).display:
            box = self.query_one("#brain-filter", Input)
            box.value = ""
            box.display = False
            self._brain_filter = ""
            self._load_brain()
            self._table("#brain-table").focus()
            return
        box = self.query_one("#queue-filter", Input)
        if not box.display:
            return
        box.value = ""
        box.display = False
        self._filter = ""
        self._render_queue()
        self._table("#queue-table").focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        # Clearing the box posts a change that the caller has already applied: skip it, so it
        # cannot overwrite a loading or empty message that arrived in between.
        if event.input.id == "queue-filter" and event.value != self._filter:
            self._filter = event.value
            self._render_queue()
        if event.input.id == "docs-filter" and event.value != self._docs_filter:
            self._docs_filter = event.value
            self._render_docs()
        if event.input.id == "brain-filter" and event.value != self._brain_filter:
            self._brain_filter = event.value
            self._load_brain()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._select(None if event.option_id is None else str(event.option_id))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.screen.set_class(False, "-picker")
        self.query_one(Tabs).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Enter keeps the filter and hands the keys back to the queue: a letter typed afterwards
        # (a write key such as `m`) must reach the table, not the box.
        if event.input.id == "queue-filter":
            self._table("#queue-table").focus()
        if event.input.id == "docs-filter":
            self._docs_tree().focus()
        if event.input.id == "brain-filter":
            self._table("#brain-table").focus()

    @on(DataTable.RowSelected, "#queue-table")
    def _open_queue_phase(self, event: DataTable.RowSelected) -> None:
        key = str(event.row_key.value)
        if _is_header(key):
            self._refuse(actions.GROUP_HEADER)
            return
        self._open_phase(key)

    @on(DataTable.RowSelected, "#pending-table")
    def _open_pending_phase(self, event: DataTable.RowSelected) -> None:
        self._open_review_phase("#pending-table", event.row_key)

    @on(DataTable.RowSelected, "#verdicts-table")
    def _open_verdict_phase(self, event: DataTable.RowSelected) -> None:
        self._open_review_phase("#verdicts-table", event.row_key)

    def _open_review_phase(self, selector: str, row_key: RowKey) -> None:
        # Review rows carry their phase in the second column.
        self._open_phase(str(self._table(selector).get_row(row_key)[1]))

    def _open_phase(self, phase_id: str) -> None:
        if self.selected is None:
            return
        self.push_screen(
            PhaseScreen(
                self.selected, phase_id, theme=self.theme,
                ascii_only=self._appearance.ascii_only,
            ),
            callback=self._phase_closed,
        )  # fmt: skip

    def _phase_closed(self, phase_id: str | None) -> None:
        """`o` on the phase screen: the phase's document, in the Docs tab."""
        if phase_id is not None:
            self.query_one(TabbedContent).active = "docs"
            self._clear_docs_filter()
            self._load_docs(phase_id)

    # ── projects ──────────────────────────────────────────────────────────────────────────────

    def _load_projects(self) -> None:
        try:
            projects = overview.discover(self._state_dir, self._project_registry)
        except BifrostError as exc:
            self._post(self.notify, str(exc), severity="error")
            return
        self._post(self._show_projects, projects)

    def _show_projects(self, projects: list[overview.Project]) -> None:
        self.projects = projects
        self._projects_loaded = True
        options = self.query_one("#projects", OptionList)
        options.clear_options()
        for project in projects:
            prompt = project.name if project.has_db else f"{project.name}  (not initialized)"
            options.add_option(Option(prompt, id=project.id))
        if not projects:
            options.add_option(Option(NO_PROJECTS, disabled=True))
            for key in DATA_KEYS:
                self._settle(key, rows=0)
        index = self._preselected_index()
        if index is None and projects:
            index = 0
        if index is not None:
            options.highlighted = index

    def _preselected_index(self) -> int | None:
        if self._preselect is None:
            return None
        for index, project in enumerate(self.projects):
            if self._preselect in (project.id, project.name):
                return index
        return None

    def _select(self, project_id: str | None) -> None:
        project = next((p for p in self.projects if p.id == project_id), None)
        if project is self.selected:
            return
        self.selected = project
        self._generation += 1
        self._clear_refusal()
        self._data = load.TabData()
        self._last_id = None
        self._filter = ""
        self._clear_filter_box()
        self._clear_tables()
        self._reset_docs()
        self._set_link(False)
        self._render_strip(self.size.width)
        self._render_bridge()
        self._show_watch()
        if project is None:
            for key in DATA_KEYS:
                self._settle(key, rows=0)
            return
        for key in DATA_KEYS:
            self._set_state(key, LOADING)
        self._start_full_load()

    def _start_full_load(self) -> None:
        project = self.selected
        if project is None:
            return
        generation = self._generation
        self.run_worker(
            lambda: self._read_tabs(project, generation),
            thread=True, exclusive=True, group="tabs", exit_on_error=False,
        )  # fmt: skip

    def _read_tabs(self, project: overview.Project, generation: int) -> None:
        # The cursor is read before the tabs: an event that lands in between is shown and polled
        # again, never missed.
        try:
            last_id: int | None = overview.latest_event_id(project)
        except _UNREADABLE:
            last_id = None  # the poll seeds the cursor once the log is readable
        self._post(self._show_tabs, generation, load.load_tabs(project, now=self._clock()), last_id)

    def _show_tabs(self, generation: int, data: load.TabData, last_id: int | None) -> None:
        if generation != self._generation:
            return
        self._data = data
        self._last_id = last_id
        self._set_link(last_id is None)
        self._render_tabs(load.ALL_TABS)

    # ── live refresh ──────────────────────────────────────────────────────────────────────────

    def _post(self, fn: Callable[..., object], *args: object, **kwargs: object) -> None:
        """From a worker thread: run `fn` on the UI loop. A worker that finishes after the app has
        stopped (the owner quit during a merge) drops its message instead of raising."""
        try:
            self.call_from_thread(fn, *args, **kwargs)
        except RuntimeError:
            if self.is_running:
                raise

    def _tick_poll(self) -> None:
        worker = self._poll_worker
        if worker is not None and not worker.is_finished:
            return  # the last read has not come back yet: never two polls at once
        self._poll_worker = self._start_poll()

    def _start_poll(self) -> Worker[None] | None:
        project = self.selected
        if project is None or (self._last_id is None and not self._disconnected):
            return None  # the first read of this project is still running
        generation, last_id = self._generation, self._last_id
        return self.run_worker(
            lambda: self._poll_project(project, generation, last_id),
            thread=True, group="poll", exclusive=True, exit_on_error=False,
        )  # fmt: skip

    def _poll_project(
        self, project: overview.Project, generation: int, last_id: int | None
    ) -> None:
        try:
            poll = load.poll(project, last_id, now=self._clock())
        except _UNREADABLE:
            self._post(self._show_unreadable, generation)
            return
        self._post(self._apply_poll, generation, poll)

    def _show_unreadable(self, generation: int) -> None:
        if generation == self._generation:
            self._set_link(True)

    def _apply_poll(self, generation: int, poll: load.Poll) -> None:
        if generation != self._generation:
            return  # the project changed while the read ran
        if self._disconnected:
            self._set_link(False)
            self._start_full_load()  # the database is back: read all of it, not only this batch
            return
        self._last_id = poll.last_id
        if poll.data is not None:
            previous = self._data
            self._data = load.merge(self._data, poll.data, poll.tabs)
            self._render_tabs(poll.tabs)
            self._flash_if_news(previous)

    def _flash_if_news(self, previous: load.TabData) -> None:
        """Gjallarhorn: a review that was not waiting, or a phase that just merged, shimmers the bar
        once. Only in nordic, and never with reduced motion or animation level `none`."""
        if not norse.motion_allowed(
            self.theme,
            ascii_only=self._appearance.ascii_only,
            reduced_motion=self._appearance.reduced_motion,
            animation_level=self.animation_level,
        ):
            return
        news = norse.arrived(
            (review.review for review in previous.pending),
            (review.review for review in self._data.pending),
            norse.crossed_ids(previous.queue),
            norse.crossed_ids(self._data.queue),
        )
        if news:
            self.query_one(Bridge).sweep()

    async def poll_now(self) -> None:
        """One poll now, and wait for it. The timer runs the same poll every `poll_interval`."""
        self._tick_poll()
        worker = self._poll_worker
        if worker is not None:
            await worker.wait()

    def refresh_ages(self) -> None:
        """The 5 s tick: the relative ages of the agents, from the rows already on screen."""
        if self._data.agents:
            self._render_agents(self._data.agents, self._data.queue)
            if self._dash_active() and not self._dash_all:
                self._render_dash_stats(self._dash_read.stats if self._dash_read else ())

    def _set_link(self, disconnected: bool) -> None:
        self._disconnected = disconnected
        self.query_one("#link-state", Static).display = disconnected

    # ── rendering ─────────────────────────────────────────────────────────────────────────────

    def _setup_tables(self) -> None:
        self._table("#queue-table").add_columns("ID", "PHASE", "LANE", "STATUS", "AGENT")
        self._table("#pending-table").add_columns("REVIEW", "PHASE", "TITLE", "BY", "CRIT")
        self._setup_verdict_columns()
        self._table("#agents-table").add_columns("AGENT", "CLIENT", "AGE", "HOLDS")
        self._table("#memory-table").add_columns("TAG", "FACT", "ID")
        self._table("#events-table").add_columns("TIME", "AGENT", "KIND", "REF")
        self._table("#brain-table").add_columns("KIND", "TITLE")
        self._table("#dash-fronts-table").add_columns("FRONT", "PROGRESS", "LEFT", "WIP", "BLK", "OPEN")
        self._table("#dash-attn-table").add_columns("KIND", "ID", "DETAIL")
        self._table("#dash-stats-table").add_columns("AGENT", "ON", "MRG", "RET/P", "BLK")
        self._table("#dash-projects-table").add_columns(
            "PROJECT", "PROGRESS", "PEND", "APPR", "BLK", "ON", "EVENT"
        )
        self._docs_tree().show_root = False

    def _setup_verdict_columns(self) -> None:
        """Below 80 columns the MINOR count goes: the verdict table must fit the 60-column floor."""
        table = self._table("#verdicts-table")
        table.clear(columns=True)
        table.add_columns("REVIEW", "PHASE", "VERDICT", "AUTHOR", "REVIEWER", "BLOCKER", "MAJOR")
        if self._wide:
            table.add_column("MINOR")

    def _table(self, selector: str) -> DataTable[Text]:
        # Textual leaves DataTable's cell type unbound in `query_one`. Every cell this app writes is
        # a rich `Text`, so the type is named once, here.
        return cast("DataTable[Text]", self.query_one(selector, DataTable))

    def _clear_tables(self) -> None:
        for table_id in TABLE_IDS:
            self._table(f"#{table_id}").clear()

    def _clear_filter_box(self) -> None:
        box = self.query_one("#queue-filter", Input)
        box.value = ""
        box.display = False

    def _render_tabs(self, tabs: frozenset[str]) -> None:
        """Renders the tabs that changed, from the data on hand. Nothing here reads the database."""
        if "queue" in tabs:
            self._render_queue()
        if "queue" in tabs or "agents" in tabs:
            self._render_agents(self._data.agents, self._data.queue)  # HOLDS reads the queue
        if "reviews" in tabs:
            self._render_pending(self._data.pending)
            self._render_verdicts(self._data.verdicts)
        if "memory" in tabs:
            self._render_memory(self._data.memory)
        if "events" in tabs:
            self._render_events(self._data.events)
        if self._dash_active():
            self._render_dash()
        self._render_bridge()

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

    def _render_queue(self) -> None:
        """The queue in groups of next action: a header row per group, then its phases. A hidden
        group (merged, dropped) shows its header with the count and no phases until `h`."""
        table = self._table("#queue-table")
        ascii_only = self._appearance.ascii_only
        groups = fmt.filter_groups(
            fmt.order_queue(self._data.queue, self._data.queue_facts), self._filter
        )
        shown = 0
        fresh = table.row_count == 0  # the first rows of a project: the cursor starts on a phase
        with self._cursor_kept(table):
            table.clear()
            for group in groups:
                header = fmt.group_header(
                    themes.group_label(self.theme, group.key),
                    len(group.items),
                    hidden=group.hidden,
                    show_hidden=self._show_history,
                    wide=self._wide,
                    ascii_only=ascii_only,
                )
                table.add_row(
                    Text(header, style=_HEADER_STYLE),
                    Text(""),
                    Text(""),
                    Text(""),
                    Text(""),
                    key=_group_key(group.key),
                )
                if group.hidden and not self._show_history:
                    continue
                for item in group.items:
                    shown += 1
                    status = themes.status_cell(
                        themes.phase_status_key(item.status),
                        wide=self._wide,
                        ascii_only=ascii_only,
                    )
                    if item.status == "PR_OPEN":
                        tag = fmt.pr_label(item.pr_url)
                        if tag:
                            status = f"{status} {tag}"
                    title = item.title
                    if item.stacked_on and item.status not in ("MERGED", "DROPPED"):
                        arrow = "<-" if ascii_only else "↳"
                        title = f"{title} {arrow} {item.stacked_on}"
                    table.add_row(
                        Text(item.id),
                        Text(fmt.clip(title, _QUEUE_TITLE_WIDTH, ascii_only=ascii_only)),
                        Text(item.lane or "-"),
                        Text(status),
                        Text(item.agent or "-"),
                        key=item.id,
                    )
        if fresh and shown:
            self._start_on_first_phase(table)
        hint = None
        if self._data.queue and not shown:
            hint = self._nothing_shown_hint()
        self._settle("queue", rows=shown, hint=hint)

    def _start_on_first_phase(self, table: DataTable[Text]) -> None:
        for index, row in enumerate(table.ordered_rows):
            if not _is_header(str(row.key.value)):
                table.move_cursor(row=index)
                return

    def _nothing_shown_hint(self) -> str:
        if fmt.filter_queue(self._data.queue, self._filter):
            return "only merged, dropped or abandoned phases match: h shows them"
        return f"no phase matches {self._filter.strip()!r}; esc clears"

    def _render_pending(self, rows: tuple[overview.PendingReview, ...]) -> None:
        table = self._table("#pending-table")
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for review in rows:
                table.add_row(
                    Text(str(review.review)),
                    Text(review.phase),
                    Text(fmt.clip(review.title, _QUEUE_TITLE_WIDTH, ascii_only=ascii_only)),
                    Text(review.implemented_by),
                    Text(review.criticality),
                    key=f"p{review.review}",
                )
        self._settle("pending", rows=len(rows))

    def _render_verdicts(self, rows: tuple[overview.Verdict, ...]) -> None:
        table = self._table("#verdicts-table")
        ascii_only = self._appearance.ascii_only
        dimmed = Style(dim=True)  # no literal color: the words also say "(superseded)"
        with self._cursor_kept(table):
            table.clear()
            for verdict in rows:
                counts = fmt.count_findings(verdict.findings)
                status = themes.verdict_cell(
                    verdict.verdict,
                    superseded=verdict.superseded,
                    wide=self._wide,
                    ascii_only=ascii_only,
                )
                cells = (
                    str(verdict.review),
                    verdict.phase,
                    status,
                    verdict.implemented_by,
                    verdict.reviewer or "-",
                    *(str(counts[s]) for s in self._severities_shown()),
                )
                style = dimmed if verdict.superseded else Style.null()
                table.add_row(
                    *(Text(cell, style=style) for cell in cells), key=f"v{verdict.review}"
                )
        self._settle("verdicts", rows=len(rows))

    def _severities_shown(self) -> tuple[str, ...]:
        return fmt.SEVERITIES if self._wide else fmt.SEVERITIES[:-1]

    def _render_agents(
        self, agents: tuple[overview.AgentSession, ...], queue: tuple[overview.QueueItem, ...]
    ) -> None:
        table = self._table("#agents-table")
        now = self._clock()
        with self._cursor_kept(table):
            table.clear()
            for agent in agents:
                table.add_row(
                    Text(agent.agent),
                    Text(agent.client or "-"),
                    Text(fmt.humanize_age(now - agent.last_seen)),
                    Text(fmt.held_phase(agent.agent, queue) or "-"),
                    key=agent.session,
                )
        self._settle("agents", rows=len(agents))
        self._show_watch()

    def _render_memory(self, facts: tuple[overview.MemoryFact, ...]) -> None:
        table = self._table("#memory-table")
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for fact in facts:
                table.add_row(
                    Text(fact.tag or "general"),
                    Text(fmt.clip(fact.text, _MEMORY_TEXT_WIDTH, ascii_only=ascii_only)),
                    Text(fact.id),
                    key=fact.id,
                )
        repo_known = self.selected is None or self.selected.repo is not None
        self._settle("memory", rows=len(facts), hint=None if repo_known else REPO_UNKNOWN)

    def _render_events(self, events: tuple[overview.Event, ...]) -> None:
        table = self._table("#events-table")
        with self._cursor_kept(table, follow_tail=True):
            table.clear()
            for event in events:
                table.add_row(
                    Text(fmt.clock(event.ts)),
                    Text(event.agent or "-"),
                    Text(event.kind),
                    Text(event.ref or "-"),
                    key=str(event.id),
                )
        self._settle("events", rows=len(events))
        self._render_strip(self.size.width)

    def _settle(self, key: str, *, rows: int, hint: str | None = None) -> None:
        """The one place that decides a tab's message: no project, not initialized, an error,
        nothing when there are rows, the hint for this tab, then the empty text."""
        if key == "queue":
            self._queue_empty = (
                rows == 0
                and hint is None
                and self.selected is not None
                and self.selected.has_db
                and "queue" not in self._data.errors
            )
            self._sync_art(self.size.width, self.size.height)
        if self.selected is None:
            self._set_state(key, self._no_selection_text())
        elif key in DATABASE_KEYS and not self.selected.has_db:
            self._set_state(key, NOT_INITIALIZED)
        elif key in self._data.errors:
            self._set_state(key, f"error: {self._data.errors[key]}", error=True)
        elif rows:
            self._set_state(key, None)
        else:
            self._set_state(key, hint or _EMPTY[key])

    def _no_selection_text(self) -> str:
        if not self._projects_loaded:
            return LOADING
        return NO_PROJECTS if not self.projects else NO_SELECTION

    def _set_state(self, key: str, text: str | None, *, error: bool = False) -> None:
        widget = self.query_one(f"#{key}-state", Static)
        widget.display = text is not None
        widget.update(Text(text or ""))
        widget.set_class(error, "-error")

    # ── writes: claim, grant, ack, plan sync ──────────────────────────────────────────────────

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """A write key is always offered, so a key pressed on the wrong tab says where it works
        (`_on_its_tab`). It never runs over another screen: a disabled key would be silent. The
        Docs keys are offered only on the Docs tab."""
        if action in _DOCS_ACTIONS:
            return self._docs_active() and len(self.screen_stack) == 1
        if action in ("toggle_history", "open_dash"):
            return len(self.screen_stack) == 1
        if action not in _WRITE_TAB:
            return super().check_action(action, parameters)
        return len(self.screen_stack) == 1

    def _active_tab(self) -> str | None:
        try:
            return self.query_one(TabbedContent).active
        except NoMatches:
            return None

    def _phase_under_cursor(self, empty_reason: str) -> str | None:
        """The phase id of the highlighted queue row. Refused with a reason when the queue has no
        row (`empty_reason`) or when the row is a group header."""
        table = self._table("#queue-table")
        if not 0 <= table.cursor_row < table.row_count:
            self._refuse(empty_reason)
            return None
        key = str(table.ordered_rows[table.cursor_row].key.value)
        if _is_header(key):
            self._refuse(actions.GROUP_HEADER)
            return None
        return key

    def _cursor_cells(self, selector: str) -> list[str] | None:
        """The highlighted row of a table as text cells, or None when the table has no row."""
        table = self._table(selector)
        if not 0 <= table.cursor_row < table.row_count:
            return None
        row = table.ordered_rows[table.cursor_row]
        return [str(cell.plain) for cell in table.get_row(row.key)]

    def _refuse(self, reason: str) -> None:
        """A key that cannot run says why: in the line above the footer and as a warning."""
        line = self.query_one("#action-state", Static)
        line.update(Text(reason))
        line.display = True
        self.notify(reason, severity="warning")

    def _clear_refusal(self) -> None:
        self.query_one("#action-state", Static).display = False

    def _on_its_tab(self, action: str) -> bool:
        """True when the write key belongs to the active tab; otherwise it says where it works."""
        tab_id = _WRITE_TAB[action]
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
                lambda: actions.claim(project.db, agent, review, opener=self._opener),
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

    def _queue_status(self, phase: str) -> str:
        for item in self._data.queue:
            if item.id == phase:
                return item.status
        return "unknown"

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

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """A worker that raised does not exit the app: its group decides what the owner sees, and
        the app stays up with the error on screen."""
        if event.state is not WorkerState.ERROR:
            return
        # Textual types `StateChanged.worker` as a bare `Worker`: the one read that is untyped.
        failed = event.worker  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
        message = str(failed.error)
        group = failed.group
        if group == "tabs":
            for key in DATA_KEYS:
                self._set_state(key, f"error: {message}", error=True)
        elif group == "write":
            self._write_failed(message)
        else:
            self.notify(f"{group} failed: {message}", title="bifrost", severity="error")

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

    # ── docs tab: files, read in workers, never the database ─────────────────────────────────

    def _docs_active(self) -> bool:
        return self._active_tab() == "docs"

    def _docs_tree(self) -> Tree[overview.Doc | None]:
        # The tree's node data is a document or nothing (a group); typed once, here.
        return cast("Tree[overview.Doc | None]", self.query_one("#docs-tree", Tree))

    def _reset_docs(self) -> None:
        """A new project: the documents are read again when the Docs tab is shown."""
        self._docs = None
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
        self._reset_brain()

    def _brain_active(self) -> bool:
        return self._active_tab() == "brain"

    def _reset_brain(self) -> None:
        self._brain = None
        self._dash_read = None
        if self._dash_active():
            self._render_dash()
            self._load_dash()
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

    @on(TabbedContent.TabActivated, "#tabs")
    def _tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == "docs" and self._docs is None:
            self._load_docs()
        if event.pane.id == "brain" and self._brain is None:
            self._load_brain()
        if event.pane.id == "dash":
            self._render_dash()
            if self._dash_read is None:
                self._load_dash()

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

    def _read_brain(  # noqa: PLR0913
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
                f"{tag}{hit.title}", _DOC_TITLE_WIDTH, ascii_only=self._appearance.ascii_only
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

    def action_toggle_brain_scope(self) -> None:
        if self._dash_active():
            self._dash_all = not self._dash_all
            self._render_dash()
            self._table("#dash-projects-table" if self._dash_all else "#dash-attn-table").focus()
            if self._dash_all and self._dash_projects is None:
                self._load_dash()
            return
        if not self._brain_active():
            return
        self._brain_all = not self._brain_all
        self._load_brain()

    def action_cycle_brain_kind(self) -> None:
        if not self._brain_active():
            return
        order: tuple[str | None, ...] = (None, *brain.KINDS)
        idx = order.index(self._brain_kind) if self._brain_kind in order else 0
        self._brain_kind = order[(idx + 1) % len(order)]
        self._load_brain()

    def _load_docs(self, phase_id: str | None = None) -> None:
        project = self.selected
        if project is None:
            return
        generation = self._generation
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
                title = fmt.clip(
                    doc.title, _DOC_TITLE_WIDTH, ascii_only=self._appearance.ascii_only
                )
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

    def _select_doc_node(self, doc: overview.Doc) -> None:
        tree = self._docs_tree()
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

    def action_reload_docs(self) -> None:
        if self._docs_active() and self.selected is not None:
            self._load_docs()
        elif self._brain_active():
            self._load_brain(force_reindex=True)
        elif self._dash_active():
            self._load_dash()

    def action_open_dash(self) -> None:
        self.query_one(TabbedContent).active = "dash"
        self._render_dash()
        if self._dash_read is None:
            self._load_dash()
        target = "#dash-projects-table" if self._dash_all else "#dash-attn-table"
        self._table(target).focus()

    def _dash_active(self) -> bool:
        return self._active_tab() == "dash"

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

    @on(DataTable.RowSelected, "#dash-projects-table")
    def _open_dash_project(self, event: DataTable.RowSelected) -> None:
        slug = str(event.row_key.value)
        for index, project in enumerate(self.projects):
            if project.name == slug:
                options = self.query_one("#projects", OptionList)
                options.highlighted = index
                self._select(project.name)
                self.query_one(TabbedContent).active = "queue"
                self._table("#queue-table").focus()
                return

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

    # ── theme and size ────────────────────────────────────────────────────────────────────────

    def _relabel(self) -> None:
        name = self.theme
        ascii_only = self._appearance.ascii_only

        def frame(panel: str) -> str:
            return norse.frame_title(panel, themes.label(name, panel), name, ascii_only=ascii_only)

        self._apply_look(self.size.width, self.size.height)
        self.query_one("#projects", OptionList).border_title = frame("projects")
        tabs = self.query_one(TabbedContent)
        for key in TABS:
            tabs.get_tab(key).label = themes.label(name, key)
            self.query_one(f"#{key}-pane").border_title = frame(key)
        self.query_one("#pending-heading", Static).update(Text(themes.label(name, "waiting")))
        self.query_one("#verdicts-heading", Static).update(Text(themes.label(name, "verdicts")))
        self.query_one("#event-strip", Static).border_title = frame("events")
        self._show_watch()
        self._render_bridge()
        for screen in self.screen_stack:
            if isinstance(screen, PhaseScreen):
                screen.relabel(name)

    def _apply_look(self, width: int, height: int) -> None:
        """The screen classes and the header title of the Norse effects, from the theme and size."""
        name = self.theme
        ascii_only = self._appearance.ascii_only
        nordic = norse.is_nordic(name, ascii_only=ascii_only)
        self.screen.set_class(nordic, "-nordic")
        self.screen.set_class(nordic and norse.fits(width, height, norse.FRAMES_FROM), "-frames")
        self.title = norse.header_title(name, ascii_only=ascii_only, width=width)
        self._sync_art(width, height)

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

    def _sync_size(self, width: int, height: int) -> None:
        self.screen.set_class(width < MIN_WIDTH or height < MIN_HEIGHT, "-too-small")
        narrow = width < WIDE_FROM
        self.screen.set_class(narrow, "-narrow")
        if not narrow:
            self.screen.set_class(False, "-picker")
        self.screen.set_class(width < STRIP_FROM, "-no-strip")
        self._render_strip(width)
        wide = not narrow
        if wide != self._wide:
            self._wide = wide
            self._render_queue()
            self._setup_verdict_columns()
            self._render_verdicts(self._data.verdicts)
        self._apply_look(width, height)


def _group_key(key: str) -> str:
    return _GROUP_KEY_PREFIX + key


def _is_header(row_key: str) -> bool:
    return row_key.startswith(_GROUP_KEY_PREFIX)


def _key_tabs(action: str) -> str:
    tab = _WRITE_TAB.get(action) or _VIEW_TABS.get(action)
    return tab or "all tabs"


def run_tui(
    *,
    appearance: Appearance,
    project: str | None = None,
    state_root: Path | None = None,
    registry: Path | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> None:
    BifrostApp(
        state_root=state_root,
        registry=registry,
        appearance=appearance,
        project=project,
        poll_interval=poll_interval,
    ).run()
