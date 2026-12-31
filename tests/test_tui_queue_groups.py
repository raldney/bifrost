"""The queue tab grouped by next action, driven with Pilot: headers with counts, the `h` toggle, the
cursor kept across a reload and across `h`, refusals on a group header, the filter inside the
groups, and the narrow and ASCII headers.

The state is a seeded temporary project with one phase per group. Skipped without the `tui` extra.
"""

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.app import App
from textual.pilot import Pilot
from textual.widgets import DataTable, Static

from bifrost import core
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import PhaseScreen
from bifrost.tui.themes import NEUTRAL, NORDIC, Appearance
from tests.conftest import settle_workers

ALPHA = "alpha-1a2b3c4d"
FAR_FUTURE = 9_999_999_999.0
HEADER_ORDER = [
    "approved · 1", "p-003", "review · 1", "p-004", "working · 1", "p-005", "ready · 1", "p-001",
    "blocked · 1", "p-002", "merged · 1 (h to show)", "dropped/abandoned · 1 (h to show)",
]  # fmt: skip


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


def _exec(db: Path, statement: str, params: tuple[object, ...] = ()) -> None:
    con = sqlite3.connect(db)
    try:
        con.execute(statement, params)
        con.commit()
    finally:
        con.close()


def _event(db: Path, kind: str, ref: str, ts: float, data: dict[str, object]) -> None:
    _exec(
        db, "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (ts, kind, "owner", ref, json.dumps(data)),
    )  # fmt: skip


def _review(db: Path, phase_id: str, verdict: str | None) -> None:
    _exec(
        db,
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, verdict, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (phase_id, "gemini-1", "abc123", "s", "pytest ok", '["a.py"]', 1, verdict, 1.0),
    )


def _add_phase(
    db: Path, phase_id: str, title: str, priority: int, blocked_by: tuple[str, ...] = ()
) -> None:
    con = core.open_db(db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id, title=title,
            instructions=f"do {phase_id}", base_branch="main", priority=priority,
            touches=["src/a.py"], blocked_by=blocked_by,
        )  # fmt: skip
    finally:
        con.close()


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    """One phase per group: p-001 ready, p-002 blocked (waits for p-001), p-003 approved, p-004 in
    review, p-005 working, p-006 merged, p-007 dropped."""
    db = tmp_path / "state" / ALPHA / "state.db"
    con = core.open_db(db)
    con.close()
    _add_phase(db, "p-001", "ready task", priority=1)
    _add_phase(db, "p-002", "blocked task", priority=2, blocked_by=("p-001",))
    _add_phase(db, "p-003", "approved task", priority=2)
    _add_phase(db, "p-004", "review task", priority=2)
    _add_phase(db, "p-005", "working task", priority=2)
    _add_phase(db, "p-006", "merged task", priority=2)
    _add_phase(db, "p-007", "dropped task", priority=2)
    _review(db, "p-003", "approved")
    _event(db, "review_requested", "p-003", 100.0, {"review": 1})
    _event(db, "review_decided", "p-003", 200.0, {"review": 1, "verdict": "approved"})
    _review(db, "p-004", None)
    _event(db, "review_requested", "p-004", 150.0, {"review": 2})
    _exec(db, "UPDATE phases SET started=1, claimed_by='gemini-1', lease_until=? WHERE id='p-005'",
          (FAR_FUTURE,))  # fmt: skip
    _event(db, "phase_started", "p-005", 90.0, {"branch": "feat/p-005"})
    _exec(db, "UPDATE phases SET merged_sha='abc' WHERE id='p-006'")
    _exec(db, "UPDATE phases SET dropped_at=1.0 WHERE id='p-007'")
    repo = (
        tmp_path / "repo"
    )  # known from a worktree path, so repository-bound keys reach the cursor
    (repo / ".git").mkdir(parents=True)
    _exec(db, "UPDATE phases SET worktree=? WHERE id='p-005'",
          (str(repo / ".claude" / "worktrees" / "feat-p-005"),))  # fmt: skip
    (tmp_path / "projects.toml").write_text("")
    return {"state": tmp_path / "state", "registry": tmp_path / "projects.toml", "db": db}


def make_app(
    world: dict[str, Path], *, appearance: Appearance | None = None, poll_interval: float = 3600.0
) -> BifrostApp:
    return BifrostApp(
        state_root=world["state"],
        registry=world["registry"],
        appearance=appearance or Appearance(theme=NORDIC, ascii_only=False, forced=False),
        project=ALPHA,
        poll_interval=poll_interval,
    )


async def settle(app: App[None], pilot: Pilot[Any]) -> None:
    await settle_workers(app, pilot)


