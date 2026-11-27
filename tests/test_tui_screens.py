"""The five tabs, the phase detail screen and the designed states, driven with Pilot.

Each test builds real state databases with the core writer in a temporary state root (plus a
repository folder for the memory file), then runs the app against them. Skipped without the `tui`
extra, like `test_tui_app.py`.
"""

import asyncio
import json
import os
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.app import App
from textual.widgets import DataTable, OptionList, Static

from bifrost import core
from bifrost.tui import themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import PhaseScreen
from bifrost.tui.themes import NEUTRAL, NORDIC, Appearance

ALPHA = "alpha-1a2b3c4d"
BETA = "beta-5e6f7a8b"
EMPTY = "gamma-9a8b7c6d"
ABSENT = "delta-0f1e2d3c"
BROKEN = "broken-7c6b5a49"
FAR_FUTURE = 9_999_999_999.0


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


def _db(state_root: Path, folder: str) -> Path:
    db = state_root / folder / "state.db"
    core.open_db(db).close()
    return db


def _phase(db: Path, phase_id: str, title: str, lane: str | None, priority: int) -> None:
    con = core.open_db(db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id, title=title,
            instructions=f"instructions for {phase_id}", base_branch="main", lane=lane,
            priority=priority, touches=["src/a.py", "src/b.py"],
        )  # fmt: skip
    finally:
        con.close()


def _exec(db: Path, statement: str, params: tuple[object, ...] = ()) -> None:
    con = core.open_db(db)
    try:
        con.execute(statement, params)
    finally:
        con.close()


def _claim(db: Path, phase_id: str, agent: str) -> None:
    _exec(
        db,
        "UPDATE phases SET started=1, claimed_by=?, lease_until=? WHERE id=?",
        (agent, FAR_FUTURE, phase_id),
    )


def _review(db: Path, phase_id: str, verdict: str | None, findings: str | None) -> None:
    _exec(
        db,
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, verdict, findings, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            phase_id,
            "gemini-1",
            "abc123",
            "cut the cache",
            "pytest ok",
            '["a.py"]',
            1,
            verdict,
            findings,
            1.0,
        ),
    )


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    """Four projects: alpha (busy), beta (one phase), gamma (no phases), delta (registry only),
    and broken (a file that is not SQLite). Alpha's repository holds a memory file."""
    state = tmp_path / "state"
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    alpha = _db(state, ALPHA)
    _phase(alpha, "p-001", "auth: refresh token", "api", priority=1)
    _phase(alpha, "p-002", "queue: lease renew", "core", priority=2)
    _phase(alpha, "p-003", "docs: quickstart", None, priority=3)
    _claim(alpha, "p-001", "gemini-1")
    _exec(alpha, "UPDATE phases SET merged_sha='abc' WHERE id='p-003'")
    _exec(
        alpha,
        "UPDATE phases SET worktree=? WHERE id='p-001'",
        (str(repo / ".claude" / "worktrees" / "feat-auth"),),
    )
    _review(alpha, "p-001", verdict=None, findings=None)
    _review(
        alpha,
        "p-002",
        verdict="changes_requested",
        findings=json.dumps(
            [
                {"severity": "BLOCKER", "file": "a.py", "line": 3, "problem": "leaks"},
                {"severity": "MINOR", "file": "b.py", "line": 9, "problem": "naming"},
            ]
        ),
    )
    con = core.open_db(alpha)
    try:
        core.agent_connect(con, "gemini-1", pid=os.getpid(), client="test",
                           now=time.time() - 240)  # fmt: skip
    finally:
        con.close()
    for n, (kind, ref) in enumerate([("phase_started", "p-001"), ("review_requested", "p-001")]):
        _exec(alpha, "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
              (1.0 + n, kind, "gemini-1", ref, "{}"))  # fmt: skip
    (repo / ".bifrost").mkdir()
    facts = [
        {"id": "f1", "text": "run `make check` before review", "tag": "ci", "updated_at": 1.0,
         "deleted": 0},
        {"id": "f2", "text": "the shop uses Postgres", "tag": None, "updated_at": 2.0,
         "deleted": 0},
    ]  # fmt: skip
    (repo / ".bifrost" / "memory.jsonl").write_text(
        "".join(json.dumps(f) + "\n" for f in facts), encoding="utf-8"
    )
    beta = _db(state, BETA)
    _phase(beta, "p-100", "beta only", "web", priority=1)
    _db(state, EMPTY)
    (state / BROKEN).mkdir()
    (state / BROKEN / "state.db").write_bytes(b"this is not a sqlite database" * 40)
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.{ABSENT}]\npath = "{(tmp_path / "nowhere").as_posix()}"\n')
    return {"state": state, "registry": registry, "tmp": tmp_path, "repo": repo}


