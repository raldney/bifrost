"""Resilience of the app, driven with Pilot: resizing through the too-small floor and back, an
exception inside a read worker and inside a write worker (the app stays up, the error is shown),
quitting while a poll or the owner's modal is in flight (clean exit, no hang), and the `?` help
screen generated from the real bindings. Skipped without the `tui` extra."""

import asyncio
import threading
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, Static, TabbedContent

from bifrost import owner
from bifrost.tui import actions, load
from bifrost.tui.app import BifrostApp
from bifrost.tui.format import help_key
from bifrost.tui.screens import HelpScreen
from bifrost.tui.themes import NORDIC
from tests.test_tui_critical import PID, build, is_dialog, place, settle, until
from tests.test_tui_critical import make_app as merge_app
from tests.test_tui_writes import Notice, make_app, run, tab

WAIT_S = 20.0  # a hung exit fails the test instead of hanging the suite


def too_small_shown(app: BifrostApp) -> bool:
    return app.screen.has_class("-too-small") and app.query_one("#too-small").display


async def exit_in_time(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return await asyncio.wait_for(scenario(), WAIT_S)


def test_resize_large_small_and_back_restores_the_state(world: dict[str, Path]) -> None:
    async def scenario() -> dict[str, Any]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "agents")
            await pilot.pause()
            await pilot.resize_terminal(140, 45)  # large
            await pilot.pause()
            await pilot.resize_terminal(50, 12)  # below the 60x16 floor
            await pilot.pause()
            small = (too_small_shown(app), app.query_one("#body").display)
            await pilot.resize_terminal(100, 30)  # back
            await pilot.pause()
            return {
                "small": small,
                "shown_again": too_small_shown(app),
                "body_again": app.query_one("#body").display,
                "tab": app.query_one(TabbedContent).active,
                "project": app.selected.id if app.selected else None,
                "rows": app.query_one("#agents-table", DataTable).row_count,
                "theme": app.theme,
                "running": app.is_running,
            }

    state = run(lambda: exit_in_time(scenario))

    assert state["small"] == (True, False)  # the message shows and the tabs are hidden
    assert state["shown_again"] is False
    assert state["body_again"] is True
    assert state["tab"] == "agents"
    assert state["project"] == "alpha-1a2b3c4d"
    assert state["rows"] == 0
    assert state["theme"] == NORDIC
    assert state["running"] is True


def test_a_read_worker_exception_keeps_the_app_up_and_shows_the_error(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_args: object, **_kwargs: object) -> load.TabData:
        raise RuntimeError("read exploded")

    monkeypatch.setattr(load, "load_tabs", explode)

    async def scenario() -> tuple[bool, str, bool]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.pause()
            state = app.query_one("#queue-state", Static)
            return app.is_running, str(state.content), state.has_class("-error")

    running, text, is_error = run(lambda: exit_in_time(scenario))

    assert running
    assert "read exploded" in text
    assert is_error


def test_a_write_worker_exception_keeps_the_app_up_and_shows_the_error(
    world: dict[str, Path], notices: list[Notice], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")

    def explode(*_args: object, **_kwargs: object) -> actions.Done:
        raise RuntimeError("write exploded")

    monkeypatch.setattr(actions, "claim", explode)

    async def scenario() -> tuple[bool, bool]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c", "enter")
            await settle(app, pilot)
            return app.is_running, app._writing  # pyright: ignore[reportPrivateUsage]

    running, writing = run(lambda: exit_in_time(scenario))

    assert running
    assert writing is False  # the next write is not blocked by the failed one
    assert any(sev == "error" and "write exploded" in msg for sev, msg in notices)


def test_quit_while_a_poll_is_in_flight_exits_without_hanging(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_poll(project: object, last_id: int | None) -> load.Poll:
        started.set()
        release.wait(WAIT_S)  # a read that has not come back yet
        return load.Poll(last_id or 0, frozenset(), None)

    monkeypatch.setattr(load, "poll", slow_poll)

    async def scenario() -> bool:
        try:
            app = make_app(world["alpha"].parents[2])
            async with app.run_test(size=(120, 30)) as pilot:
                await settle(app, pilot)
                app._tick_poll()  # pyright: ignore[reportPrivateUsage]
                await asyncio.to_thread(started.wait, 5)
                await pilot.press("q")
            return app.is_running
        finally:
            release.set()

    still_running = run(lambda: exit_in_time(scenario))

    assert still_running is False


def test_quit_while_the_owner_modal_is_open_exits_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)
    from bifrost import core

    db = tmp_path / "source.db"
    build(tmp_path, db)
    state = tmp_path / "state"
    place(db, state)

    async def scenario() -> tuple[BifrostApp, bool]:
        app = merge_app(state)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("m")
            await until(pilot, lambda: is_dialog(app))
            opened = is_dialog(app)
            await pilot.press("q")
        return app, opened

    app, opened = run(lambda: exit_in_time(scenario))

    assert opened  # the owner's modal was in flight when the app was quit
    assert app.is_running is False
    assert PID  # the project the scenario ran on
    con = core.open_db(state / PID / "state.db")
    try:
        merged = con.execute("SELECT merged_sha FROM phases WHERE id='a'").fetchone()[0]
    finally:
        con.close()
    assert merged is None  # the owner never said yes: nothing was merged


def test_question_mark_opens_help_listing_every_binding_with_its_tabs(
    world: dict[str, Path],
) -> None:
    async def scenario() -> tuple[bool, list[tuple[str, ...]]]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            await pilot.press("question_mark")
            await pilot.pause()
            opened = isinstance(app.screen, HelpScreen)
            table = app.screen.query_one("#help-table", DataTable)
            cells = [tuple(str(c.plain) for c in table.get_row(r.key)) for r in table.ordered_rows]
            await pilot.press("escape")
            await pilot.pause()
            return opened and not isinstance(app.screen, HelpScreen), cells

    opened, cells = run(lambda: exit_in_time(scenario))

    assert opened  # the help screen opened, and escape closed it
    keys = {row[0]: row[1:] for row in cells}
    assert keys["?"][0] == "help"
    assert keys["c"] == ("claim", "reviews")
    assert keys["g"] == ("grant", "queue")
    assert keys["k"] == ("ack", "reviews")
    assert keys["m"] == ("merge", "queue")
    assert keys["a"] == ("abandon", "queue")
    assert keys["s"][1] == "all tabs"
    assert keys["t"][1] == "all tabs"
    assert keys["/"][0] == "filter"
    assert keys["q"][0] == "quit"


def test_help_key_names_are_shown_as_typed_keys() -> None:
    assert help_key("slash") == "/"
    assert help_key("question_mark") == "?"
    assert help_key("escape") == "esc"
    assert help_key("c") == "c"
