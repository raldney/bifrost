"""The app's table: its header follows the column widths. Skipped without the `tui` extra."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from rich.console import Console
from rich.text import Text
from textual.app import App, ComposeResult
from textual.widgets import DataTable

from bifrost.tui import themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import HelpScreen
from bifrost.tui.widgets import Table

HEADER = " ID   PHASE               STATUS"


class OneTable(App[None]):
    def __init__(self, table: DataTable[Text]) -> None:
        super().__init__()
        self._one = table

    def compose(self) -> ComposeResult:
        yield self._one

    def on_mount(self) -> None:
        self._one.add_columns("ID", "PHASE", "STATUS")


def first_line(app: App[Any]) -> str:
    console = Console(width=60, height=6, record=True, file=open("/dev/null", "w"))  # noqa: SIM115
    console.print(app.screen._compositor.render_update(full=True))  # pyright: ignore[reportPrivateUsage]
    return console.export_text().splitlines()[0].rstrip()


def header_after_a_repaint_before_the_idle(table: DataTable[Text]) -> str:
    """Fills the table and repaints the screen before the table's Idle measured the columns: the
    order a busy loop produces by chance. Returns the header as drawn once everything settled."""

    async def scenario() -> str:
        app = OneTable(table)
        async with app.run_test(size=(60, 6)) as pilot:
            await pilot.pause()
            screen: Any = app.screen
            screen._dirty_widgets.add(table)  # a repaint of the table is already queued
            table.clear()
            table.add_row(Text("p-1"), Text("a long phase title"), Text("in review"))
            screen._on_timer_update()  # the repaint, ahead of the table's Idle
            await pilot.pause()
            await pilot.pause()
            return first_line(app)

    return asyncio.run(scenario())


def test_the_header_follows_the_widths_when_a_repaint_beats_the_measure():
    assert header_after_a_repaint_before_the_idle(Table()) == HEADER


def test_textual_alone_still_keeps_the_stale_header():
    """The reason `Table` exists. When this fails Textual fixed it: delete `Table`."""
    assert header_after_a_repaint_before_the_idle(DataTable()) == " ID  PHASE  STATUS"


def test_every_table_of_the_app_is_the_fixed_one(tmp_path: Path):
    async def scenario() -> list[str]:
        app = BifrostApp(
            state_root=tmp_path / "state",
            registry=tmp_path / "projects.toml",
            appearance=themes.Appearance(theme=themes.NEUTRAL, ascii_only=False, forced=False),
        )
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await app.push_screen(HelpScreen("Keys", [("q", "quit", "all")]))
            await pilot.pause()
            tables = [*app.query(DataTable), *app.screen.query(DataTable)]
            assert len(tables) >= 11
            return [str(table.id) for table in tables if not isinstance(table, Table)]

    assert asyncio.run(scenario()) == []
