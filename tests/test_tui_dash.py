"""Tests for the Dashboard tab (`Yggdrasil · dash` / `Dash`) and `overview.agent_stats`."""

from __future__ import annotations

from pathlib import Path

import anyio
from textual.widgets import DataTable, TabbedContent

from bifrost import core, overview
from bifrost.tui import dash
from bifrost.tui.app import BifrostApp
from bifrost.tui.themes import NEUTRAL, NORDIC, Appearance


def _run(coro):  # type: ignore[no-untyped-def]
    return anyio.run(coro)


def test_compute_kpis_excludes_dropped_from_alive() -> None:
    queue = (
        overview.QueueItem("p1", "one", 1, None, "MERGED", None, "b1"),
        overview.QueueItem("p2", "two", 2, None, "APPROVED", None, "b2"),
        overview.QueueItem("p3", "three", 3, None, "BLOCKED", None, "b3"),
        overview.QueueItem("p4", "four", 4, None, "DROPPED", None, "b4"),
    )
    pending = (overview.PendingReview(1, "p2", "two", "claude", "b2", "sha", "sum", "high"),)
    agents = (overview.AgentSession("claude", "s1", 123, "cli", None, 1.0, 10.0),)
    kpis = dash.compute_kpis(queue, pending, agents, memory_count=5, brain_recent=3)
    assert kpis.merged == 1
    assert kpis.alive == 3
    assert kpis.pct == 33
    assert kpis.pending == 1
    assert kpis.approved == 1
    assert kpis.blocked == 1
    assert kpis.online == 1
    assert kpis.memory_count == 5
    assert kpis.brain_recent == 3


def test_progress_bar_unicode_and_ascii() -> None:
    assert dash.progress_bar(1, 2, width=4, ascii_only=False) == "[██░░] 1/2 50%"
    assert dash.progress_bar(1, 2, width=4, ascii_only=True) == "[##--] 1/2 50%"
    assert dash.progress_bar(0, 0, width=4, ascii_only=True) == "[----] 0/0 0%"


def test_build_attention_orders_by_urgency() -> None:
    queue = (
        overview.QueueItem("p1", "blocked", 1, None, "BLOCKED", None, "b1"),
        overview.QueueItem("p2", "ready-merge", 2, None, "APPROVED", None, "b2"),
        overview.QueueItem("p3", "needs-fix", 3, None, "CHANGES_REQUESTED", None, "b3"),
    )
    pending = (
        overview.PendingReview(10, "p4", "low-rev", "a", "b4", "sha4", "s4", "low"),
        overview.PendingReview(11, "p5", "crit-rev", "a", "b5", "sha5", "s5", "critical"),
    )
    items = dash.build_attention(queue, pending, ascii_only=True)
    assert [(i.kind, i.ref) for i in items] == [
        ("REVIEW", "#11"),
        ("REVIEW", "#10"),
        ("MERGE", "p2"),
        ("CHANGES", "p3"),
        ("BLOCKED", "p1"),
    ]


def test_sort_project_pulses_filters_uninitialized_and_sorts_by_urgency() -> None:
    pulses = (
        dash.ProjectPulse("idle", "idle", True, 1, 1, 0, 0, 0, 0, "1h"),
        dash.ProjectPulse("nodb", "nodb", False, 0, 0, 0, 0, 0, 0, "-"),
        dash.ProjectPulse("busy", "busy", True, 0, 2, 2, 1, 0, 1, "5s"),
    )
    ordered = dash.sort_project_pulses(pulses)
    assert [p.slug for p in ordered] == ["busy", "idle"]