def make_app(
    world: dict[str, Path],
    *,
    project: str | None = ALPHA,
    appearance: Appearance | None = None,
) -> BifrostApp:
    return BifrostApp(
        state_root=world["state"],
        registry=world["registry"],
        appearance=appearance or Appearance(theme=NORDIC, ascii_only=False, forced=False),
        project=project,
    )


async def settle(app: App[None], pilot: Any) -> None:
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def text_of(app: App[None], selector: str) -> str:
    return str(app.screen.query_one(selector, Static).content)


def table_rows(app: App[None], selector: str) -> list[list[str]]:
    table = app.query_one(selector, DataTable)
    return [[str(cell) for cell in table.get_row_at(i)] for i in range(table.row_count)]


def queue_phase_rows(app: App[None]) -> list[list[str]]:
    """The queue's rows that are phases: a group header has empty cells in columns 1..4."""
    return [row for row in table_rows(app, "#queue-table") if row[1]]


# ── queue ─────────────────────────────────────────────────────────────────────────────────────


def test_queue_rows_follow_the_core_order_with_status_and_agent(world: dict[str, Path]) -> None:
    async def scenario() -> list[list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            return queue_phase_rows(app)

    assert run(scenario) == [
        ["p-001", "auth: refresh token", "api", "◐ in review", "gemini-1"],
        ["p-002", "queue: lease renew", "core", "↺ changes requested", "-"],
        ["p-003", "docs: quickstart", "-", "✓ merged", "-"],
    ]


def test_slash_filters_by_substring_and_escape_clears(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[str], list[str], list[str], bool]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"lease")
            await settle(app, pilot)
            filtered = [row[0] for row in queue_phase_rows(app)]
            await pilot.press("escape")
            await settle(app, pilot)
            cleared = [row[0] for row in queue_phase_rows(app)]
            hidden = not app.query_one("#queue-filter").display
        return filtered, cleared, ["p-001", "p-002", "p-003"], hidden

    filtered, cleared, everything, hidden = run(scenario)
    assert filtered == ["p-002"]
    assert cleared == everything
    assert hidden


def test_a_filter_with_no_match_says_so(world: dict[str, Path]) -> None:
    async def scenario() -> str:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"zzz")
            await settle(app, pilot)
            return text_of(app, "#queue-state")

    assert "no phase matches 'zzz'" in run(scenario)


