"""Modal screen that creates a project from a task (`N`): the directory, a title and the task."""

from collections.abc import Callable
from typing import ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, Label, Static, TextArea

from bifrost import newproject

EFFECT = (
    "Creates what is missing in that repository (.bifrost/config.toml, the units folder with "
    "its rules), writes the task as a unit, commits those files (no push) and puts the unit in "
    "the queue. Agents are connected on the Agents tab."
)

Check = Callable[[str, str, str], str | None]


class NewProjectScreen(ModalScreen[dict[str, str] | None]):
    """Keyboard-first: `ctrl+s` creates, `esc` cancels. The values are checked before the screen
    closes; nothing is written here."""

    DEFAULT_CSS = """
    NewProjectScreen {
        align: center middle;
    }

    #project-dialog {
        width: 84;
        max-width: 100%;
        height: auto;
        max-height: 100%;
        padding: 1 2;
        border: round $primary;
        background: $surface;
    }

    #project-dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }

    #project-task {
        height: 6;
    }

    #project-effect, #project-command, #project-keys {
        margin-top: 1;
        color: $text-muted;
    }

    #project-error {
        margin-top: 1;
        color: $error;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+s", "save", "create"),
        Binding("escape", "cancel", "cancel"),
    ]

    def __init__(self, directory: str, check: Check = newproject.problem) -> None:
        super().__init__()
        self._directory = directory
        self._check = check

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="project-dialog"):
            yield Static("New project from a task", id="project-dialog-title")
            yield Label("Directory (a git repository)")
            yield Input(value=self._directory, id="project-directory")
            yield Label("Title")
            yield Input(placeholder="Short title of the task", id="project-title")
            yield Label("Task")
            yield TextArea(id="project-task")
            yield Label("Integration branch (empty: the branch the repository is on)")
            yield Input(id="project-base")
            yield Label("Files the task may change (patterns; empty: the whole repository)")
            yield Input(placeholder="src/**, tests/**", id="project-touches")
            yield Static(EFFECT, id="project-effect")
            yield Static("", id="project-command")
            yield Static("", id="project-error")
            yield Static("ctrl+s create · esc cancel", id="project-keys")

    def on_mount(self) -> None:
        self.query_one("#project-title", Input).focus()
        self._show_command()

    def values(self) -> dict[str, str]:
        return {
            "directory": self.query_one("#project-directory", Input).value.strip(),
            "title": self.query_one("#project-title", Input).value.strip(),
            "task": self.query_one("#project-task", TextArea).text.strip(),
            "base": self.query_one("#project-base", Input).value.strip(),
            "touches": self.query_one("#project-touches", Input).value.strip(),
        }

    @on(Input.Changed)
    @on(TextArea.Changed)
    def _show_command(self) -> None:
        v = self.values()
        line = newproject.command_line(
            v["directory"], v["title"], v["task"], v["base"], v["touches"]
        )
        self.query_one("#project-command", Static).update(line)

    def action_save(self) -> None:
        v = self.values()
        reason = self._check(v["directory"], v["title"], v["task"])
        if reason is not None:
            self.query_one("#project-error", Static).update(reason)
            return
        self.dismiss(v)

    def action_cancel(self) -> None:
        self.dismiss(None)