def test_agent_stats_reads_populated_db(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    con = core.open_db(db)
    try:
        con.execute(
            "INSERT INTO phases"
            " (id, phase, slug, title, plan, priority, branch, base_branch, instructions)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("p-1", "p-1", "p-1", "one", "p.md", 1, "b1", "main", "do it"),
        )
        con.commit()
        con.execute(
            "INSERT INTO reviews (phase_id, head_sha, implemented_by, summary,"
            " tests, changed_files, commits, verdict, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("p-1", "sha1", "claude", "done", "ok", "[]", "[]", "approved", 1000.0),
        )
        con.commit()
    finally:
        con.close()

    project = overview.Project(id="alpha", name="alpha", db=db, repo=None, has_db=True)
    stats = overview.agent_stats(project)
    assert len(stats) == 1
    assert stats[0].agent == "claude"
    assert stats[0].approved == 1
    assert stats[0].phases == 1


def test_dash_tab_shortcut_and_drill_down(tmp_path: Path) -> None:
    db = tmp_path / "alpha" / "state.db"
    db.parent.mkdir(parents=True)
    con = core.open_db(db)
    try:
        con.executemany(
            "INSERT INTO phases"
            " (id, phase, slug, title, plan, priority, branch, base_branch, instructions)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("p-1", "p-1", "p-1", "one", "p.md", 1, "b1", "main", "do it"),
                ("p-2", "p-2", "p-2", "two", "p.md", 2, "b2", "main", "do it"),
            ],
        )
        con.commit()
        con.execute(
            "INSERT INTO reviews (phase_id, head_sha, implemented_by, summary,"
            " tests, changed_files, commits, verdict, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("p-1", "sha1", "claude", "done", "ok", "[]", "[]", "approved", 1000.0),
        )
        con.commit()
    finally:
        con.close()

    async def scenario() -> tuple[str, int, str]:
        app = BifrostApp(
            state_root=tmp_path,
            registry=None,
            appearance=Appearance(NORDIC, ascii_only=False, forced=False),
            project="alpha",
        )
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("d")
            await app.workers.wait_for_complete()
            await pilot.pause()
            active = app.query_one(TabbedContent).active
            attn_count = app.query_one("#dash-attn-table", DataTable).row_count
            await pilot.press("enter")
            await pilot.pause()
            after_enter = app.query_one(TabbedContent).active
            return active, attn_count, after_enter

    active, attn_count, after_enter = _run(scenario)
    assert active == "dash"
    assert attn_count >= 1
    assert after_enter == "queue"


def test_dash_all_projects_toggle_and_narrow_no_color(tmp_path: Path) -> None:
    for slug in ("alpha", "beta"):
        db = tmp_path / slug / "state.db"
        db.parent.mkdir(parents=True)
        con = core.open_db(db)
        try:
            con.execute(
                "INSERT INTO phases"
                " (id, phase, slug, title, plan, priority, branch, base_branch, instructions)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("p-1", "p-1", "p-1", "one", "p.md", 1, "b1", "main", "do it"),
            )
            con.commit()
        finally:
            con.close()

    async def scenario() -> tuple[int, str, str]:
        app = BifrostApp(
            state_root=tmp_path,
            registry=None,
            appearance=Appearance(NEUTRAL, ascii_only=True, forced=True),
            project="alpha",
        )
        async with app.run_test(size=(60, 16)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("d")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.press("v")
            await app.workers.wait_for_complete()
            await pilot.pause()
            proj_rows = app.query_one("#dash-projects-table", DataTable).row_count
            await pilot.press("enter")
            await pilot.pause()
            return (
                proj_rows,
                app.query_one(TabbedContent).active,
                app.selected.name if app.selected else "",
            )

    proj_rows, after_enter, selected_name = _run(scenario)
    assert proj_rows == 2
    assert after_enter == "queue"
    assert selected_name in ("alpha", "beta")


def test_front_key_groups_audit_and_feature_fronts() -> None:
    assert dash.front_key("aud-e12") == "aud-e"
    assert dash.front_key("aud-p3") == "aud-p"
    assert dash.front_key("split-4") == "split"
    assert dash.front_key("pjc-8") == "pjc"


def test_compute_fronts_excludes_dropped_and_sorts_by_left() -> None:
    queue = (
        overview.QueueItem("aud-e1", "e1", 1, None, "MERGED", None, "b1"),
        overview.QueueItem("aud-e2", "e2", 2, None, "OPEN", None, "b2"),
        overview.QueueItem("aud-p1", "p1", 1, None, "IN_PROGRESS", None, "b3"),
        overview.QueueItem("aud-p2", "p2", 2, None, "BLOCKED", None, "b4"),
        overview.QueueItem("ocr-1", "o1", 1, None, "DROPPED", None, "b5"),
        overview.QueueItem("split-1", "s1", 1, None, "MERGED", None, "b6"),
    )
    fronts = dash.compute_fronts(queue)
    assert [(f.front, f.left, f.merged, f.alive) for f in fronts] == [
        ("aud-p", 2, 0, 2),
        ("aud-e", 1, 1, 2),
        ("split", 0, 1, 1),
    ]
    assert fronts[0].in_progress == 1
    assert fronts[0].blocked == 1
