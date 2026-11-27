"""The confirmation modal. It shows the exact effect and the CLI line, and re-renders them as the
fields change. Reversible actions: `enter` (or `y` where there is no field) confirms once the check
passes. Owner actions (`explicit_y`): only `y` confirms; `enter` in a field finishes the field and
moves the focus off it, so that `y` is never typed into a field. `esc` (or `n`) cancels. A cancelled
dialog returns None and the caller writes nothing.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, Static

from bifrost.tui.actions import Preview


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    value: str = ""


Describe = Callable[[Mapping[str, str]], Preview]
Check = Callable[[Mapping[str, str]], str | None]


class ConfirmScreen(ModalScreen[dict[str, str] | None]):
    DEFAULT_CSS = """
    ConfirmScreen {
        align: center middle;
    }

    #dialog {
        width: 76;
        max-width: 100%;
        height: auto;
        padding: 1 2;
        border: round $primary;
        background: $surface;
    }

    #dialog-title {
        text-style: bold;
        color: $accent;
    }

    #dialog-effect, #dialog-command {
        margin-top: 1;
        color: $text;
    }

    #dialog-command {
        color: $text-muted;
    }

    #dialog-error {
        margin-top: 1;
        color: $error;
    }

    #dialog-keys {
        margin-top: 1;
        color: $text-muted;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "submit", "confirm"),
        Binding("y", "confirm", "confirm", show=False),
        Binding("escape", "cancel", "cancel"),
        Binding("n", "cancel", "cancel", show=False),
    ]

    def __init__(
        self,
        *,
        title: str,
        fields: tuple[Field, ...],
        describe: Describe,
        check: Check,
        explicit_y: bool = False,
    ) -> None:
        super().__init__()
        self._title = title
        self._fields = fields
        self._describe = describe
        self._check = check
        self._explicit_y = explicit_y

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(self._title, id="dialog-title")
            for field in self._fields:
                yield Label(field.label)
                yield Input(value=field.value, id=f"field-{field.name}")
            yield Static("", id="dialog-effect")
            yield Static("", id="dialog-command")
            yield Static("", id="dialog-error")
            yield Static(self._hint(), id="dialog-keys")

    def _hint(self) -> str:
        if self._explicit_y:
            if self._fields:
                return "enter ends the field · y confirm · esc cancel"
            return "y confirm · n/esc cancel"
        if self._fields:
            return "enter confirm · esc cancel"
        return "y/enter confirm · n/esc cancel"

    def on_mount(self) -> None:
        self._render_preview()
        if self._fields:
            self.query_one(f"#field-{self._fields[0].name}", Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.query_one("#dialog-error", Static).update("")
        self._render_preview()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.action_submit()

    def _values(self) -> dict[str, str]:
        return {f.name: self.query_one(f"#field-{f.name}", Input).value for f in self._fields}

    def _render_preview(self) -> None:
        preview = self._describe(self._values())
        self.query_one("#dialog-effect", Static).update(preview.effect)
        self.query_one("#dialog-command", Static).update(preview.command)

    def action_submit(self) -> None:
        """`enter`. Reversible: confirms. Owner: only ends the field; `y` confirms."""
        if not self._explicit_y:
            self.action_confirm()
            return
        if not self._fields:
            return
        if self._check_error() is not None:
            return
        self.set_focus(None)
        self.query_one("#dialog-keys", Static).update(self._hint())

    def action_confirm(self) -> None:
        values = self._values()
        error = self._check(values)
        if error is not None:
            self.query_one("#dialog-error", Static).update(error)
            return
        self.dismiss(values)

    def _check_error(self) -> str | None:
        error = self._check(self._values())
        self.query_one("#dialog-error", Static).update(error or "")
        return error

    def action_cancel(self) -> None:
        self.dismiss(None)
