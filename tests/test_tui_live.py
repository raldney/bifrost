"""Live refresh in the app, driven with Pilot on a temporary state root: the poll (timer and on
demand), one reload per burst, the cursor kept across a reload, no replay after a project switch,
the age tick, the event strip, and the disconnected indicator."""

import os
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.pilot import Pilot
from textual.widgets import DataTable, OptionList, Static

from bifrost import core, overview
from bifrost.tui import load, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.themes import NEUTRAL, NORDIC
from tests.conftest import settle_workers

ALPHA = "alpha-1a2b3c4d"
BETA = "beta-5e6f7a8b"


def make_live_app(
    tmp_path: Path,
    *,
    theme: str = NORDIC,
    poll_interval: float = 60.0,
    clock: Callable[[], float] = time.time,
) -> BifrostApp:
    appearance = themes.Appearance(theme=theme, ascii_only=False, forced=False)
    return BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=appearance,
        project="alpha",
        poll_interval=poll_interval,
        clock=clock,
    )


def make_project(tmp_path: Path, folder: str) -> Path:
    db = tmp_path / "state" / folder / "state.db"
    core.open_db(db).close()
    return db


def add_phase(db: Path, phase_id: str, priority: int = 2) -> None:
    con = core.open_db(db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id,
            title=f"title {phase_id}", instructions="do it", base_branch="main",
            priority=priority, lane=None,
        )  # fmt: skip
    finally:
        con.close()


def connect(db: Path, agent: str, now: float | None = None) -> None:
    con = core.open_db(db)
    try:
        core.agent_connect(con, agent, pid=os.getpid(), client="test", now=now)
    finally:
        con.close()


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    import asyncio

    return asyncio.run(scenario())


async def settle(app: BifrostApp, pilot: Pilot[None]) -> None:
    await settle_workers(app, pilot)


async def wait_until(pilot: Pilot[None], predicate: Callable[[], bool], steps: int = 250) -> bool:
    for _ in range(steps):
        if predicate():
            return True
        await pilot.pause(0.02)
    return predicate()


def row_keys(app: BifrostApp, selector: str) -> list[str]:
    """The keys of the rows that are phases; the queue's group headers are left out."""
    table = app.query_one(selector, DataTable)
    return [
        str(row.key.value)
        for row in table.ordered_rows
        if not str(row.key.value).startswith("\x00")
    ]


def current_key(app: BifrostApp, selector: str) -> str:
    table = app.query_one(selector, DataTable)
    return str(table.ordered_rows[table.cursor_row].key.value)


def spy_load_tabs(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str]]:
    calls: list[frozenset[str]] = []
    real = load.load_tabs

    def spy(
        project: overview.Project, now: float | None = None, tabs: frozenset[str] = load.ALL_TABS
    ) -> load.TabData:
        calls.append(tabs)
        return real(project, now, tabs)

    monkeypatch.setattr(load, "load_tabs", spy)
    return calls


def test_a_new_phase_and_event_show_without_a_keypress(tmp_path: Path):
    db = make_project(tmp_path, ALPHA)

    async def scenario() -> bool:
        app = make_live_app(tmp_path, poll_interval=0.05)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            add_phase(db, "p-001")
            connect(db, "claude-1")
            return await wait_until(pilot, lambda: row_keys(app, "#queue-table") == ["p-001"])

    assert run(scenario) is True


def test_the_cursor_stays_on_the_same_phase_across_a_reload(tmp_path: Path):
    db = make_project(tmp_path, ALPHA)
    for phase_id in ("p-001", "p-002", "p-003"):
        add_phase(db, phase_id)

    async def scenario() -> str:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            table = app.query_one("#queue-table", DataTable)
            table.move_cursor(row=table.get_row_index("p-002"))
            add_phase(db, "p-000")  # sorts first: the same phase moves down one row
            connect(db, "claude-1")
            await app.poll_now()
            await pilot.pause()
            return current_key(app, "#queue-table")

    assert run(scenario) == "p-002"


def test_a_burst_of_events_triggers_exactly_one_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = make_project(tmp_path, ALPHA)
    calls = spy_load_tabs(monkeypatch)

    async def scenario() -> tuple[int, int]:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            calls.clear()
            for number in range(1, 6):
                connect(db, f"claude-{number}")
            await app.poll_now()
            await pilot.pause()
            return len(calls), len(row_keys(app, "#agents-table"))

    assert run(scenario) == (1, 5)


