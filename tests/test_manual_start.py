"""Tests for manual start of ready Norns (`S` in TUI, `bifrost run --phase`, core bypass of
`max_agents`)."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any

import anyio
import pytest

from bifrost import core, factory_config, factory_run
from bifrost.config import Config
from bifrost.errors import BifrostError
from bifrost.tui import themes
from tests.conftest import commit_file, phase, settle_workers
from tests.test_brain import make_repo


def test_core_start_phase_ignore_agent_limit_bypasses_max_agents_only(
    con: Any, repo: Path
) -> None:
    cfg = Config(max_agents=1)
    phase(con, "ut-1", touches=("a.txt",))
    phase(con, "ut-2", touches=("b.txt",))
    phase(con, "ut-3", touches=("c.txt",), blocked_by=("ut-1",))

    core.start_phase(con, repo, "g1", "ut-1", config=cfg, fetch=False)

    # Normal start_phase refuses because max_agents=1 is already reached
    with pytest.raises(BifrostError) as exc_limit:
        core.start_phase(con, repo, "g2", "ut-2", config=cfg, fetch=False)
    assert exc_limit.value.code == "AGENT_LIMIT"

    # Manual start (ignore_agent_limit=True) succeeds on ready phase ut-2
    res = core.start_phase(
        con, repo, "g2", "ut-2", config=cfg, fetch=False, ignore_agent_limit=True
    )
    assert res["phase"] == "ut-2"
    assert core.phase_status(con, "ut-1", config=cfg) == "IN_PROGRESS"
    assert core.phase_status(con, "ut-2", config=cfg) == "IN_PROGRESS"

    # Blocked phase ut-3 is still refused (not ready)
    with pytest.raises(BifrostError) as exc_blocked:
        core.start_phase(
            con, repo, "g3", "ut-3", config=cfg, fetch=False, ignore_agent_limit=True
        )
    assert exc_blocked.value.code == "PHASE_BLOCKED"


def test_factory_run_phase_bypasses_max_agents_and_runs_in_background_thread(
    con: Any, repo: Path, tmp_path: Path
) -> None:
    cfg = Config(max_agents=1)
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text("max_agents = 1\n", encoding="utf-8")
    phase(con, "ut-1", touches=("a.txt",))
    phase(con, "ut-2", touches=("b.txt",))
    core.start_phase(con, repo, "g1", "ut-1", config=cfg, fetch=False)

    # Fake client that connects via MCP stdio, starts ut-2 (exceeding max_agents=1), commits
    # b.txt and requests review
    bifrost_root = str(Path(core.__file__).resolve().parents[1])
    script = tmp_path / "fake_impl.py"
    script.write_text(
        f"""
import asyncio, os, subprocess, sys
from pathlib import Path
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

