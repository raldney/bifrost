"""The reversible actions in the app, driven with Pilot: keys per tab, the confirmation modal
(confirm, cancel, validation), the core's error, a busy database, disabled actions with their
reason, and the reload after a write. Real state databases are built with the core's own calls.
Skipped without the `tui` extra."""

import sqlite3
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.app import App
from textual.pilot import Pilot
from textual.widgets import DataTable, Input, Static, TabbedContent

from bifrost import core
from bifrost.tui import actions, dialogs, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import PhaseScreen
from bifrost.tui.themes import NORDIC
from tests.conftest import commit_file, phase

ALPHA = "alpha-1a2b3c4d"
BETA = "beta-5e6f7a8b"
DELTA = "delta-0f1e2d3c"
Notice = tuple[str, str]


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    import asyncio

    return asyncio.run(scenario())


def make_app(
    tmp_path: Path, project: str | None = "alpha", opener: actions.Opener = core.open_db
) -> BifrostApp:
    return BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=themes.Appearance(theme=NORDIC, ascii_only=False, forced=False),
        project=project,
        poll_interval=60.0,
        opener=opener,
    )


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[Notice]:
    """Every notification as (severity, message), recorded before it is shown."""
    seen: list[Notice] = []
    real = BifrostApp.notify

    def record(self: BifrostApp, message: object, **options: Any) -> None:
        seen.append((str(options.get("severity", "information")), str(message)))
        real(self, message, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(BifrostApp, "notify", record)
    return seen


@pytest.fixture
def world(tmp_path: Path, repo: Path) -> dict[str, Path]:
    """alpha: p-1 with a review waiting (author gemini-1), p-2 with a verdict for its author
    gemini-2 (changes_requested by claude-rev), p-3 ready. Its worktrees name the repository, so
    the app knows it. beta: one phase and no worktree, so its repository is unknown. delta: only
    a registry entry, no database."""
    state = tmp_path / "state"
    alpha = state / ALPHA / "state.db"
    con = core.open_db(alpha)
    try:
        phase(con, "p-1", touches=("a.txt",))
        phase(con, "p-2", touches=("b.txt",))
        phase(con, "p-3", touches=("c.txt",))
        first = core.start_phase(con, repo, "gemini-1", "p-1", fetch=False)
        commit_file(Path(first["worktree"]), "a.txt")
        core.request_review(con, Path(first["worktree"]), "gemini-1", "resumo", "ok")
        second = core.start_phase(con, repo, "gemini-2", "p-2", fetch=False)
        commit_file(Path(second["worktree"]), "b.txt")
        review = int(
            core.request_review(con, Path(second["worktree"]), "gemini-2", "r", "ok")["review"]
        )
        core.claim_review(con, "claude-rev", review)
        core.submit_review(
            con, repo, "claude-rev", review, "changes_requested", fetch=False,
            findings=[{"file": "b.txt", "line": 1, "problem": "falta", "expected": "teste"}],
        )  # fmt: skip
    finally:
        con.close()
    beta = state / BETA / "state.db"
    con = core.open_db(beta)
    try:
        phase(con, "b-1")
    finally:
        con.close()
    (tmp_path / "projects.toml").write_text(f'[projects.{DELTA}]\npath = "{repo}"\n')
    return {"alpha": alpha, "beta": beta, "repo": repo}


async def settle(app: App[None], pilot: Pilot[None]) -> None:
    await app.workers.wait_for_complete()
    await pilot.pause()


def tab(app: App[None], pane: str) -> None:
    app.query_one(TabbedContent).active = pane


def table(app: App[None], selector: str) -> DataTable[Any]:
    return app.query_one(selector, DataTable)


def cell(app: App[None], selector: str, column: int) -> str:
    t = table(app, selector)
    return str(t.get_row(t.ordered_rows[t.cursor_row].key)[column].plain)


def state(app: App[None]) -> str:
    return str(app.query_one("#action-state", Static).content)


def is_dialog(app: App[None]) -> bool:
    return isinstance(app.screen, dialogs.ConfirmScreen)


def dialog_text(app: App[None], selector: str) -> str:
    return str(app.screen.query_one(selector, Static).content)


def snapshot(folder: Path) -> dict[str, bytes]:
    """The bytes of a project folder: the database and any write-ahead content. A read-only
    connection creates an empty `-wal` and a `-shm` index (a cache); neither holds data, so an
    empty `-wal` and every `-shm` are left out."""
    files: dict[str, bytes] = {}
    for p in folder.iterdir():
        if not p.is_file() or p.name.endswith("-shm"):
            continue
        data = p.read_bytes()
        if p.name.endswith("-wal") and not data:
            continue
        files[p.name] = data
    return files


def review_row(db: Path, review: int) -> tuple[Any, ...]:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return tuple(
            con.execute(
                "SELECT status, claimed_by, acked FROM reviews WHERE id=?", (review,)
            ).fetchone()
        )
    finally:
        con.close()


def review_ids(db: Path) -> list[int]:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return [int(r[0]) for r in con.execute("SELECT id FROM reviews ORDER BY id")]
    finally:
        con.close()


def extra_rounds(db: Path) -> dict[str, int]:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return {str(r[0]): int(r[1]) for r in con.execute("SELECT id, extra_rounds FROM phases")}
    finally:
        con.close()


# ── keys per tab ─────────────────────────────────────────────────────────────────────────────


def test_each_key_is_offered_only_on_its_tab(world: dict[str, Path]) -> None:
    async def scenario() -> dict[str, list[bool | None]]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            seen: dict[str, list[bool | None]] = {}
            for pane in ("queue", "reviews", "agents"):
                tab(app, pane)
                await pilot.pause()
                for action in ("claim", "grant", "ack", "plan_sync"):
                    seen.setdefault(action, []).append(app.check_action(action, ()))
            return seen

    seen = run(scenario)

    assert seen["claim"] == [False, True, False]  # queue, reviews, agents
    assert seen["ack"] == [False, True, False]
    assert seen["grant"] == [True, False, False]
    assert seen["plan_sync"] == [True, True, True]


# ── claim ────────────────────────────────────────────────────────────────────────────────────


def test_claim_confirmed_writes_the_claim_and_reloads_the_waiting_list(
    world: dict[str, Path], notices: list[Notice], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")

    async def scenario() -> tuple[int, bool]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
            opened = is_dialog(app)
            await pilot.press("enter")
            await settle(app, pilot)
            return table(app, "#pending-table").row_count, opened

    rows_left, opened = run(scenario)

    review = review_ids(world["alpha"])[0]
    assert opened
    assert review_row(world["alpha"], review)[:2] == ("CLAIMED", "claude-rev")
    assert rows_left == 0  # the claimed review left the waiting list, without a keypress
    assert ("information", f"review {review} claimed by claude-rev") in notices


def test_claim_dialog_shows_the_exact_effect_and_the_cli_line(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")

    async def scenario() -> tuple[str, str]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
            return dialog_text(app, "#dialog-effect"), dialog_text(app, "#dialog-command")

    effect, command = run(scenario)

    review = review_ids(world["alpha"])[0]
    assert f"review {review}" in effect and "claude-rev" in effect and "p-1" in effect
    assert command.startswith("bifrost ") and f"claim {review} --agent claude-rev" in command
    assert f"--db {world['alpha']}" in command


def test_claim_cancelled_with_escape_changes_no_byte(
    world: dict[str, Path], notices: list[Notice], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")
    folder = world["alpha"].parent  # the project folder
    before = snapshot(folder)

    async def scenario() -> bool:
        app = make_app(folder.parents[1])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
            await pilot.press("escape")
            await settle(app, pilot)
            return is_dialog(app)

    still_open = run(scenario)

    assert not still_open
    assert snapshot(folder) == before
    assert not [n for n in notices if n[0] == "error"]


def test_a_core_error_is_shown_and_the_app_stays_up(
    world: dict[str, Path], notices: list[Notice], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")
    review = review_ids(world["alpha"])[0]

    async def scenario() -> tuple[bool, bool]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            con = core.open_db(world["alpha"])
            try:
                core.claim_review(con, "other-9", review)  # someone else claims it meanwhile
            finally:
                con.close()
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c", "enter")
            await settle(app, pilot)
            return app.is_running, is_dialog(app)

    running, dialog_open = run(scenario)

    assert running and not dialog_open
    assert review_row(world["alpha"], review)[:2] == ("CLAIMED", "other-9")
    assert any(sev == "error" and "is not available" in message for sev, message in notices)


def test_a_busy_database_is_reported_and_a_retry_succeeds(
    world: dict[str, Path], notices: list[Notice], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BIFROST_AGENT", "claude-rev")
    review = review_ids(world["alpha"])[0]

    def short(path: Path) -> sqlite3.Connection:
        con = core.open_db(path)
        con.execute("PRAGMA busy_timeout = 100")
        return con

    holder = sqlite3.connect(world["alpha"], isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    async def busy() -> bool:
        app = make_app(world["alpha"].parents[2], opener=short)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c", "enter")
            await settle(app, pilot)
            return app.is_running

    try:
        running = run(busy)
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert running
    assert any(sev == "error" and "locked" in message for sev, message in notices)
    assert review_row(world["alpha"], review)[:2] == ("PENDING", None)

    async def retry() -> None:
        app = make_app(world["alpha"].parents[2], opener=short)
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c", "enter")
            await settle(app, pilot)

    run(retry)

    assert review_row(world["alpha"], review)[:2] == ("CLAIMED", "claude-rev")


# ── grant ────────────────────────────────────────────────────────────────────────────────────


def test_grant_confirmed_writes_the_count_on_the_selected_phase(
    world: dict[str, Path], notices: list[Notice]
) -> None:
    async def scenario() -> None:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("g")
            await pilot.pause()
            await pilot.press("backspace", "2", "enter")
            await settle(app, pilot)

    run(scenario)

    assert extra_rounds(world["alpha"]) == {"p-1": 2, "p-2": 0, "p-3": 0}
    assert ("information", "phase p-1: cap is now 5 returns") in notices


def test_grant_refuses_zero_inside_the_dialog_and_changes_nothing(
    world: dict[str, Path], notices: list[Notice]
) -> None:
    folder = world["alpha"].parent  # the project folder
    before = snapshot(folder)

    async def scenario() -> tuple[bool, str]:
        app = make_app(folder.parents[1])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("g")
            await pilot.pause()
            await pilot.press("backspace", "0", "enter")
            await pilot.pause()
            return is_dialog(app), dialog_text(app, "#dialog-error")

    still_open, error = run(scenario)

    assert still_open and "at least 1" in error
    assert snapshot(folder) == before


# ── ack ──────────────────────────────────────────────────────────────────────────────────────


def test_ack_confirmed_with_y_marks_the_verdict_read_for_its_author(
    world: dict[str, Path], notices: list[Notice]
) -> None:
    review = review_ids(world["alpha"])[-1]

    async def scenario() -> None:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            table(app, "#verdicts-table").focus()
            await pilot.pause()
            await pilot.press("k")
            await pilot.pause()
            await pilot.press("y")
            await settle(app, pilot)

    run(scenario)

    assert review_row(world["alpha"], review)[2] == 1
    assert any(sev == "information" and "acknowledged for gemini-2" in m for sev, m in notices)


# ── plan sync ────────────────────────────────────────────────────────────────────────────────


def units_in(repo: Path) -> None:
    folder = repo / "docs" / "plans" / "unidades"
    folder.mkdir(parents=True)
    (folder / "_comum.md").write_text("# Regras\n")
    (folder / "ut-1.md").write_text(
        '+++\nid = "pjc-1"\ntitle = "Base"\nlane = "A"\npriority = 1\n+++\n\n# Ficha\n'
    )


def test_plan_sync_confirmed_adds_the_units_to_the_queue(
    world: dict[str, Path], notices: list[Notice]
) -> None:
    units_in(world["repo"])

    async def scenario() -> list[str]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("s")
            await pilot.pause()
            assert "plan sync" in dialog_text(app, "#dialog-command")
            await pilot.press("enter")
            await settle(app, pilot)
            return [str(r.key.value) for r in table(app, "#queue-table").ordered_rows]

    ids = run(scenario)

    assert "pjc-1" in ids
    assert any(sev == "information" and "plan sync: 1 phases" in m for sev, m in notices)


def test_plan_sync_refuses_a_folder_that_is_not_there(world: dict[str, Path]) -> None:
    async def scenario() -> tuple[bool, str]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("s")
            await pilot.pause()
            await pilot.press("n", "o", "p", "e", "enter")
            await pilot.pause()
            return is_dialog(app), dialog_text(app, "#dialog-error")

    still_open, error = run(scenario)

    assert still_open and "is not a folder" in error


# ── disabled actions say why ─────────────────────────────────────────────────────────────────


def test_claim_with_nothing_waiting_says_so(world: dict[str, Path], notices: list[Notice]) -> None:
    async def scenario() -> tuple[str, bool]:
        app = make_app(world["beta"].parents[2], project="beta")
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
            return state(app), is_dialog(app)

    shown, opened = run(scenario)

    assert not opened
    assert "no review is waiting" in shown
    assert ("warning", "no review is waiting for a reviewer") in notices


def test_plan_sync_without_a_known_repository_says_why(
    world: dict[str, Path], notices: list[Notice]
) -> None:
    async def scenario() -> tuple[str, bool]:
        app = make_app(world["beta"].parents[2], project="beta")
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("s")
            await pilot.pause()
            return state(app), is_dialog(app)

    shown, opened = run(scenario)

    assert not opened and "repository path is unknown" in shown
    assert any("repository path is unknown" in m for _, m in notices)


def test_a_project_without_a_database_refuses_and_creates_no_database(
    world: dict[str, Path],
) -> None:
    folder = world["alpha"].parents[1] / DELTA

    async def scenario() -> list[str]:
        app = make_app(world["alpha"].parents[2], project="delta")
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            messages = []
            for key in ("g", "s"):
                await pilot.press(key)
                await pilot.pause()
                messages.append(state(app))
            return messages

    messages = run(scenario)

    assert all("not initialized" in m for m in messages)
    assert not folder.exists()


def test_a_write_key_on_a_tab_it_does_not_belong_to_does_nothing(world: dict[str, Path]) -> None:
    async def scenario() -> bool:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            await pilot.press("c")  # the queue tab: claim belongs to the reviews tab
            await pilot.pause()
            return is_dialog(app)

    assert not run(scenario)


def test_the_phase_detail_screen_offers_no_writes(world: dict[str, Path]) -> None:
    async def scenario() -> bool:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            app.push_screen(PhaseScreen(app.selected, "p-1", theme=NORDIC, ascii_only=False))  # type: ignore[arg-type]
            await pilot.pause()
            return app.check_action("grant", ()) is False and isinstance(app.screen, PhaseScreen)

    assert run(scenario)


def test_the_write_keys_do_not_clash_with_the_existing_ones(world: dict[str, Path]) -> None:
    async def scenario() -> list[str]:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            return [b.key for b in app.BINDINGS]

    keys = run(scenario)

    assert len(keys) == len(set(keys))
    assert {"c", "g", "k", "s", "t", "p", "q"} <= set(keys)


def test_the_claim_agent_is_empty_without_bifrost_agent(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BIFROST_AGENT", raising=False)

    async def scenario() -> str:
        app = make_app(world["alpha"].parents[2])
        async with app.run_test(size=(120, 30)) as pilot:
            await settle(app, pilot)
            tab(app, "reviews")
            await pilot.pause()
            await pilot.press("c")
            await pilot.pause()
            return app.screen.query_one("#field-agent", Input).value

    assert run(scenario) == ""
