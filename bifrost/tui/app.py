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

import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar, cast

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    OptionList,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
)
from textual.widgets.data_table import RowKey
from textual.widgets.option_list import Option
from textual.worker import Worker

from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import format as fmt
from bifrost.tui import load, themes
from bifrost.tui.screens import PhaseScreen
from bifrost.tui.themes import DEFAULT_POLL_INTERVAL, NEUTRAL, NORDIC, Appearance

MIN_WIDTH = 60
MIN_HEIGHT = 16
WIDE_FROM = 80  # below this the project list is a picker (`p`) and statuses show the glyph only
STRIP_FROM = 100  # below this the event strip is hidden; the Events tab stays
STRIP_PADDING = 2  # the strip's side padding, in cells
AGE_TICK_SECONDS = 5.0  # relative ages refresh on this tick, from the rows already read
TOO_SMALL = f"terminal too small (needs {MIN_WIDTH}x{MIN_HEIGHT})"
TABS = ("queue", "reviews", "agents", "memory", "events")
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
REPO_UNKNOWN = (
    "repository path is unknown: add it under [projects.<id>] in ~/.config/bifrost/projects.toml"
)
NO_PROJECTS = "no projects on this machine"
NO_SELECTION = "pick a project on the left (enter)"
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


class BifrostApp(App[None]):
    TITLE = "bifrost"
    CSS_PATH = "tui.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("t", "toggle_theme", "theme"),
        Binding("p", "toggle_picker", "projects"),
        Binding("slash", "filter", "filter"),
        Binding("escape", "clear_filter", "clear", show=False),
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
    ) -> None:
        super().__init__()
        self._state_dir = state_root
        self._project_registry = registry
        self._appearance = appearance
        self._preselect = project
        self._poll_interval = poll_interval
        self._clock = clock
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
        for theme in themes.build_textual_themes():
            self.register_theme(theme)
        self.theme = appearance.theme

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="body"):
            yield OptionList(id="projects")
            with TabbedContent(id="tabs"):
                with (
                    TabPane(themes.label(self.theme, "queue"), id="queue"),
                    Vertical(classes="pane"),
                ):
                    yield Static("", id="queue-state", classes="state")
                    yield Input(placeholder="filter: id, title or lane", id="queue-filter")
                    yield DataTable(id="queue-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "reviews"), id="reviews"),
                    VerticalScroll(classes="pane"),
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
                    Vertical(classes="pane"),
                ):
                    yield Static("", id="agents-state", classes="state")
                    yield DataTable(id="agents-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "memory"), id="memory"),
                    Vertical(classes="pane"),
                ):
                    yield Static("", id="memory-state", classes="state")
                    yield DataTable(id="memory-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "events"), id="events"),
                    Vertical(classes="pane"),
                ):
                    yield Static("", id="events-state", classes="state")
                    yield DataTable(id="events-table", cursor_type="row")
        yield Static(DISCONNECTED, id="link-state")
        yield Static("", id="event-strip")
        yield Static(TOO_SMALL, id="too-small")
        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self._relabel()
        self._sync_size(self.size.width, self.size.height)
        self.run_worker(self._load_projects, thread=True, exclusive=True, group="projects")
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

    def action_toggle_picker(self) -> None:
        if self.screen.has_class("-narrow"):
            self.screen.set_class(not self.screen.has_class("-picker"), "-picker")

    def action_filter(self) -> None:
        self.query_one(TabbedContent).active = "queue"
        box = self.query_one("#queue-filter", Input)
        box.display = True
        box.focus()

    def action_clear_filter(self) -> None:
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

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._select(None if event.option_id is None else str(event.option_id))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.screen.set_class(False, "-picker")
        self.query_one(Tabs).focus()

    @on(DataTable.RowSelected, "#queue-table")
    def _open_queue_phase(self, event: DataTable.RowSelected) -> None:
        self._open_phase(str(event.row_key.value))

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
            )
        )  # fmt: skip

    # ── projects ──────────────────────────────────────────────────────────────────────────────

    def _load_projects(self) -> None:
        try:
            projects = overview.discover(self._state_dir, self._project_registry)
        except BifrostError as exc:
            self.call_from_thread(self.notify, str(exc), severity="error")
            return
        self.call_from_thread(self._show_projects, projects)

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
        self._data = load.TabData()
        self._last_id = None
        self._filter = ""
        self._clear_filter_box()
        self._clear_tables()
        self._set_link(False)
        self._render_strip(self.size.width)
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
            thread=True, exclusive=True, group="tabs",
        )  # fmt: skip

    def _read_tabs(self, project: overview.Project, generation: int) -> None:
        # The cursor is read before the tabs: an event that lands in between is shown and polled
        # again, never missed.
        try:
            last_id: int | None = overview.latest_event_id(project)
        except _UNREADABLE:
            last_id = None  # the poll seeds the cursor once the log is readable
        self.call_from_thread(self._show_tabs, generation, load.load_tabs(project), last_id)

    def _show_tabs(self, generation: int, data: load.TabData, last_id: int | None) -> None:
        if generation != self._generation:
            return
        self._data = data
        self._last_id = last_id
        self._set_link(last_id is None)
        self._render_tabs(load.ALL_TABS)

    # ── live refresh ──────────────────────────────────────────────────────────────────────────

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
            thread=True, group="poll", exclusive=True,
        )  # fmt: skip

    def _poll_project(
        self, project: overview.Project, generation: int, last_id: int | None
    ) -> None:
        try:
            poll = load.poll(project, last_id)
        except _UNREADABLE:
            self.call_from_thread(self._show_unreadable, generation)
            return
        self.call_from_thread(self._apply_poll, generation, poll)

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
            self._data = load.merge(self._data, poll.data, poll.tabs)
            self._render_tabs(poll.tabs)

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

    def _set_link(self, disconnected: bool) -> None:
        self._disconnected = disconnected
        self.query_one("#link-state", Static).display = disconnected

    # ── rendering ─────────────────────────────────────────────────────────────────────────────

    def _setup_tables(self) -> None:
        self._table("#queue-table").add_columns("ID", "PHASE", "LANE", "STATUS", "AGENT")
        self._table("#pending-table").add_columns("REVIEW", "PHASE", "TITLE", "BY", "CRIT")
        self._table("#verdicts-table").add_columns(
            "REVIEW", "PHASE", "VERDICT", "BY", "BLOCKER", "MAJOR", "MINOR"
        )
        self._table("#agents-table").add_columns("AGENT", "CLIENT", "AGE", "HOLDS")
        self._table("#memory-table").add_columns("TAG", "FACT", "ID")
        self._table("#events-table").add_columns("TIME", "AGENT", "KIND", "REF")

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
        table = self._table("#queue-table")
        visible = fmt.filter_queue(self._data.queue, self._filter)
        ascii_only = self._appearance.ascii_only
        with self._cursor_kept(table):
            table.clear()
            for item in visible:
                status = themes.status_cell(
                    themes.phase_status_key(item.status), wide=self._wide, ascii_only=ascii_only
                )
                table.add_row(
                    Text(item.id),
                    Text(fmt.clip(item.title, _QUEUE_TITLE_WIDTH, ascii_only=ascii_only)),
                    Text(item.lane or "-"),
                    Text(status),
                    Text(item.agent or "-"),
                    key=item.id,
                )
        hint = None
        if self._data.queue and not visible:
            hint = f"no phase matches {self._filter.strip()!r}; esc clears"
        self._settle("queue", rows=len(visible), hint=hint)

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
        with self._cursor_kept(table):
            table.clear()
            for verdict in rows:
                counts = fmt.count_findings(verdict.findings)
                status = themes.status_cell(verdict.verdict, wide=self._wide, ascii_only=ascii_only)
                table.add_row(
                    Text(str(verdict.review)),
                    Text(verdict.phase),
                    Text(status),
                    Text(verdict.implemented_by),
                    *(Text(str(counts[s])) for s in fmt.SEVERITIES),
                    key=f"v{verdict.review}",
                )
        self._settle("verdicts", rows=len(rows))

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

    # ── theme and size ────────────────────────────────────────────────────────────────────────

    def _relabel(self) -> None:
        name = self.theme
        self.title = themes.app_title(name, ascii_only=self._appearance.ascii_only)
        self.query_one("#projects", OptionList).border_title = themes.label(name, "projects")
        tabs = self.query_one(TabbedContent)
        for key in TABS:
            tabs.get_tab(key).label = themes.label(name, key)
        self.query_one("#pending-heading", Static).update(Text(themes.label(name, "waiting")))
        self.query_one("#verdicts-heading", Static).update(Text(themes.label(name, "verdicts")))
        self.query_one("#event-strip", Static).border_title = themes.label(name, "events")
        for screen in self.screen_stack:
            if isinstance(screen, PhaseScreen):
                screen.relabel(name)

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