async def main():
    env = dict(os.environ)
    env["PYTHONPATH"] = {bifrost_root!r}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bifrost.server"],
        env=env,
    )
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        res = await s.call_tool("start_phase", {{"phase_id": os.environ["BIFROST_PHASE"]}})
        assert not res.is_error, res.content
        wt = Path(res.structured_content["worktree"])
        (wt / "b.txt").write_text("manual\\n")
        subprocess.run(["git", "-C", str(wt), "add", "b.txt"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-q", "-m", "feat: b"], check=True)
        rev = await s.call_tool(
            "request_review", {{"summary": "done", "tests": "ok", "cwd": str(wt)}}
        )
        assert not rev.is_error, rev.content

asyncio.run(main())
""",
        encoding="utf-8",
    )

    role = factory_config.Role(command=(sys.executable, str(script)), family="gemini")
    factory = factory_config.Factory(
        impl=role,
        fix=role,
        rev=factory_config.Role(command=(sys.executable, "-c", "pass"), family="claude"),
        timeout_s=60,
        max_attempts=2,
        max_runs=1,
        log_keep=10,
        client_error_patterns=(),
        client_error_exit_codes=(),
    )

    db_path = tmp_path / "estado" / "state.db"
    done_box: list[factory_run.Done] = []
    err_box: list[BaseException] = []

    def worker() -> None:
        c = core.open_db(db_path)
        try:
            done_box.append(
                factory_run.run_phase(
                    c, repo, factory, "ut-2", config=cfg, ignore_agent_limit=True
                )
            )
        except BaseException as exc:
            err_box.append(exc)
        finally:
            c.close()

    # Run outside main thread to prove TUI worker compatibility (no SIGALRM main-thread error)
    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=30)
    assert not err_box, err_box
    assert len(done_box) == 1
    assert done_box[0].outcome == "ok", done_box[0]
    assert core.phase_status(con, "ut-2", config=cfg) == "IN_REVIEW"


def test_tui_manual_start_shortcut_visibility_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("textual")
    from textual.widgets import DataTable

    from bifrost.tui.app import BifrostApp
    from bifrost.tui.dialogs import ConfirmScreen
    from bifrost.tui.screens import PhaseScreen

    monkeypatch.setenv("BIFROST_AGENT", "manual-1")
    # Ensure no [factory] entry in isolated user config so direct start_phase runs
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))

    repo = make_repo(tmp_path / "proj")
    commit_file(repo, "README.md", "# proj\n", "init")
    core._git(repo, "branch", "integ")  # pyright: ignore[reportPrivateUsage]
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text("max_agents = 1\n", encoding="utf-8")

    state_root = tmp_path / "state"
    proj_dir = state_root / "proj-11223344"
    proj_dir.mkdir(parents=True)
    db = proj_dir / "state.db"
    con = core.open_db(db)
    try:
        cfg = Config(max_agents=1)
        phase(con, "ut-1", touches=("a.txt",), priority=1)
        phase(con, "ut-2", touches=("b.txt",), priority=2)
        phase(con, "ut-3", touches=("c.txt",), blocked_by=("ut-1",), priority=3)
        phase(con, "ut-4", touches=("d.txt",), priority=4)
        core.start_phase(con, repo, "g1", "ut-1", config=cfg, fetch=False)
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
            table = app.query_one("#queue-table", DataTable)

            def move(phase_id: str) -> None:
                idx = next(
                    i for i, r in enumerate(table.ordered_rows) if str(r.key.value) == phase_id
                )
                table.move_cursor(row=idx)

            # ut-1 is IN_PROGRESS -> S start hidden
            move("ut-1")
            await pilot.pause()
            assert app.check_action("start_phase", ()) is False

            # ut-3 is blocked by ut-1 -> S start hidden
            move("ut-3")
            await pilot.pause()
            assert app.check_action("start_phase", ()) is False

            # ut-2 is ready (even though max_agents=1 is full!) -> S start offered!
            move("ut-2")
            await pilot.pause()
            assert app.check_action("start_phase", ()) is True

            await pilot.press("S")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmScreen)
            await pilot.press("enter")
            await settle_workers(app, pilot)

            # ut-2 is now IN_PROGRESS alongside ut-1 (bypassed max_agents=1)
            assert app._queue_status("ut-2") == "IN_PROGRESS"  # pyright: ignore[reportPrivateUsage]

            # PhaseScreen on ut-4 (ready) offers S, starts it; PhaseScreen on ut-3 (blocked) hides S
            app._open_phase("ut-3")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            assert app.screen.check_action("start_phase", ()) is False
            await pilot.press("escape")
            await pilot.pause()

            app._open_phase("ut-4")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            assert app.screen.check_action("start_phase", ()) is True
            await pilot.press("S")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmScreen)
            await pilot.press("enter")
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            assert app.screen.check_action("start_phase", ()) is False

    anyio.run(scenario)

    con = core.open_db(db)
    try:
        assert core.phase_status(con, "ut-2") == "IN_PROGRESS"
        assert core.phase_status(con, "ut-4") == "IN_PROGRESS"
    finally:
        con.close()
    assert os.environ.get("BIFROST_AGENT") == "manual-1"
