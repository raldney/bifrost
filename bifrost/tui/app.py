"""The Textual app: projects on the left, five tabs on the right, footer with key hints.

Screens are placeholders until T3; the data is read by `overview` in a thread, never on the UI loop.
"""

from pathlib import Path
from typing import ClassVar

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal
from textual.widgets import Footer, Header, OptionList, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option

from bifrost import overview
from bifrost.errors import BifrostError
from bifrost.tui import themes
from bifrost.tui.themes import NEUTRAL, NORDIC, Appearance

MIN_WIDTH = 60
MIN_HEIGHT = 16
TOO_SMALL = f"terminal too small (needs {MIN_WIDTH}x{MIN_HEIGHT})"
TABS = ("queue", "reviews", "agents", "memory", "events")
_EMPTY = {
    "queue": "no phases yet: run `bifrost plan sync`",
    "reviews": "no reviews waiting",
    "agents": "no agents connected",
    "memory": "no durable facts yet",
    "events": "no events yet",
}


class BifrostApp(App[None]):
    TITLE = "bifrost"
    CSS_PATH = "tui.tcss"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("t", "toggle_theme", "theme"),
        Binding("q", "quit", "quit"),
    ]

    def __init__(
        self,
        *,
        state_root: Path | None,
        registry: Path | None,
        appearance: Appearance,
        project: str | None = None,
    ) -> None:
        super().__init__()
        self._state_dir = state_root
        self._project_registry = registry
        self._appearance = appearance
        self._preselect = project
        self.projects: list[overview.Project] = []
        for theme in themes.build_textual_themes():
            self.register_theme(theme)
        self.theme = appearance.theme

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="body"):
            yield OptionList(id="projects")
            with TabbedContent(id="tabs"):
                for key in TABS:
                    with TabPane(themes.label(self.theme, key), id=key):
                        yield Static(_EMPTY[key], classes="empty")
        yield Static(TOO_SMALL, id="too-small")
        yield Footer()

    def on_mount(self) -> None:
        self._relabel()
        self._sync_size(self.size.width, self.size.height)
        self.run_worker(self._load_projects, thread=True, exclusive=True, group="projects")

    def on_resize(self, event: events.Resize) -> None:
        self._sync_size(event.size.width, event.size.height)

    def action_toggle_theme(self) -> None:
        if self._appearance.forced:
            return
        self.theme = NEUTRAL if self.theme == NORDIC else NORDIC
        self._relabel()

    def _load_projects(self) -> None:
        try:
            projects = overview.discover(self._state_dir, self._project_registry)
        except BifrostError as exc:
            self.call_from_thread(self.notify, str(exc), severity="error")
            return
        self.call_from_thread(self._show_projects, projects)

    def _show_projects(self, projects: list[overview.Project]) -> None:
        self.projects = projects
        options = self.query_one("#projects", OptionList)
        options.clear_options()
        for project in projects:
            prompt = project.name if project.has_db else f"{project.name}  (not initialized)"
            options.add_option(Option(prompt, id=project.id))
        if not projects:
            options.add_option(Option("no projects on this machine", disabled=True))
        index = self._preselected_index()
        if index is not None:
            options.highlighted = index

    def _preselected_index(self) -> int | None:
        if self._preselect is None:
            return None
        for index, project in enumerate(self.projects):
            if self._preselect in (project.id, project.name):
                return index
        return None

    def _relabel(self) -> None:
        name = self.theme
        self.title = themes.app_title(name, ascii_only=self._appearance.ascii_only)
        self.query_one("#projects", OptionList).border_title = themes.label(name, "projects")
        tabs = self.query_one(TabbedContent)
        for key in TABS:
            tabs.get_tab(key).label = themes.label(name, key)

    def _sync_size(self, width: int, height: int) -> None:
        self.screen.set_class(width < MIN_WIDTH or height < MIN_HEIGHT, "-too-small")


def run_tui(
    *,
    appearance: Appearance,
    project: str | None = None,
    state_root: Path | None = None,
    registry: Path | None = None,
) -> None:
    BifrostApp(
        state_root=state_root, registry=registry, appearance=appearance, project=project
    ).run()
