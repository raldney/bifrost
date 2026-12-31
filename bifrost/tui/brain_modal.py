"""Modal screen to capture a new Second Brain note from the TUI (`n` on the Brain tab)."""

from typing import ClassVar, cast

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, Select, Static

_KINDS: list[tuple[str, str]] = [
    ("decision", "decision"),
    ("pitfall", "pitfall"),
    ("meeting", "meeting"),
    ("note", "note"),
]


class NewNoteScreen(ModalScreen[dict[str, str] | None]):
    """Keyboard-first capture modal: `ctrl+s` saves, `esc` cancels."""

    DEFAULT_CSS = """
    NewNoteScreen {
        align: center middle;
    }

    #note-dialog {
        width: 76;
        max-width: 100%;
        height: auto;
        padding: 1 2;
        border: round $primary;
        background: $surface;
    }

    #note-dialog-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }

    #note-error {
        margin-top: 1;
        color: $error;
    }

    #note-keys {
        margin-top: 1;
        color: $text-muted;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+s", "save", "save"),
        Binding("escape", "cancel", "cancel"),
    ]

    def __init__(
        self,
        project_label: str,
        *,
        phase: str = "",
        default_kind: str = "decision",
    ) -> None:
        super().__init__()
        self._project_label = project_label
        self._phase = phase
        self._default_kind = default_kind

    def compose(self) -> ComposeResult:
        heading = (
            f"New note ({self._project_label} · {self._phase})"
            if self._phase
            else f"New brain note ({self._project_label})"
        )
        with Vertical(id="note-dialog"):
            yield Static(heading, id="note-dialog-title")
            yield Label("Kind")
            yield Select(_KINDS, value=self._default_kind, allow_blank=False, id="note-kind")
            yield Label("Title")
            yield Input(placeholder="Short, specific title", id="note-title")
            yield Label("Body")
            yield Input(placeholder="Why, trade-offs, rejected alternatives", id="note-body")
            yield Label("Tags (comma-separated, optional)")
            yield Input(placeholder="e.g. cache, sqlite", id="note-tags")
            yield Static("", id="note-error")
            yield Static("ctrl+s save · esc cancel", id="note-keys")

    def on_mount(self) -> None:
        self.query_one("#note-title", Input).focus()

    def action_save(self) -> None:
        select = cast(Select[str], self.query_one("#note-kind", Select))
        kind = select.value if isinstance(select.value, str) else self._default_kind
        title = self.query_one("#note-title", Input).value.strip()
        body = self.query_one("#note-body", Input).value.strip()
        tags = self.query_one("#note-tags", Input).value.strip()
        if not title:
            self.query_one("#note-error", Static).update("Title is required.")
            self.query_one("#note-title", Input).focus()
            return
        if not body:
            self.query_one("#note-error", Static).update("Body is required.")
            self.query_one("#note-body", Input).focus()
            return
        self.dismiss(
            {"kind": kind, "title": title, "body": body, "tags": tags, "phase": self._phase}
        )

    def action_cancel(self) -> None:
        self.dismiss(None)
