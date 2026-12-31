"""End-to-end tests for task (phase) and agent review-outcome awareness across core, MCP and TUI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from bifrost import core, memory, overview
from bifrost.tui import format as fmt
from bifrost.tui import themes
from tests.conftest import commit_file, phase, settle_workers
from tests.test_server import data, run_session


def _run_two_rounds(con: Any, repo: Path, phase_id: str = "ut-1") -> tuple[int, int]:
    """Run two review rounds on `phase_id`: round 1 returns changes_requested; round 2 approves."""
    phase(con, phase_id, touches=("a.txt",))
    started = core.start_phase(con, repo, "g1", phase_id, fetch=False)
    wt = Path(started["worktree"])
    commit_file(wt, "a.txt", "v1\n", "feat: v1")
    r1 = core.request_review(con, wt, "g1", "round 1", "pytest ok")["review"]
    core.claim_review(con, "c1", r1)
    core.submit_review(
        con,
        repo,
        "c1",
        r1,
        "changes_requested",
        notes="handle edge case",
        findings=[
            {
                "file": "a.txt",
                "line": 1,
                "severity": "BLOCKER",
                "problem": "missing validation",
                "expected": "validate input before parsing",
            }
        ],
        fetch=False,
    )
    commit_file(wt, "a.txt", "v2\n", "fix: validate input")
    r2 = core.request_review(con, wt, "g1", "round 2", "pytest ok")["review"]
    core.claim_review(con, "c1", r2)
    core.submit_review(con, repo, "c1", r2, "approved", notes="looks solid", fetch=False)
    return int(r1), int(r2)


def test_task_and_agent_review_awareness_in_core(con: Any, repo: Path) -> None:
    r1, r2 = _run_two_rounds(con, repo, "ut-1")

    # Task card carries compact round index + full last_review (token-efficient)
    card = core.phase_card(con, "ut-1")
    assert [r["review"] for r in card["reviews"]] == [r1, r2]
    assert card["reviews"][0]["verdict"] == "changes_requested"
    assert card["reviews"][0]["reviewer"] == "c1"
    assert card["reviews"][0]["notes"] == "handle edge case"
    assert card["reviews"][0]["findings_count"] == 1
    assert "findings" not in card["reviews"][0]  # old round stays compact until expanded
    assert card["last_review"]["review"] == r2
    assert card["last_review"]["verdict"] == "approved"

    # Expanding one specific round on demand returns full findings (including expected)
    full_r1 = core.review_detail(con, r1)
    assert full_r1["findings"][0]["expected"] == "validate input before parsing"

    # Author sees authored outcomes + finding counts
    # (request_review for round 2 implicitly acks round 1, leaving only r2 unacked)
    g1 = core.agent_reviews(con, "g1")
    assert g1["stats"]["authored"]["reviews"] == 2
    assert g1["stats"]["authored"]["changes_requested"] == 1
    assert g1["stats"]["authored"]["approved"] == 1
    assert g1["stats"]["authored"]["unacked"] == 1
    assert g1["stats"]["authored"]["findings"]["BLOCKER"] == 1
    assert [r["review"] for r in g1["authored"]] == [r2, r1]
    assert g1["reviewed"] == []

    # Reviewer sees reviews it decided
    c1 = core.agent_reviews(con, "c1")
    assert c1["stats"]["reviewed"]["reviews"] == 2
    assert c1["stats"]["reviewed"]["changes_requested"] == 1
    assert c1["stats"]["reviewed"]["approved"] == 1
    assert [r["review"] for r in c1["reviewed"]] == [r2, r1]

    # Even after ack, review outcomes remain visible to the agent
    core.ack(con, "g1", r2)
    g1_after = core.agent_reviews(con, "g1")
    assert g1_after["stats"]["authored"]["unacked"] == 0
    assert len(g1_after["authored"]) == 2


def test_list_pending_and_start_phase_include_prior_reviews_only_when_present(
    con: Any, repo: Path
) -> None:
    phase(con, "ut-1", touches=("a.txt",))
    t0 = 1_000_000.0
    started = core.start_phase(con, repo, "g1", "ut-1", now=t0, fetch=False)
    assert "prior_reviews" not in started
    wt = Path(started["worktree"])
    commit_file(wt, "a.txt", "v1\n", "feat: v1")
    r1 = core.request_review(con, wt, "g1", "round 1", "pytest", now=t0)["review"]

    pending_r1 = core.list_pending(con, now=t0)
    assert len(pending_r1) == 1
    assert "prior_reviews" not in pending_r1[0]

    core.claim_review(con, "c1", r1, now=t0)
    core.submit_review(
        con,
        repo,
        "c1",
        r1,
        "changes_requested",
        notes="fix error path",
        findings=[{"file": "a.txt", "line": 2, "problem": "swallows error", "expected": "raise"}],
        now=t0,
        fetch=False,
    )

    # Round 2 pending review carries round 1's findings for the reviewer
    commit_file(wt, "a.txt", "v2\n", "fix: raise error")
    core.request_review(con, wt, "g1", "round 2", "pytest", now=t0 + 10)
    pending_r2 = core.list_pending(con, now=t0 + 10)
    assert len(pending_r2) == 1
    assert len(pending_r2[0]["prior_reviews"]) == 1
    assert pending_r2[0]["prior_reviews"][0]["notes"] == "fix error path"
    assert pending_r2[0]["prior_reviews"][0]["findings"][0]["problem"] == "swallows error"

    # Re-starting an abandoned phase with prior reviews (even by the same agent) gives prior_reviews
    phase(con, "ut-2", touches=("b.txt",))
    s2 = core.start_phase(con, repo, "g1", "ut-2", now=t0, fetch=False)
    wt2 = Path(s2["worktree"])
    commit_file(wt2, "b.txt", "v1\n", "feat: b1")
    rb = core.request_review(con, wt2, "g1", "b round 1", "ok", now=t0)["review"]
    core.claim_review(con, "c1", rb, now=t0)
    core.submit_review(
        con,
        repo,
        "c1",
        rb,
        "changes_requested",
        notes="needs retry",
        findings=[{"file": "b.txt", "line": 1, "problem": "no retry", "expected": "add backoff"}],
        now=t0,
        fetch=False,
    )
    from bifrost.config import Config

    later = t0 + 30 * 86400
    cfg = Config(returned_expiry_minutes=60)
    resumed = core.start_phase(con, repo, "g1", "ut-2", now=later, fetch=False, config=cfg)
    assert len(resumed["prior_reviews"]) == 1
    assert resumed["prior_reviews"][0]["notes"] == "needs retry"
    assert resumed["prior_reviews"][0]["findings"][0]["expected"] == "add backoff"


def test_prime_and_mcp_review_history_expose_outcomes(repo: Path, tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    con = core.open_db(db)
    try:
        r1, r2 = _run_two_rounds(con, repo, "ut-1")
    finally:
        con.close()

    # Without agent, prime stays unchanged (no agent review section)
    con = core.open_db(db)
    try:
        plain = memory.prime(con, repo)
        assert "## Review outcomes" not in plain
        for_g1 = memory.prime(con, repo, agent="g1")
        assert "## Review outcomes (g1)" in for_g1
        assert "handle edge case" in for_g1
        assert "missing validation -> validate input before parsing" in for_g1
        assert "[unacked]" in for_g1
    finally:
        con.close()

    async def as_g1(s: Any) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        prime_text = data(await s.call_tool("prime", {}))["result"]
        mine = data(await s.call_tool("review_history", {}))
        of_phase = data(await s.call_tool("review_history", {"phase_id": "ut-1"}))
        card = json.loads((await s.read_resource("bifrost://phase/ut-1")).contents[0].text)
        return prime_text, mine, of_phase, card

    prime_text, mine, of_phase, card = run_session(repo, db, "g1", as_g1)
    assert "## Review outcomes (g1)" in prime_text
    assert mine["agent"] == "g1"
    assert [r["review"] for r in mine["authored"]] == [r2, r1]
    assert [r["review"] for r in of_phase["reviews"]] == [r1, r2]
    assert [r["review"] for r in card["reviews"]] == [r1, r2]

    async def as_c1(s: Any) -> tuple[str, dict[str, Any]]:
        prime_c1 = data(await s.call_tool("prime", {}))["result"]
        hist_c1 = data(await s.call_tool("review_history", {}))
        return prime_c1, hist_c1

    prime_c1, hist_c1 = run_session(repo, db, "c1", as_c1)
    assert "## Review outcomes (c1)" in prime_c1
    assert "reviewed: 2" in prime_c1
    assert [r["review"] for r in hist_c1["reviewed"]] == [r2, r1]


def test_tui_phase_and_agent_screens_show_full_review_outcomes(
    con: Any, repo: Path, tmp_path: Path
) -> None:
    pytest.importorskip("textual")
    from textual.widgets import Static, TabbedContent

    from bifrost.tui.app import BifrostApp
    from bifrost.tui.screens import AgentScreen, PhaseScreen

    _run_two_rounds(con, repo, "ut-1")
    core.agent_connect(con, "g1", pid=12345, client="claude-code", cwd=str(repo))

    db_path = tmp_path / "estado" / "state.db"
    state_root = db_path.parents[1]
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.{db_path.parent.name}]\npath = "{repo}"\n', encoding="utf-8")

    # Unit check on overview.phase_detail and fmt.detail_text
    proj = overview.Project(
        id=db_path.parent.name, name="estado", db=db_path, has_db=True, repo=repo
    )
    detail = overview.phase_detail(proj, "ut-1")
    assert len(detail.reviews) == 2
    rendered = fmt.detail_text(detail, ascii_only=True)
    assert "reviewed by c1" in rendered
    assert "notes: looks solid" in rendered
    assert "previous reviews (1):" in rendered
    assert "handle edge case" in rendered
    assert "missing validation -> validate input before parsing" in rendered

    async def scenario() -> None:
        app = BifrostApp(
            state_root=state_root,
            registry=registry,
            appearance=themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=True),
            poll_interval=3600.0,
        )
        async with app.run_test(size=(120, 35)) as pilot:
            await settle_workers(app, pilot)

            # Open PhaseScreen for ut-1
            app._open_phase("ut-1")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            phase_text = str(app.screen.query_one("#detail-text", Static).render())
            assert "previous reviews (1):" in phase_text
            assert "missing validation -> validate input before parsing" in phase_text
            await pilot.press("escape")
            await pilot.pause()

            # Open AgentScreen from Agents tab
            app.query_one(TabbedContent).active = "agents"
            await settle_workers(app, pilot)
            app._open_agent("g1")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, AgentScreen)
            agent_text = str(app.screen.query_one("#agent-detail-text", Static).render())
            assert "agent: g1" in agent_text
            assert "changes_requested: 1" in agent_text
            assert "handle edge case" in agent_text
            assert "missing validation -> validate input before parsing" in agent_text
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, AgentScreen)

    anyio.run(scenario)


def test_local_review_rag_retrieval_token_budget_and_start_phase_lessons(
    repo: Path, tmp_path: Path
) -> None:
    from bifrost import review_rag

    db = tmp_path / "s.db"
    con = core.open_db(db)
    try:
        # Phase 1 touches src/parser/core.py and gets a BLOCKER finding with Portuguese diacritics
        phase(con, "ut-parser-1", touches=("src/parser/**",))
        s1 = core.start_phase(con, repo, "g1", "ut-parser-1", fetch=False)
        wt1 = Path(s1["worktree"])
        commit_file(wt1, "src/parser/core.py", "def parse(x): return x\n", "feat: parser")
        r1 = core.request_review(con, wt1, "g1", "parser v1", "pytest ok")["review"]
        core.claim_review(con, "c1", r1)
        core.submit_review(
            con,
            repo,
            "c1",
            r1,
            "changes_requested",
            notes="falha de validação no parser",
            findings=[
                {
                    "file": "src/parser/core.py",
                    "line": 1,
                    "severity": "BLOCKER",
                    "problem": "sem validação de entrada vazia",
                    "expected": "lançar ValueError quando payload vier vazio",
                }
            ],
            fetch=False,
        )

        # Unrelated phase touching docs/
        phase(con, "ut-docs-1", touches=("docs/**",))
        s2 = core.start_phase(con, repo, "g2", "ut-docs-1", fetch=False)
        wt2 = Path(s2["worktree"])
        commit_file(wt2, "docs/guide.md", "# guide\n", "docs: add guide")
        r2 = core.request_review(con, wt2, "g2", "docs v1", "ok")["review"]
        core.claim_review(con, "c1", r2)
        core.submit_review(
            con,
            repo,
            "c1",
            r2,
            "changes_requested",
            notes="typo in heading",
            findings=[
                {
                    "file": "docs/guide.md",
                    "line": 1,
                    "severity": "MINOR",
                    "problem": "typo in title",
                    "expected": "capitalize heading",
                }
            ],
            fetch=False,
        )

        # Local RAG FTS5 matches diacritics-insensitively ("validacao" -> "validação")
        found = review_rag.search(
            con, review_rag.RagQuery(query="validacao payload"), repo=repo
        )
        assert found["hits"]
        assert found["hits"][0]["phase"] == "ut-parser-1"
        assert found["hits"][0]["severity"] == "BLOCKER"

        # Strict token/character budget truncates cleanly without dumping everything
        tight = review_rag.search(
            con, review_rag.RagQuery(query="", limit=10, max_chars=250), repo=repo
        )
        assert len(tight["hits"]) == 1
        assert tight["truncated"] is True

        # Close ut-parser-1 (simulate merged) so ut-parser-2 can touch src/parser/** without
        # file contention, and verify start_phase automatically surfaces relevant_lessons via RAG
        core.abandon(con, "ut-parser-1", "superseded by v2")
        phase(con, "ut-parser-2", touches=("src/parser/**",))
        s3 = core.start_phase(con, repo, "g3", "ut-parser-2", fetch=False)
        lessons = s3.get("relevant_lessons", [])
        assert lessons
        assert lessons[0]["phase"] == "ut-parser-1"
        assert lessons[0]["file"] == "src/parser/core.py"
    finally:
        con.close()

    # MCP review_search and review_history(review_id=...) work end-to-end
    async def runbook(s: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        searched = data(await s.call_tool("review_search", {"query": "validacao", "limit": 3}))
        expanded = data(await s.call_tool("review_history", {"review_id": r1}))
        return searched, expanded

    searched, expanded = run_session(repo, db, "g1", runbook)
    assert searched["hits"][0]["phase"] == "ut-parser-1"
    assert expanded["review"] == r1
    assert expanded["findings"][0]["problem"] == "sem validação de entrada vazia"
