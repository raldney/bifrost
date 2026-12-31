"""Tests for per-Norn agent responsibility planning (`implementers` and `reviewers`, including
multi-agent tasks, plan sync, enforcement in ready_work/start_phase/claim_review, and TUI)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bifrost import core, overview, plan
from bifrost.errors import BifrostError
from bifrost.tui import format as fmt
from bifrost.tui.tables import _agent_cell
from tests.conftest import commit_file


def test_plan_sync_parses_single_and_multi_agent_assignments(con: Any, repo: Path) -> None:
    units_dir = repo / "docs" / "plans" / "units"
    units_dir.mkdir(parents=True)
    (units_dir / "_common.md").write_text("# Common\n", encoding="utf-8")
    (units_dir / "ut-1.md").write_text(
        """+++
id = "s-1"
title = "Frontend catalog UI"
lane = "ui"
priority = 1
touches = ["frontend/**"]
implementers = ["gemini"]
reviewers = ["claude"]
+++
Build UI.
""",
        encoding="utf-8",
    )
    (units_dir / "ut-2.md").write_text(
        """+++
id = "s-2"
title = "Security + UI auth flow"
lane = "auth"
priority = 1
touches = ["backend/auth/**"]
implementers = ["claude", "gemini"]
reviewers = ["claude", "owner"]
+++
Collaborate on auth.
""",
        encoding="utf-8",
    )
    # Alias spelling (Portuguese / singular) also works
    (units_dir / "ut-3.md").write_text(
        """+++
id = "s-3"
title = "Security invariant"
lane = "sec"
priority = 2
touches = ["backend/sec/**"]
implementer = "claude"
validador = "gemini"
+++
Tighten security.
""",
        encoding="utf-8",
    )

    units = plan.read_units(units_dir)
    plan.synchronize(con, repo, units, base_branch="integ", plan="docs/plans/s.md")

    c1 = core.phase_card(con, "s-1")
    assert c1["implementers"] == ["gemini"]
    assert c1["reviewers"] == ["claude"]
    assert c1["multi_agent"] is False

    c2 = core.phase_card(con, "s-2")
    assert c2["implementers"] == ["claude", "gemini"]
    assert c2["reviewers"] == ["claude", "owner"]
    assert c2["multi_agent"] is True

    c3 = core.phase_card(con, "s-3")
    assert c3["implementers"] == ["claude"]
    assert c3["reviewers"] == ["gemini"]


def test_ready_work_start_phase_and_claim_review_enforce_assignments(
    con: Any, repo: Path
) -> None:
    core.upsert_phase(
        con,
        "s-ui",
        plan="s",
        phase="ui",
        slug="ui",
        title="Frontend UI",
        instructions="build ui",
        base_branch="integ",
        touches=["ui.txt"],
        implementers=["gemini"],
        reviewers=["claude"],
    )
    core.upsert_phase(
        con,
        "s-collab",
        plan="s",
        phase="collab",
        slug="collab",
        title="Shared task",
        instructions="pair work",
        base_branch="integ",
        touches=["collab.txt"],
        implementers=["claude", "gemini"],
        reviewers=["owner"],
    )

    # Claude does NOT get `s-ui` in ready_work (assigned to gemini), but DOES get `s-collab`
    rw_claude = core.ready_work(con, "claude-1")
    assert [i["phase"] for i in rw_claude["queue"]] == ["s-collab"]
    assert any(w["phase"] == "s-ui" and "gemini" in w["reason"] for w in rw_claude["waiting"])

    # Gemini gets both `s-ui` and `s-collab`
    rw_gemini = core.ready_work(con, "gemini-1")
    assert {i["phase"] for i in rw_gemini["queue"]} == {"s-ui", "s-collab"}

    # Claude trying to start `s-ui` directly is refused
    with pytest.raises(BifrostError) as exc_start:
        core.start_phase(con, repo, "claude-1", "s-ui", fetch=False)
    assert exc_start.value.code == "PHASE_ASSIGNED_TO_OTHER"

    # Gemini starts `s-ui` and requests review
    started = core.start_phase(con, repo, "gemini-1", "s-ui", fetch=False)
    assert started["implementers"] == ["gemini"]
    assert started["reviewers"] == ["claude"]
    wt = Path(started["worktree"])
    commit_file(wt, "ui.txt", "ok\n", "feat: ui")
    rev_id = core.request_review(con, wt, "gemini-1", "ui done", "ok")["review"]

    # Another gemini or codex cannot claim `s-ui` review because reviewers=["claude"]
    assert core.claimable_reviews(con, "codex-1") == []
    with pytest.raises(BifrostError) as exc_rev:
        core.claim_review(con, "codex-1", rev_id)
    assert exc_rev.value.code == "REVIEWER_NOT_ASSIGNED"

    # Claude CAN claim `s-ui` review
    assert [r["review"] for r in core.claimable_reviews(con, "claude-2")] == [rev_id]
    core.claim_review(con, "claude-2", rev_id)

    # Multi-agent task flags `multi_agent=True` on start_phase and status
    collab = core.start_phase(con, repo, "claude-1", "s-collab", fetch=False)
    assert collab["multi_agent"] is True
    assert collab["implementers"] == ["claude", "gemini"]
    st = core.status(con)
    collab_row = next(p for p in st["phases"] if p["id"] == "s-collab")
    assert collab_row["multi_agent"] is True
    assert collab_row["implementers"] == ["claude", "gemini"]
    assert collab_row["reviewers"] == ["owner"]


def test_tui_formats_single_and_multi_agent_assignments() -> None:
    single = overview.QueueItem(
        id="s-1",
        title="UI",
        priority=1,
        lane="ui",
        status="OPEN",
        agent=None,
        branch="feat/s-1",
        implementers=("gemini",),
        reviewers=("claude",),
    )
    multi_open = overview.QueueItem(
        id="s-2",
        title="Collab",
        priority=1,
        lane="auth",
        status="OPEN",
        agent=None,
        branch="feat/s-2",
        implementers=("claude", "gemini"),
        reviewers=("owner",),
    )
    multi_claimed = overview.QueueItem(
        id="s-3",
        title="Collab WIP",
        priority=1,
        lane="auth",
        status="IN_PROGRESS",
        agent="claude-2",
        branch="feat/s-3",
        implementers=("claude", "gemini"),
        reviewers=("owner",),
    )
    assert _agent_cell(single, ascii_only=True) == "gemini -> claude"
    assert _agent_cell(multi_open, ascii_only=False) == "claude+gemini → owner"
    assert _agent_cell(multi_claimed, ascii_only=True) == "claude-2 (+1)"

    detail = overview.PhaseDetail(
        id="s-2",
        title="Collab",
        status="OPEN",
        lane="auth",
        branch="feat/s-2",
        base_branch="main",
        touches=("a.py",),
        blocked_by=(),
        agent=None,
        priority=1,
        critical=False,
        instructions="do it",
        last_review=None,
        implementers=("claude", "gemini"),
        reviewers=("claude", "owner"),
    )
    text = fmt.detail_text(detail, ascii_only=True)
    assert "implementers: claude, gemini (multi-agent)" in text
    assert "reviewers: claude, owner (multi-agent)" in text


def test_default_routing_config_auto_assign_and_plan_assign_cli(
    con: Any, repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from bifrost import cli, config, routing

    # Specialty heuristics cover security, frontend, docs/spec, verification, and fullstack
    assert routing.suggest(lane="seguranca") == (("claude",), ("gemini",))
    assert routing.suggest(lane="frontend") == (("gemini",), ("claude",))
    assert routing.suggest(lane="especificacao", review="human") == (("gemini",), ("owner",))
    assert routing.suggest(lane="verificacao") == (("claude",), ("gemini", "owner"))
    assert routing.suggest(lane="catalogo") == (("claude", "gemini"), ("claude", "gemini"))
    assert routing.suggest(touches=("frontend/src/App.tsx",)) == (("gemini",), ("claude",))
    assert routing.suggest(touches=("frontend/a.tsx", "backend/a.py")) == (
        ("claude", "gemini"),
        ("claude", "gemini"),
    )

    # [routing] config parses cleanly with per-lane override
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(
        """