def test_enter_opens_the_phase_detail_and_escape_returns(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[bool, str, bool]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            await pilot.press("enter")
            await settle(app, pilot)
            opened = isinstance(app.screen, PhaseScreen)
            body = text_of(app, "#detail-text")
            await pilot.press("escape")
            await settle(app, pilot)
            back = not isinstance(app.screen, PhaseScreen)
        return opened, body, back

    opened, body, back = run(scenario)
    assert opened
    assert "auth: refresh token" in body
    assert "touches: src/a.py, src/b.py" in body
    assert "last review: #1 by gemini-1" in body
    assert back


def test_the_detail_screen_relabels_with_t(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[str, str]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            await pilot.press("enter")
            await settle(app, pilot)
            before = text_of(app, "#detail-title")
            await pilot.press("t")
            await settle(app, pilot)
            after = text_of(app, "#detail-title")
        return before, after

    assert run(scenario) == ("Norns · phase", "Phase")


# ── states ────────────────────────────────────────────────────────────────────────────────────


def test_a_project_without_phases_shows_how_to_fill_the_queue(world: dict[str, Path]) -> None:
    async def scenario() -> str:
        app = make_app(world, project=EMPTY)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return text_of(app, "#queue-state")

    assert run(scenario) == "no phases yet: run `bifrost plan sync`"


def test_a_project_without_a_database_is_not_initialized_everywhere(
    world: dict[str, Path],
) -> None:
    async def scenario() -> list[str]:
        app = make_app(world, project=ABSENT)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return [text_of(app, f"#{key}-state") for key in ("queue", "pending", "verdicts")]

    states = run(scenario)
    assert all("not initialized" in state for state in states)
    assert all("bifrost plan sync" in state for state in states)


def test_a_database_error_is_shown_in_its_tab_and_the_app_stays_up(
    world: dict[str, Path],
) -> None:
    async def scenario() -> tuple[str, bool, bool]:
        app = make_app(world, project=BROKEN)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            message = text_of(app, "#queue-state")
            await pilot.press("t")
            await pilot.pause()
            running = app.is_running
            theme = app.theme == NEUTRAL
        return message, running, theme

    message, running, theme = run(scenario)
    assert message.startswith("error: ")
    assert "not a database" in message
    assert running
    assert theme


def test_an_invalid_memory_file_is_an_error_in_the_memory_tab(world: dict[str, Path]) -> None:
    (world["repo"] / ".bifrost" / "memory.jsonl").write_text("{broken\n", encoding="utf-8")

    async def scenario() -> tuple[str, list[list[str]]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return text_of(app, "#memory-state"), queue_phase_rows(app)

    message, queue_rows = run(scenario)
    assert message.startswith("error: ")
    assert "invalid line" in message
    assert len(queue_rows) == 2  # p-003 is merged: hidden until h


def test_a_project_with_an_unknown_repository_says_so_in_memory(world: dict[str, Path]) -> None:
    async def scenario() -> str:
        app = make_app(world, project=BETA)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return text_of(app, "#memory-state")

    assert "repository path is unknown" in run(scenario)


# ── the other tabs ────────────────────────────────────────────────────────────────────────────


def test_reviews_tab_lists_the_pending_review_and_the_verdicts(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[list[str]], list[list[str]]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return table_rows(app, "#pending-table"), table_rows(app, "#verdicts-table")

    pending, verdicts = run(scenario)
    assert pending == [["1", "p-001", "auth: refresh token", "gemini-1", "normal"]]
    assert verdicts == [["2", "p-002", "↺ changes requested", "gemini-1", "-", "1", "0", "1"]]


def test_agents_tab_shows_the_age_and_the_phase_held(world: dict[str, Path]) -> None:
    async def scenario() -> list[list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return table_rows(app, "#agents-table")

    ((agent, client, age, holds),) = run(scenario)
    assert (agent, client, age, holds) == ("gemini-1", "test", "4m", "p-001")


def test_memory_tab_shows_the_repository_facts(world: dict[str, Path]) -> None:
    async def scenario() -> list[list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return table_rows(app, "#memory-table")

    assert run(scenario) == [
        ["general", "the shop uses Postgres", "f2"],
        ["ci", "run `make check` before review", "f1"],
    ]


def test_events_tab_shows_the_tail_of_the_log(world: dict[str, Path]) -> None:
    async def scenario() -> list[str]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return [row[2] for row in table_rows(app, "#events-table")]

    assert run(scenario) == ["agent_connected", "phase_started", "review_requested"]


def test_selecting_another_project_reloads_the_tabs(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[str], list[str]]:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            first = [row[0] for row in queue_phase_rows(app)]
            options = app.query_one("#projects", OptionList)
            options.focus()
            options.highlighted = 1
            await settle(app, pilot)
            second = [row[0] for row in queue_phase_rows(app)]
        return first, second

    first, second = run(scenario)
    assert first == ["p-001", "p-002", "p-003"]
    assert second == ["p-100"]


# ── width and color ───────────────────────────────────────────────────────────────────────────


def test_at_60_columns_the_status_is_the_glyph_alone_and_projects_wait_behind_p(
    world: dict[str, Path],
) -> None:
    async def scenario() -> tuple[list[str], bool, bool]:
        app = make_app(world)
        async with app.run_test(size=(60, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            statuses = [row[3] for row in queue_phase_rows(app)]
            hidden_before = app.query_one("#projects", OptionList).region.area == 0
            await pilot.press("p")
            await pilot.pause()
            shown_after = app.query_one("#projects", OptionList).region.area > 0
        return statuses, hidden_before, shown_after

    statuses, hidden_before, shown_after = run(scenario)
    assert statuses == ["◐", "↺", "✓"]
    assert hidden_before
    assert shown_after


def test_no_color_uses_ascii_glyphs_and_no_unicode_frame(world: dict[str, Path]) -> None:
    appearance = themes.Appearance(theme=NEUTRAL, ascii_only=True, forced=True)

    async def scenario() -> tuple[list[str], str]:
        app = make_app(world, appearance=appearance)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            statuses = [row[3] for row in queue_phase_rows(app)]
            return statuses, app.export_screenshot()

    statuses, frame = run(scenario)
    assert statuses == ["~ in review", "< changes requested", "+ merged"]
    assert "◐" not in frame
    assert "✓" not in frame


def test_with_no_projects_every_tab_says_so(tmp_path: Path) -> None:
    async def scenario() -> str:
        app = BifrostApp(
            state_root=tmp_path / "none",
            registry=tmp_path / "projects.toml",
            appearance=Appearance(theme=NORDIC, ascii_only=False, forced=False),
        )
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            return text_of(app, "#queue-state")

    assert run(scenario) == "no projects on this machine"


def test_escape_with_the_filter_closed_leaves_focus_where_it_is(world: dict[str, Path]) -> None:
    async def scenario() -> bool:
        app = make_app(world)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            options = app.query_one("#projects", OptionList)
            options.focus()
            await pilot.press("escape")
            await pilot.pause()
            return app.focused is options

    assert run(scenario)


def test_without_a_project_flag_the_first_project_opens(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[list[str], str]:
        app = make_app(world, project=None)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("h")  # merged phases are hidden until h
            await settle(app, pilot)
            return [row[0] for row in queue_phase_rows(app)], text_of(app, "#queue-state")

    rows, state = run(scenario)
    assert rows == ["p-001", "p-002", "p-003"]
    assert state != "no projects on this machine"


# ── verdicts: author, reviewer, superseded ─────────────────────────────────────────────────────


def _verdict(db: Path, review: int, verdict: str, phase: str = "p-002") -> None:
    """A decided review, by the author claude-2 and the reviewer claude-4."""
    _exec(
        db,
        "INSERT INTO reviews (id, phase_id, implemented_by, head_sha, summary, tests,"
        " changed_files, commits, status, claimed_by, verdict, findings, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (review, phase, "claude-2", "abc123", "s", "t", "[]", 1, "DONE", "claude-4",
         verdict, "[]", 1.0),
    )  # fmt: skip


def test_a_superseded_verdict_says_so_and_the_newest_does_not(world: dict[str, Path]) -> None:
    alpha = world["state"] / ALPHA / "state.db"
    _verdict(alpha, 111, "approved")
    _verdict(alpha, 112, "changes_requested")
    _verdict(alpha, 113, "approved", phase="p-003")  # another phase: its newest, not superseded

    async def scenario() -> dict[str, str]:
        app = make_app(world)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            return {row[0]: row[2] for row in table_rows(app, "#verdicts-table")}

    verdicts = run(scenario)

    assert "superseded" in verdicts["111"]
    assert "superseded" not in verdicts["112"]
    assert "superseded" not in verdicts["113"]


def test_the_verdict_table_fits_60_columns_and_keeps_minor_when_wide(
    world: dict[str, Path],
) -> None:
    async def scenario(width: int) -> tuple[int, list[str]]:
        app = make_app(world)
        async with app.run_test(size=(width, 30)) as pilot:
            await settle(app, pilot)
            table = app.query_one("#verdicts-table", DataTable)
            return table.virtual_size.width, [str(c.label) for c in table.columns.values()]

    narrow_width, narrow_labels = run(lambda: scenario(60))
    wide_width, wide_labels = run(lambda: scenario(120))

    assert narrow_width <= 60
    assert "MINOR" not in narrow_labels
    assert "MINOR" in wide_labels
    assert wide_width > 60


def test_a_repaired_superseded_review_does_not_break_or_appear_in_the_reviews_tab(
    world: dict[str, Path],
) -> None:
    alpha = world["state"] / ALPHA / "state.db"
    _verdict(alpha, 111, "approved")
    _exec(
        alpha,
        "INSERT INTO reviews (id, phase_id, implemented_by, head_sha, summary, tests,"
        " changed_files, commits, status, claimed_by, verdict, findings, created_at)"
        " VALUES (114, 'p-002', 'claude-2', 'abc123', 's', 't', '[]', 1, 'SUPERSEDED',"
        " NULL, 'superseded', '[]', 1.0)",
    )

    async def scenario() -> tuple[list[str], str]:
        app = make_app(world)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            return [row[0] for row in table_rows(app, "#verdicts-table")], text_of(
                app, "#verdicts-state"
            )

    listed, state = run(scenario)

    assert "114" not in listed
    assert "111" in listed
    assert "error" not in state
