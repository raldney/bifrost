"""Projects, the first read of a project and the live poll. Every read runs in a thread worker;
the UI loop only renders the result, and a result for another project is dropped."""

from textual import on
from textual.widgets import DataTable, OptionList, TabbedContent
from textual.widgets.option_list import Option
from textual.worker import Worker

from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import load, norse
from bifrost.tui.base import DATA_KEYS, LOADING, NEW_PROJECT_HINT, NO_PROJECTS, UNREADABLE
from bifrost.tui.brain_tab import BrainMixin
from bifrost.tui.bridge import Bridge
from bifrost.tui.clients_tab import ClientsMixin
from bifrost.tui.dash_tab import DashMixin
from bifrost.tui.docs_tab import DocsMixin
from bifrost.tui.live_tab import LiveTabMixin


class LiveMixin(DocsMixin, BrainMixin, DashMixin, ClientsMixin, LiveTabMixin):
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
            options.add_option(Option(NEW_PROJECT_HINT, disabled=True))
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
        self._reset_brain()
        self._reset_dash()
        self._reset_clients()
        self._reset_live()
        self._set_link(False)
        self._render_strip(self.size.width)
        self._render_bridge()
        self._show_watch()
        self._refresh_footer()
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
        except UNREADABLE:
            last_id = None  # the poll seeds the cursor once the log is readable
        self._post(self._show_tabs, generation, load.load_tabs(project, now=self._clock()), last_id)

    def _show_tabs(self, generation: int, data: load.TabData, last_id: int | None) -> None:
        if generation != self._generation:
            return
        self._data = data
        self._last_id = last_id
        self._set_link(last_id is None)
        self._render_tabs(load.ALL_TABS)

    def _tick_poll(self) -> None:
        if self._live_active() and self.selected is not None:
            self._load_live(quiet=True)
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
        except UNREADABLE:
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
