"""Tests for owner merge rejection (with Norn notes attached) and context-aware TUI footer."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import pytest

from bifrost import brain, core
from bifrost.errors import BifrostError
from bifrost.tui import themes
from tests.conftest import commit_file, phase, settle_workers
from tests.test_brain import make_repo, write_user_config


def _approve_phase(con: Any, repo: Path, phase_id: str) -> int:
    phase(con, phase_id, touches=("a.txt",))
    started = core.start_phase(con, repo, "g1", phase_id, fetch=False)
    wt = Path(started["worktree"])
    commit_file(wt, "a.txt", "v1\n", "feat: v1")
    rev = core.request_review(con, wt, "g1", "impl done", "pytest ok")["review"]
    core.claim_review(con, "c1", rev)
    core.submit_review(con, repo, "c1", rev, "approved", notes="lgtm", fetch=False)
    return int(rev)


# ── core.reject_phase ─────────────────────────────────────────────────────────────────────────


def test_core_reject_phase_returns_approved_phase_to_queue_with_notes(
    con: Any, repo: Path
) -> None:
    _approve_phase(con, repo, "ut-1")
    assert core.phase_status(con, "ut-1") == "APPROVED"

    res = core.reject_phase(
        con,
        "ut-1",
        notes=[{"kind": "note", "title": "Retry logic", "body": "Add exponential backoff"}],
    )
    assert res["status"] == "CHANGES_REQUESTED"
    assert res["verdict"] == "changes_requested"
    assert res["notes_attached"] == 1
    assert core.phase_status(con, "ut-1") == "CHANGES_REQUESTED"

    # Author immediately gets P1 fix work and sees the note in inbox + review_history
    rw = core.ready_work(con, "g1")
    assert rw["queue"][0]["action"] == "fix"
    assert rw["queue"][0]["phase"] == "ut-1"

    msgs = core.inbox(con, "g1")
    latest = msgs[-1]
    assert latest["verdict"] == "changes_requested"
    assert "Retry logic" in latest["notes"]
    assert "Add exponential backoff" in latest["findings"][0]["problem"]


def test_core_reject_phase_in_review_and_validation(con: Any, repo: Path) -> None:
    phase(con, "ut-1", touches=("a.txt",))
    with pytest.raises(BifrostError) as exc_open:
        core.reject_phase(con, "ut-1", "cannot reject open")
    assert exc_open.value.code == "PHASE_STATUS_INVALID"

    started = core.start_phase(con, repo, "g1", "ut-1", fetch=False)
    wt = Path(started["worktree"])
    commit_file(wt, "a.txt", "v1\n", "feat: v1")
    r1 = core.request_review(con, wt, "g1", "wip", "ok")["review"]

    with pytest.raises(BifrostError) as exc_empty:
        core.reject_phase(con, "ut-1", "")
    assert exc_empty.value.code == "REJECT_REASON_REQUIRED"

    res = core.reject_phase(con, "ut-1", "needs tests")
    assert res["review"] == r1
    assert core.phase_status(con, "ut-1") == "CHANGES_REQUESTED"


# ── TUI: reject with attached Norn notes + context-aware footer ──────────────────────────────


def test_tui_reject_from_queue_and_phase_screen_with_attached_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("textual")
    from textual.widgets import DataTable, Input, Static

    from bifrost import owner
    from bifrost.tui.app import BifrostApp
    from bifrost.tui.brain_modal import NewNoteScreen
    from bifrost.tui.dialogs import ConfirmScreen
    from bifrost.tui.screens import PhaseScreen

    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)

    vault = tmp_path / "vault"
    brain.init_vault(vault)
    write_user_config(f'[brain]\nvault_path = "{vault}"\n')

    repo = make_repo(tmp_path / "proj")
    commit_file(repo, "README.md", "# proj\n", "init")
    # Create integ branch to match tests.conftest.phase base_branch="integ"
    core._git(repo, "branch", "integ")  # pyright: ignore[reportPrivateUsage]

    state_root = tmp_path / "state"
    proj_dir = state_root / "proj-11223344"
    proj_dir.mkdir(parents=True)
    db = proj_dir / "state.db"
    con = core.open_db(db)
    try:
        _approve_phase(con, repo, "ut-1")
        phase(con, "ut-2", touches=("b.txt",))
    finally:
        con.close()

    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.proj-11223344]\npath = "{repo}"\n', encoding="utf-8")

    async def scenario() -> None:
        app = BifrostApp(
            state_root=state_root,
            registry=registry,
            appearance=themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=True),
            poll_interval=3600.0,
        )
        async with app.run_test(size=(120, 35)) as pilot:
            await settle_workers(app, pilot)

            # Cursor starts on first phase: ut-1 (APPROVED)
            assert app.check_action("new_brain_note", ()) is True
            assert app.check_action("merge", ()) is True
            assert app.check_action("reject", ()) is True
            assert app.check_action("abandon", ()) is False
            assert app.check_action("claim", ()) is False
            assert app.check_action("ack", ()) is False
            assert app.check_action("toggle_brain_scope", ()) is False
            assert app.check_action("cycle_brain_kind", ()) is False
            assert app.check_action("toggle_picker", ()) is False  # wide terminal

            # Move cursor up to group header -> Norn actions disappear
            table = app.query_one("#queue-table", DataTable)
            table.move_cursor(row=0)
            await pilot.pause()
            assert app.check_action("new_brain_note", ()) is False
            assert app.check_action("merge", ()) is False
            assert app.check_action("reject", ()) is False
            assert app.check_action("abandon", ()) is False
            assert app.check_action("grant", ()) is False

            # Move cursor to ut-2 (OPEN) -> abandon & new_brain_note on; merge & reject off
            ut2_row = next(
                i for i, r in enumerate(table.ordered_rows) if str(r.key.value) == "ut-2"
            )
            table.move_cursor(row=ut2_row)
            await pilot.pause()
            assert app.check_action("new_brain_note", ()) is True
            assert app.check_action("abandon", ()) is True
            assert app.check_action("merge", ()) is False
            assert app.check_action("reject", ()) is False

            # Back to ut-1 (APPROVED): add a note, then open PhaseScreen and reject with `R`
            ut1_row = next(
                i for i, r in enumerate(table.ordered_rows) if str(r.key.value) == "ut-1"
            )
            table.move_cursor(row=ut1_row)
            await pilot.pause()

            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, NewNoteScreen)
            app.screen.query_one("#note-title", Input).value = "Handle empty payload"
            app.screen.query_one("#note-body", Input).value = "Return 400 on empty body"
            await pilot.press("ctrl+s")
            await settle_workers(app, pilot)

            # Open PhaseScreen on ut-1 -> `R` is available while APPROVED
            app._open_phase("ut-1")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            assert app.screen.check_action("reject", ()) is True

            # Press `R`: ConfirmScreen shows the attached note; confirm with `y` (no extra reason!)
            await pilot.press("R")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmScreen)
            effect = str(app.screen.query_one("#dialog-effect", Static).render())
            assert "Handle empty payload" in effect
            await pilot.press("enter")  # ends the field so `y` confirms
            await pilot.pause()
            await pilot.press("y")
            await settle_workers(app, pilot)

            # Back on PhaseScreen: ut-1 is now CHANGES_REQUESTED and `R` is no longer offered
            assert isinstance(app.screen, PhaseScreen)
            assert app.screen.check_action("reject", ()) is False
            detail = str(app.screen.query_one("#detail-text", Static).render())
            assert "Handle empty payload" in detail
            assert "Return 400 on empty body" in detail

    anyio.run(scenario)

    # Verify DB state: agent g1 has ut-1 back as P1 fix with the note in inbox
    con = core.open_db(db)
    try:
        assert core.phase_status(con, "ut-1") == "CHANGES_REQUESTED"
        rw = core.ready_work(con, "g1")
        assert rw["queue"][0]["action"] == "fix" and rw["queue"][0]["phase"] == "ut-1"
        msgs = core.inbox(con, "g1")
        assert any("Return 400 on empty body" in str(m["findings"]) for m in msgs)
    finally:
        con.close()