def test_switching_project_does_not_replay_its_old_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    alpha = make_project(tmp_path, ALPHA)
    beta = make_project(tmp_path, BETA)
    for number in range(1, 4):
        connect(alpha, f"claude-{number}")
    for number in range(1, 3):
        connect(beta, f"gemini-{number}")
    calls = spy_load_tabs(monkeypatch)

    async def scenario() -> list[frozenset[str]]:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            calls.clear()
            await app.poll_now()
            app.query_one("#projects", OptionList).highlighted = 1  # beta
            await settle(app, pilot)
            calls.clear()
            await app.poll_now()
            await pilot.pause()
            return list(calls)

    assert run(scenario) == []


def test_the_age_column_refreshes_on_a_tick_without_reading_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = make_project(tmp_path, ALPHA)
    connect(db, "claude-1", now=1000.0)
    now = [1000.0]
    reads: list[overview.Project] = []
    real_agents = overview.agents

    def counting_agents(project: overview.Project) -> list[overview.AgentSession]:
        reads.append(project)
        return real_agents(project)

    monkeypatch.setattr(overview, "agents", counting_agents)

    def age() -> str:
        table = app.query_one("#agents-table", DataTable)
        return str(table.get_row_at(0)[2])

    app = make_live_app(tmp_path, clock=lambda: now[0])

    async def scenario() -> tuple[str, str, int]:
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            before = age()
            reads.clear()
            now[0] = 1000.0 + 120
            app.refresh_ages()
            await pilot.pause()
            return before, age(), len(reads)

    assert run(scenario) == ("0s", "2m", 0)


@pytest.mark.parametrize(("width", "visible"), [(110, True), (100, True), (99, False), (80, False)])
def test_the_event_strip_shows_from_100_columns(tmp_path: Path, width: int, visible: bool):
    make_project(tmp_path, ALPHA)

    async def scenario() -> bool:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(width, 30)) as pilot:
            await settle(app, pilot)
            return app.query_one("#event-strip", Static).display

    assert run(scenario) is visible


@pytest.mark.parametrize(
    ("theme", "label"), [(NORDIC, "\u16b7 Gjallarhorn · events"), (NEUTRAL, "Events")]
)
def test_the_strip_title_comes_from_the_theme(tmp_path: Path, theme: str, label: str):
    make_project(tmp_path, ALPHA)

    async def scenario() -> str | None:
        app = make_live_app(tmp_path, theme=theme)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            return app.query_one("#event-strip", Static).border_title

    assert run(scenario) == label


def test_the_strip_shows_the_newest_event_after_a_poll(tmp_path: Path):
    db = make_project(tmp_path, ALPHA)

    async def scenario() -> str:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            connect(db, "claude-7")
            await app.poll_now()
            await pilot.pause()
            return app.query_one("#event-strip", Static).render().plain

    text = run(scenario)
    newest = text.splitlines()[0]
    assert "claude-7" in newest
    assert "agent_connected" in newest


def test_a_removed_database_shows_disconnected_and_a_restored_one_clears_it(tmp_path: Path):
    db = make_project(tmp_path, ALPHA)
    add_phase(db, "p-001")
    saved = db.read_bytes()

    async def scenario() -> tuple[bool, bool, list[str], int, bool]:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            db.unlink()
            await app.poll_now()
            await pilot.pause()
            down = app.query_one("#link-state", Static).display
            db.write_bytes(saved)
            await app.poll_now()
            await settle(app, pilot)
            up = app.query_one("#link-state", Static).display
            return down, up, row_keys(app, "#queue-table"), len(app.screen_stack), app.is_running

    assert run(scenario) == (True, False, ["p-001"], 1, True)


def test_a_corrupted_database_shows_disconnected_and_the_app_stays_up(tmp_path: Path):
    db = make_project(tmp_path, ALPHA)

    async def scenario() -> tuple[bool, bool]:
        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            db.write_bytes(b"this is not a sqlite database" * 64)
            await app.poll_now()
            await pilot.pause()
            return app.query_one("#link-state", Static).display, app.is_running

    assert run(scenario) == (True, True)


def test_overlapping_polls_run_one_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    make_project(tmp_path, ALPHA)
    reads: list[int | None] = []
    real_poll = load.poll

    def counting_poll(
        project: overview.Project, last_id: int | None, now: float | None = None
    ) -> load.Poll:
        reads.append(last_id)
        return real_poll(project, last_id, now=now)

    monkeypatch.setattr(load, "poll", counting_poll)

    async def scenario() -> int:
        import asyncio

        app = make_live_app(tmp_path)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            reads.clear()
            await asyncio.gather(app.poll_now(), app.poll_now())
            return len(reads)

    assert run(scenario) == 1