async def until(pilot: Pilot[Any], condition: Callable[[], bool], timeout: float = 10.0) -> None:
    """Waits for a condition on the UI loop; the deadline turns a stuck state into a failure."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition did not come true in time")
        await pilot.pause(0.02)


def cells_of(app: App[None]) -> list[list[str]]:
    table = app.query_one("#queue-table", DataTable)
    return [[str(c.plain) for c in table.get_row(row.key)] for row in table.ordered_rows]


def shape(app: App[None]) -> list[str]:
    """One line per row: a header row is its label; a phase row is its id."""
    return [cells[0] or cells[1] for cells in cells_of(app)]


def cursor_key(app: App[None]) -> str:
    table = app.query_one("#queue-table", DataTable)
    return str(table.ordered_rows[table.cursor_row].key.value)


def move_to(app: App[None], label: str) -> None:
    """Moves the cursor to the row whose first or second cell is `label`."""
    table = app.query_one("#queue-table", DataTable)
    for index, cells in enumerate(cells_of(app)):
        if label in (cells[0], cells[1]):
            table.move_cursor(row=index)
            return
    raise AssertionError(f"no row {label!r}")


def state_text(app: App[None], selector: str) -> str:
    return str(app.screen.query_one(selector, Static).content)


# ── headers and the history toggle ───────────────────────────────────────────────────────────────


def test_each_group_has_a_header_with_its_count_and_history_is_hidden(
    world: dict[str, Path],
) -> None:
    async def scenario() -> list[str]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return shape(app)

    assert run(scenario) == HEADER_ORDER


def test_h_shows_merged_and_dropped_and_h_again_hides_them(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[str], list[str], list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            await pilot.press("h")
            await settle(app, pilot)
            shown = shape(app)
            await pilot.press("h")
            await settle(app, pilot)
            hidden_again = shape(app)
        return HEADER_ORDER, shown, hidden_again

    default, shown, hidden_again = run(scenario)
    assert shown[-4:] == [
        "merged · 1 (h to hide)", "p-006", "dropped/abandoned · 1 (h to hide)", "p-007",
    ]  # fmt: skip
    assert hidden_again == default


# ── the cursor stays on its phase ────────────────────────────────────────────────────────────────


def test_the_cursor_stays_on_the_same_phase_across_h(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[str, str, str]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            move_to(app, "p-004")
            await pilot.press("h")
            await settle(app, pilot)
            after_show = cursor_key(app)
            await pilot.press("h")
            await settle(app, pilot)
            after_hide = cursor_key(app)
        return "p-004", after_show, after_hide

    before, after_show, after_hide = run(scenario)
    assert after_show == before
    assert after_hide == before


def test_the_cursor_stays_on_the_same_phase_across_a_live_reload(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[str, list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            move_to(app, "p-005")
            # A phase enters the ready group at the top, so every row below it moves down.
            _add_phase(world["db"], "p-000", "new task", priority=0)
            _event(world["db"], "phase_started", "p-005", 300.0, {"branch": "feat/p-005"})
            await app.poll_now()
            await until(pilot, lambda: "p-000" in shape(app))
            return cursor_key(app), shape(app)

    key, lines = run(scenario)
    assert key == "p-005"
    assert lines[lines.index("ready · 2") + 1] == "p-000"


# ── actions on a header row ──────────────────────────────────────────────────────────────────────


def test_merge_abandon_grant_are_hidden_and_enter_is_refused_on_a_header(
    world: dict[str, Path],
) -> None:
    async def scenario() -> tuple[list[bool | None], str, int]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            move_to(app, "review · 1")
            await pilot.pause()
            offered = [
                app.check_action(action, ())
                for action in ("merge", "reject", "abandon", "grant", "new_brain_note")
            ]
            await pilot.press("enter")
            await settle(app, pilot)
            reason = state_text(app, "#action-state")
            opened = sum(isinstance(screen, PhaseScreen) for screen in app.screen_stack)
        return offered, reason, opened

    offered, reason, opened = run(scenario)
    assert offered == [False, False, False, False, False]
    assert "group header" in reason
    assert opened == 0


# ── the filter keeps the groups ──────────────────────────────────────────────────────────────────


def test_a_filter_keeps_the_groups_and_hides_the_empty_ones(world: dict[str, Path]) -> None:
    async def scenario() -> list[str]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"approved")
            await settle(app, pilot)
            return shape(app)

    assert run(scenario) == ["approved · 1", "p-003"]


def test_a_filter_that_matches_only_history_says_how_to_show_it(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[str], str, list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"merged")
            await settle(app, pilot)
            matched = shape(app)
            hint = state_text(app, "#queue-state")
            await pilot.press("enter")
            await pilot.press("h")
            await settle(app, pilot)
            shown = shape(app)
        return matched, hint, shown

    matched, hint, shown = run(scenario)
    assert matched == ["merged · 1 (h to show)"]
    assert hint == "only merged, dropped or abandoned phases match: h shows them"
    assert shown == ["merged · 1 (h to hide)", "p-006"]


# ── widths, colors and the tab check ─────────────────────────────────────────────────────────────


def test_at_the_60x16_floor_the_hidden_headers_say_h_only(world: dict[str, Path]) -> None:
    async def scenario() -> list[str]:
        app = make_app(world)
        async with app.run_test(size=(60, 16)) as pilot:
            await settle(app, pilot)
            return shape(app)

    lines = run(scenario)
    assert "merged · 1 (h)" in lines
    assert "dropped/abandoned · 1 (h)" in lines


def test_no_color_headers_use_a_dash_and_plain_words(world: dict[str, Path]) -> None:
    appearance = Appearance(theme=NEUTRAL, ascii_only=True, forced=True)

    async def scenario() -> list[str]:
        app = make_app(world, appearance=appearance)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return shape(app)

    lines = run(scenario)
    assert lines[0] == "approved - 1"
    assert "merged - 1 (h to show)" in lines


def test_h_is_hidden_on_other_tabs(world: dict[str, Path]) -> None:
    async def scenario() -> bool | None:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            from textual.widgets import TabbedContent

            app.query_one(TabbedContent).active = "events"
            await pilot.pause()
            return app.check_action("toggle_history", ())

    assert run(scenario) is False
