"""Acceptance criteria of docs/plans/tui.md that no other test names directly. The mapping of every
criterion to its test is in the plan's report (see the table in the test module docstrings and the
PR). Skipped without the `tui` extra.

AC1 (discovery, creates nothing) is covered by tests/test_tui_app.py and tests/test_overview.py.
AC4 (merge from the TUI) by tests/test_tui_critical.py. AC5 (themes, NO_COLOR) by
tests/test_tui_app.py, tests/test_tui_themes.py and tests/test_tui_cli.py. AC7 is the gate list.
"""

import asyncio
import json
import shutil
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, Static, TabbedContent

from bifrost import cli, core
from bifrost.tui import dialogs, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import HelpScreen
from bifrost.tui.themes import NORDIC
from tests.test_tui_writes import make_app

WAIT_S = 30.0


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(asyncio.wait_for(scenario(), WAIT_S))


def rows_of(app: BifrostApp, selector: str) -> list[list[str]]:
    table = app.query_one(selector, DataTable)
    return [[str(c.plain) for c in table.get_row(r.key)] for r in table.ordered_rows]


def cli_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> Any:
    assert cli.main(argv) == 0
    return json.loads(capsys.readouterr().out)


def share_with_cli(world: dict[str, Path], repo: Path) -> None:
    """The CLI finds its database by repository identity under the (isolated) home; the TUI's
    fixture keeps the same database under its own folder. Copy it where the CLI looks."""
    target = core.state_path(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(world["alpha"], target)


# ── AC2: the queue, reviews and agents tabs show what the CLI shows for the same project ──────


def test_acceptance_2_queue_reviews_and_agents_match_the_cli(
    world: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = world["repo"]
    share_with_cli(world, repo)
    cli_status = cli_json(["--repo", str(repo), "status"], capsys)["phases"]
    cli_pending = cli_json(["--repo", str(repo), "pending"], capsys)
    cli_agents = cli_json(["--repo", str(repo), "agents"], capsys)

    async def scenario() -> tuple[list[list[str]], list[list[str]], list[list[str]]]:
        app = make_app(world["alpha"].parents[2], project="alpha")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("h")  # the CLI lists merged phases too: show the history
            await app.workers.wait_for_complete()
            await pilot.pause()
            return (
                [r for r in rows_of(app, "#queue-table") if r[1]],  # phase rows, not headers
                rows_of(app, "#pending-table"),
                rows_of(app, "#agents-table"),
            )

    queue_rows, pending_rows, agent_rows = run(scenario)

    # The queue: the same phases, in the same order, each with the status the CLI derives.
    assert [row[0] for row in queue_rows] == [p["id"] for p in cli_status]
    for row, phase in zip(queue_rows, cli_status, strict=True):
        key = themes.phase_status_key(phase["status"])
        assert row[3] == themes.status_cell(key, wide=True, ascii_only=False)
    # The waiting reviews: the same review ids and phases.
    assert [int(r[0]) for r in pending_rows] == [r["review"] for r in cli_pending]
    assert [r[1] for r in pending_rows] == [r["phase"] for r in cli_pending]
    # The agents: the same sessions.
    assert sorted(r[0] for r in agent_rows) == sorted(a["agent"] for a in cli_agents)


# ── AC3: a new event shows up on the next poll, without a keypress ───────────────────────────


def test_acceptance_3_a_new_event_shows_on_the_next_poll_without_a_keypress(
    world: dict[str, Path],
) -> None:
    """The poll is the only path here: the timer is set to an hour, so the change can only come
    from the poll that `poll_now` runs. The real-time bound (2 s) is checked in a PTY run, not
    here."""
    db = world["alpha"]
    review = int(
        core.open_db(db).execute("SELECT id FROM reviews WHERE verdict IS NULL").fetchone()[0]
    )

    async def scenario() -> tuple[int, int, int, int]:
        app = BifrostApp(
            state_root=db.parents[1],
            registry=db.parents[2] / "projects.toml",
            appearance=themes.Appearance(theme=NORDIC, ascii_only=False, forced=False),
            project="alpha",
            poll_interval=3600.0,
        )
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            before = (
                app.query_one("#events-table", DataTable).row_count,
                app.query_one("#pending-table", DataTable).row_count,
            )
            con = core.open_db(db)
            try:
                core.claim_review(con, "claude-live", review)  # writes a review_claimed event
            finally:
                con.close()
            await app.poll_now()
            await app.workers.wait_for_complete()
            await pilot.pause()
            after = (
                app.query_one("#events-table", DataTable).row_count,
                app.query_one("#pending-table", DataTable).row_count,
            )
            return (*before, *after)

    events_before, pending_before, events_after, pending_after = run(scenario)

    assert events_after == events_before + 1  # the event is on the events tab
    assert pending_after == pending_before - 1  # and the waiting list reflects it


# ── AC6: at 60x16 every action is still reachable ────────────────────────────────────────────


# (tab, key, what the key does there: "dialog", "refusal" or "help" or "filter" or "picker")
REACHABLE: tuple[tuple[str, str, str], ...] = (
    ("queue", "g", "dialog"),
    ("queue", "m", "refusal"),  # the phase is not approved: the reason is shown
    ("queue", "a", "dialog"),
    ("queue", "/", "filter"),
    ("reviews", "c", "dialog"),
    ("reviews", "k", "dialog"),
    ("agents", "s", "dialog"),
    ("queue", "?", "help"),
    ("queue", "p", "picker"),
)


@pytest.mark.parametrize(("tab", "key", "expected"), REACHABLE)
def test_acceptance_6_every_action_is_reachable_at_60_by_16(
    world: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tab: str,
    key: str,
    expected: str,
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")

    async def scenario() -> dict[str, Any]:
        app = make_app(world["alpha"].parents[2], project="alpha")
        async with app.run_test(size=(60, 16)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.query_one(TabbedContent).active = tab
            await pilot.pause()
            await pilot.press(key)
            await pilot.pause()
            return {
                "running": app.is_running,
                "dialog": isinstance(app.screen, dialogs.ConfirmScreen),
                "help": isinstance(app.screen, HelpScreen),
                "picker": app.screen.has_class("-picker"),
                "filter": app.query_one("#queue-filter").display,
                "notice": str(app.query_one("#action-state", Static).content),
            }

    seen = run(scenario)
    reached = {
        "dialog": seen["dialog"],
        "refusal": bool(seen["notice"]),
        "help": seen["help"],
        "picker": seen["picker"],
        "filter": seen["filter"],
    }[expected]

    assert seen["running"]
    assert reached, f"{key} on {tab} at 60x16 did not reach: {expected}"
    if expected == "refusal":
        assert "APPROVED" in seen["notice"]


def test_acceptance_6_the_tabs_fit_at_the_floor(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[bool, list[str]]:
        app = make_app(world["alpha"].parents[2], project="alpha")
        async with app.run_test(size=(60, 16)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            tabs = app.query_one(TabbedContent)
            return tabs.display, [str(t.label) for t in tabs.query("Tab")]

    shown, labels = run(scenario)

    assert shown
    assert len(labels) == 8  # every tab is still there at 60 columns