[routing]
auto_assign = true

[routing.lanes.custom]
implementers = ["gemini"]
reviewers = ["owner"]
""",
        encoding="utf-8",
    )
    cfg = config.load(repo)
    assert cfg.routing.auto_assign is True
    assert routing.suggest(lane="custom", routing=cfg.routing) == (("gemini",), ("owner",))

    # `plan sync` with auto_assign=true fills missing assignments automatically
    units_dir = repo / "docs" / "plans" / "units"
    units_dir.mkdir(parents=True)
    (units_dir / "_common.md").write_text("# Common\n", encoding="utf-8")
    (units_dir / "ut-1.md").write_text(
        '+++\nid = "r-1"\ntitle = "Auth"\nlane = "seguranca"\ntouches = ["backend/auth.py"]\n+++\n',
        encoding="utf-8",
    )
    (units_dir / "ut-2.md").write_text(
        '+++\nid = "r-2"\ntitle = "UI"\nlane = "frontend"\ntouches = ["frontend/App.tsx"]\n+++\n',
        encoding="utf-8",
    )
    plan.synchronize(
        con,
        repo,
        plan.read_units(units_dir, config=cfg),
        base_branch="integ",
        plan="docs/plans/r.md",
        config=cfg,
    )
    assert core.phase_card(con, "r-1")["implementers"] == ["claude"]
    assert core.phase_card(con, "r-1")["reviewers"] == ["gemini"]
    assert core.phase_card(con, "r-2")["implementers"] == ["gemini"]
    assert core.phase_card(con, "r-2")["reviewers"] == ["claude"]

    # `bifrost plan assign` stamps implementers/reviewers into unit frontmatter
    db = tmp_path / "estado" / "state.db"
    assert cli.main(["--repo", str(repo), "--db", str(db), "plan", "assign", str(units_dir)]) == 0
    capsys.readouterr()
    assert 'implementers = ["claude"]' in (units_dir / "ut-1.md").read_text(encoding="utf-8")
    assert 'implementers = ["gemini"]' in (units_dir / "ut-2.md").read_text(encoding="utf-8")
