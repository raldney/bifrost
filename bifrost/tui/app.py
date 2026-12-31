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

from pathlib import Path
from typing import ClassVar

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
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
from textual.widgets.data_table import RowKey
from textual.worker import Worker, WorkerState

from bifrost import core
from bifrost.tui import actions, load, norse, themes
from bifrost.tui import format as fmt
from bifrost.tui.base import DATA_KEYS, WRITE_TAB
from bifrost.tui.bridge import Bridge
from bifrost.tui.screens import AgentScreen, HelpScreen, PhaseScreen
from bifrost.tui.tables import is_header
from bifrost.tui.themes import DEFAULT_POLL_INTERVAL, NEUTRAL, NORDIC, Appearance
from bifrost.tui.widgets import Table
from bifrost.tui.writes import WritesMixin

MIN_WIDTH = 60
MIN_HEIGHT = 16
WIDE_FROM = 80  # below this the project list is a picker (`p`) and statuses show the glyph only
STRIP_FROM = 100  # below this the event strip is hidden; the Events tab stays
AGE_TICK_SECONDS = 5.0  # relative ages refresh on this tick, from the rows already read
TOO_SMALL = f"terminal too small (needs {MIN_WIDTH}x{MIN_HEIGHT})"
TABS = ("queue", "reviews", "agents", "memory", "events", "docs", "brain", "dash", "live")
# Keys that belong to one tab without a write (for the help screen).
_VIEW_TABS: dict[str, str] = {
    "filter": "queue, docs, brain",
    "clear_filter": "queue, docs, brain",
    "reload_docs": "docs, brain, dash, agents, live",
    "jump_to_queue": "docs",
    "toggle_history": "queue",
    "new_brain_note": "all tabs, phase",
    "toggle_brain_scope": "brain, dash, live",
    "cycle_brain_kind": "brain",
    "open_dash": "all tabs",
    "open_live": "all tabs",
}
_RELOAD_TABS = frozenset({"docs", "brain", "dash", "agents", "live"})  # where `r` reads again
DISCONNECTED = "disconnected: the state database cannot be read; retrying"


