"""Tests for real-time worktree activity inspection, log tailing, Live tab and live PhaseScreen."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.tui import activity, themes
from tests.conftest import commit_file, phase


def test_tail_file_reads_last_lines_and_handles_large_files(tmp_path: Path):
    log = tmp_path / "server.log"
    lines = [f"line-{i:04d} " + ("x" * 100) for i in range(1000)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tailed = activity.tail_file(log, max_lines=5, max_bytes=4096)
    assert len(tailed) == 5
    assert tailed[-1] == lines[-1]
    assert tailed[0] == lines[-5]


def test_latest_runner_log_picks_newest(tmp_path: Path):
    logs = tmp_path / "factory" / "logs"
    logs.mkdir(parents=True)
    older = logs / "run-1.log"
    newer = logs / "run-2.log"
    older.write_text("old\n", encoding="utf-8")
    newer.write_text("new\n", encoding="utf-8")
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))

    assert activity.latest_runner_log(tmp_path) == newer


def test_read_live_inspects_active_worktree_commits_dirty_files_and_logs(con, repo, tmp_path):
    phase(con, "live-1", touches=("**",))
    started = core.start_phase(con, repo, "gemini-1", "live-1", fetch=False)
    wt = Path(started["worktree"])
    commit_file(wt, "feature.py", "print('hello')\n", "feat: add feature")
    (wt / "draft.py").write_text("# work in progress\n", encoding="utf-8")

    db_path = tmp_path / "estado" / "state.db"
    state_dir = db_path.parent
    (state_dir / "server.log").write_text("12:00 gemini-1 start_phase ok\n", encoding="utf-8")
    runner_logs = state_dir / "factory" / "logs"
    runner_logs.mkdir(parents=True)
    (runner_logs / "01.log").write_text("running agent...\nstep 2 done\n", encoding="utf-8")

    project = overview.Project(id="p", name="p", db=db_path, has_db=True, repo=repo)
    snap = activity.read_live(project)

    assert len(snap.worktrees) == 1
    entry = snap.worktrees[0]
    assert entry.phase_id == "live-1"
    assert entry.agent == "gemini-1"
    assert entry.exists is True
    assert any("feat: add feature" in c for c in entry.commits)
    assert any("draft.py" in f for f in entry.changed_files)
    assert entry.dirty_count == 1
    assert "feature.py" in entry.branch_stat or "1 file changed" in entry.branch_stat
    assert snap.server_log.lines == ("12:00 gemini-1 start_phase ok",)
    assert snap.runner_log.lines == ("running agent...", "step 2 done")


def test_live_tab_and_phase_screen_update_in_real_time(con, repo, tmp_path):
    pytest.importorskip("textual")
    from textual.widgets import RichLog, Static, TabbedContent

    from bifrost.tui.app import BifrostApp
    from tests.conftest import settle_workers

    phase(con, "live-1", touches=("**",))
    started = core.start_phase(con, repo, "gemini-1", "live-1", fetch=False)
    wt = Path(started["worktree"])
    (wt / "wip.txt").write_text("initial\n", encoding="utf-8")

    db_path = tmp_path / "estado" / "state.db"
    state_root = db_path.parents[1]
    (db_path.parent / "server.log").write_text("12:01 gemini-1 ready_work\n", encoding="utf-8")
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.{db_path.parent.name}]\npath = "{repo}"\n', encoding="utf-8")

    async def scenario() -> None:
        app = BifrostApp(
            state_root=state_root,
            registry=registry,
            appearance=themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=False),
            poll_interval=3600.0,
        )
        async with app.run_test(size=(110, 32)) as pilot:
            await settle_workers(app, pilot)
            await pilot.press("l")
            await settle_workers(app, pilot)
            assert app.query_one(TabbedContent).active == "live"
            table = app._table("#live-wt-table")
            assert table.row_count == 1
            detail_text = str(app.query_one("#live-wt-detail", Static).render())
            assert "wip.txt" in detail_text
            log_view = app.query_one("#live-log-view", RichLog)
            assert len(log_view.lines) >= 1

            # Mutate the worktree & server.log and reload: the Live tab reflects both immediately
            (wt / "second.txt").write_text("more work\n", encoding="utf-8")
            (db_path.parent / "server.log").write_text(
                "12:01 gemini-1 ready_work\n12:02 gemini-1 request_review\n",
                encoding="utf-8",
            )
            await pilot.press("r")
            await settle_workers(app, pilot)
            updated_detail = str(app.query_one("#live-wt-detail", Static).render())
            assert "second.txt" in updated_detail
            assert len(log_view.lines) >= 2

            # Toggle log source with `v`
            await pilot.press("v")
            await pilot.pause()
            assert app._live_source == "server"

            # Open PhaseScreen from Live tab and verify live worktree section appears
            app._open_phase("live-1")
            await settle_workers(app, pilot)
            screen_text = str(app.screen.query_one("#detail-text", Static).render())
            assert "live worktree" in screen_text
            assert "second.txt" in screen_text

    asyncio.run(scenario())