class BifrostApp(WritesMixin):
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
        Binding("l", "open_live", "live"),
        Binding("n", "new_brain_note", "new note"),
        Binding("v", "toggle_brain_scope", "all/proj"),
        Binding("i", "cycle_brain_kind", "kind"),
        Binding("c", "claim", "claim"),
        Binding("g", "grant", "grant"),
        Binding("k", "ack", "ack"),
        Binding("s", "plan_sync", "sync"),
        Binding("P", "pr_sync", "pr sync", show=False),
        Binding("S", "start_phase", "start"),
        Binding("m", "merge", "merge"),
        Binding("R", "reject", "reject"),
        Binding("a", "abandon", "abandon"),
        # Not in the footer, which is full: the Agents tab shows these two next to its clients.
        Binding("o", "connect", "connect a client", show=False),
        Binding("x", "disconnect", "disconnect a client", show=False),
        Binding("N", "new_project", "new project from a task", show=False),
        Binding("question_mark", "help", "help"),
        Binding("q", "quit", "quit"),
    ]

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
                    yield Table(id="queue-table", cursor_type="row")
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
                    yield Table(id="pending-table", cursor_type="row")
                    yield Static(
                        themes.label(self.theme, "verdicts"),
                        id="verdicts-heading",
                        classes="heading",
                    )
                    yield Static("", id="verdicts-state", classes="state")
                    yield Table(id="verdicts-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "agents"), id="agents"),
                    Vertical(classes="pane", id="agents-pane"),
                ):
                    yield Static("", id="agents-state", classes="state")
                    yield Table(id="agents-table", cursor_type="row")
                    yield Static("MCP CLIENTS", id="clients-heading", classes="heading")
                    yield Static("", id="clients-state", classes="state")
                    yield Table(id="clients-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "memory"), id="memory"),
                    Vertical(classes="pane", id="memory-pane"),
                ):
                    yield Static("", id="memory-state", classes="state")
                    yield Table(id="memory-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "events"), id="events"),
                    Vertical(classes="pane", id="events-pane"),
                ):
                    yield Static("", id="events-state", classes="state")
                    yield Table(id="events-table", cursor_type="row")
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
                        yield Table(id="brain-table", cursor_type="row")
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
                        yield Static(
                            "FRONTS · REMAINING", id="dash-fronts-heading", classes="heading"
                        )
                        yield Table(id="dash-fronts-table", cursor_type="row")
                    with Horizontal(id="dash-body"):
                        with Vertical(id="dash-left"):
                            yield Static(
                                "NEEDS ATTENTION", id="dash-attn-heading", classes="heading"
                            )
                            yield Table(id="dash-attn-table", cursor_type="row")
                        with Vertical(id="dash-right"):
                            yield Static(
                                "AGENTS & STATS", id="dash-stats-heading", classes="heading"
                            )
                            yield Table(id="dash-stats-table", cursor_type="row")
                    yield Table(id="dash-projects-table", cursor_type="row")
                with (
                    TabPane(themes.label(self.theme, "live"), id="live"),
                    Vertical(classes="pane", id="live-pane"),
                ):
                    yield Static("", id="live-state", classes="state")
                    with Vertical(id="live-worktrees"):
                        yield Static(
                            "ACTIVE WORKTREES", id="live-wt-heading", classes="heading"
                        )
                        yield Table(id="live-wt-table", cursor_type="row")
                        yield Static("", id="live-wt-detail")
                    with Vertical(id="live-logs"):
                        yield Static("LIVE LOG", id="live-log-heading", classes="heading")
                        yield RichLog(id="live-log-view", wrap=True, markup=False, max_lines=500)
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
        rows.append(("enter", "open the selected agent's review outcomes", "agents, dash"))
        rows.append(("enter", "show the selected document", "docs"))
        rows.append(("n", "new note for the phase", "phase"))
        rows.append(("S", "start ready phase manually (bypasses max_agents)", "phase"))
        rows.append(("R", "reject phase back to work queue", "phase"))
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
        if is_header(key):
            self._refuse(actions.GROUP_HEADER)
            return
        self._open_phase(key)

    @on(DataTable.RowSelected, "#pending-table")
    def _open_pending_phase(self, event: DataTable.RowSelected) -> None:
        self._open_review_phase("#pending-table", event.row_key)

    @on(DataTable.RowSelected, "#verdicts-table")
    def _open_verdict_phase(self, event: DataTable.RowSelected) -> None:
        self._open_review_phase("#verdicts-table", event.row_key)

    @on(DataTable.RowSelected, "#live-wt-table")
    def _open_live_phase(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is not None:
            self._open_phase(str(event.row_key.value))

    @on(DataTable.RowSelected, "#agents-table")
    def _open_session_agent(self, event: DataTable.RowSelected) -> None:
        row = self._table("#agents-table").get_row(event.row_key)
        if row:
            self._open_agent(str(row[0].plain))

    @on(DataTable.RowSelected, "#dash-stats-table")
    def _open_dash_agent(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is not None:
            self._open_agent(str(event.row_key.value))

    def _open_agent(self, agent: str) -> None:
        if self.selected is None or not agent:
            return
        self.push_screen(AgentScreen(self.selected, agent))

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
                on_note_saved=self._load_brain,
                on_state_changed=lambda: self._reload(load.ALL_TABS),
                opener=self._opener,
            ),
            callback=self._phase_closed,
        )  # fmt: skip

    def _phase_closed(self, phase_id: str | None) -> None:
        """`o` on the phase screen: the phase's document, in the Docs tab."""
        if phase_id is not None:
            self.query_one(TabbedContent).active = "docs"
            self._clear_docs_filter()
            self._load_docs(phase_id)

    def _selected_queue_phase(self) -> tuple[str, str] | None:
        """`(phase_id, status)` of the highlighted queue row, or None on empty/header."""
        try:
            table = self._table("#queue-table")
        except Exception:
            return None
        if not 0 <= table.cursor_row < table.row_count:
            return None
        key = str(table.ordered_rows[table.cursor_row].key.value)
        if is_header(key):
            return None
        return key, self._queue_status(key)

    def _has_cursor_row(self, selector: str) -> bool:
        try:
            table = self._table(selector)
        except Exception:
            return False
        return 0 <= table.cursor_row < table.row_count

    def _can_add_note(self, tab: str | None) -> bool:
        if tab == "queue":
            return self._selected_queue_phase() is not None
        if tab == "live":
            return bool(self._live_note_context()[0])
        if tab == "reviews":
            return bool(self._reviews_note_context()[0])
        if tab == "brain":
            return self._brain is None or self._brain.state == "ok"
        return False

    def _check_view_action(self, action: str, tab: str | None) -> bool | None:
        proj = self.selected
        has_db = proj is not None and proj.has_db
        has_repo = proj is not None and proj.repo is not None
        rules: dict[str, bool] = {
            "toggle_theme": not self._appearance.forced,
            "toggle_picker": self.screen.has_class("-narrow"),
            "filter": tab in ("queue", "docs", "brain"),
            "clear_filter": tab in ("queue", "docs", "brain"),
            "jump_to_queue": tab == "docs" and bool(self._doc_shown and self._doc_shown.phases),
            "reload_docs": tab in _RELOAD_TABS and (tab != "docs" or has_repo),
            "toggle_history": tab == "queue" and has_db,
            "open_dash": tab != "dash",
            "open_live": tab != "live",
            "new_brain_note": self._can_add_note(tab),
            "toggle_brain_scope": tab in ("brain", "dash", "live"),
            "cycle_brain_kind": tab == "brain",
        }
        return rules.get(action)

    def _is_ready_phase(self, phase_id: str, status: str) -> bool:
        if status == "ABANDONED":
            return True
        if status != "OPEN":
            return False
        statuses = {item.id: item.status for item in self._data.queue}
        for before, after in self._data.queue_facts.blocks:
            if after == phase_id and statuses.get(before) not in ("MERGED", "DROPPED"):
                return False
        return True

    def _check_queue_write(self, action: str, *, has_repo: bool) -> bool:
        sel = self._selected_queue_phase()
        if sel is None:
            return False
        phase_id, status = sel
        return {
            "start_phase": has_repo and self._is_ready_phase(phase_id, status),
            "merge": has_repo and status == "APPROVED",
            "reject": status in core.REJECTABLE_STATUSES,
            "abandon": status in ("OPEN", "ABANDONED", "CHANGES_REQUESTED", "BLOCKED"),
            "grant": has_repo and status not in ("MERGED", "DROPPED"),
        }.get(action, False)

    def _check_write_action(self, action: str, tab: str | None) -> bool:
        proj = self.selected
        has_db = proj is not None and proj.has_db
        has_repo = proj is not None and proj.repo is not None
        if action in ("start_phase", "merge", "reject", "abandon", "grant"):
            return tab == "queue" and has_db and self._check_queue_write(action, has_repo=has_repo)
        if action in ("connect", "disconnect"):
            row = self._client_under_cursor() if tab == "agents" and has_repo else None
            return row is not None and row.installed
        return {
            "new_project": True,
            "claim": tab == "reviews" and has_db and self._has_cursor_row("#pending-table"),
            "ack": tab == "reviews" and has_db and self._has_cursor_row("#verdicts-table"),
            "plan_sync": tab in ("queue", "docs") and has_db and has_repo,
            "pr_sync": has_db and has_repo,
        }.get(action, False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Only actions that can actually run in the current tab and selection are enabled and
        shown in the footer. Nothing on the main screen runs while another screen is on top."""
        if len(self.screen_stack) != 1:
            if action == "toggle_theme":
                return not self._appearance.forced
            if action in WRITE_TAB or action in _VIEW_TABS or action == "toggle_picker":
                return False
            return super().check_action(action, parameters)
        tab = self._active_tab()
        view_ok = self._check_view_action(action, tab)
        if view_ok is not None:
            return view_ok
        if action in WRITE_TAB:
            return self._check_write_action(action, tab)
        return super().check_action(action, parameters)

    @on(DataTable.RowHighlighted, "#queue-table")
    @on(DataTable.RowHighlighted, "#pending-table")
    @on(DataTable.RowHighlighted, "#verdicts-table")
    @on(DataTable.RowHighlighted, "#clients-table")
    def _row_highlighted_refresh_footer(self, _event: DataTable.RowHighlighted) -> None:
        self._refresh_footer()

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
        elif group == "docs":
            self._docs_loading = False
            self._set_state("docs", f"error: {message}", error=True)
        elif group == "live":
            self._live_loading = False
            self.query_one("#live-state", Static).update(f"error: {message}")
        elif group == "write":
            self._write_failed(message)
        elif group == "side-write":
            self._finish_side_write(None, message)
        else:
            self.notify(f"{group} failed: {message}", title="bifrost", severity="error")

    @on(TabbedContent.TabActivated, "#tabs")
    def _tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if event.pane.id == "docs" and self._docs is None and not self._docs_loading:
            self._load_docs()
        if event.pane.id == "brain" and self._brain is None:
            self._load_brain()
        if event.pane.id == "agents" and self._clients is None and not self._clients_loading:
            self._load_clients()
        if event.pane.id == "dash":
            self._render_dash()
            if self._dash_read is None:
                self._load_dash()
        if event.pane.id == "live":
            self._render_live()
            self._load_live()
        self._refresh_footer()

    def action_toggle_brain_scope(self) -> None:
        """`v`: this project or all of them (Dash/Brain), or switch log source on Live."""
        if self._dash_active():
            self._toggle_dash_scope()
        elif self._brain_active():
            self._toggle_brain_scope()
        elif self._live_active():
            self._cycle_live_source()

    def action_reload_docs(self) -> None:
        if self._docs_active() and self.selected is not None:
            self._load_docs()
        elif self._brain_active():
            self._load_brain(force_reindex=True)
        elif self._dash_active():
            self._load_dash()
        elif self._active_tab() == "agents":
            self._load_clients()
        elif self._live_active():
            self._load_live()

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
        self._refresh_footer()


def _key_tabs(action: str) -> str:
    tab = WRITE_TAB.get(action) or _VIEW_TABS.get(action)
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
