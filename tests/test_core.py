import json
import sqlite3

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.core import BifrostError
from tests.conftest import commit_file, git, merge_, phase

T0 = 1_000_000.0


def ids(queue):
    return [x["phase"] for x in queue["queue"]]


def deliver(con, repo, agent, phase_id, file="a.txt", *, config=None):
    """Starts the phase, commits a file in its worktree, requests review; returns both."""
    data = core.start_phase(con, repo, agent, phase_id, now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, file)
    r = core.request_review(con, wt, agent, "resumo", "make check: ok", now=T0, config=config)
    return wt, r


# ── graph and unblocking ───────────────────────────────────────────────────────────────────


def test_phase_unlocks_only_when_dependency_is_merged_in_base_not_staging(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", blocked_by=["a"], lane="B")
    assert ids(core.ready_work(con, "g1", T0)) == ["a"]
    assert core.ready_work(con, "g1", T0)["waiting"] == [{"phase": "b", "reason": "waits for a"}]

    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    merge_(repo, "feat/t-a")
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)

    assert core.phase_status(con, "a", T0) == "MERGED"
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    assert core.ready_work(con, "g1", T0)["merged"] == "1/2"


def test_dependency_cycle_is_refused(con):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    with pytest.raises(BifrostError, match="cycle"):
        phase(con, "a", blocked_by=["b"])
    with pytest.raises(BifrostError, match="cycle"):
        phase(con, "a", blocked_by=["a"])


def test_upsert_does_not_delete_phase_state(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    phase(con, "a")  # registers again
    assert core.phase_status(con, "a", T0) == "IN_PROGRESS"


# ── lanes, files and agent limit ──────────────────────────────────────────────────────


def test_same_lane_phases_do_not_run_together(con, repo):
    phase(con, "a", lane="B")
    phase(con, "b", lane="B")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert ids(core.ready_work(con, "g2", T0)) == []
    assert core.ready_work(con, "g2", T0)["waiting"][0]["reason"] == "lane B occupied by a"
    with pytest.raises(BifrostError, match="lane B occupied"):
        core.start_phase(con, repo, "g2", "b", now=T0)


def test_files_in_dispute_block_across_lanes(con, repo):
    phase(con, "a", lane="A", touches=["backend/x/**"])
    phase(con, "b", lane="B", touches=["backend/x/y.py"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert "contested" in core.ready_work(con, "g2", T0)["waiting"][0]["reason"]


def test_different_lanes_without_dispute_run_in_parallel_until_limit(con, repo):
    for n in "abcd":
        phase(con, n, lane=n.upper(), touches=[f"{n}/**"])
    for n in "abc":
        core.start_phase(con, repo, f"g-{n}", n, now=T0)
    assert ids(core.ready_work(con, "g-d", T0)) == []
    assert "limit of 3" in core.ready_work(con, "g-d", T0)["waiting"][0]["reason"]


# ── lease ─────────────────────────────────────────────────────────────────────────


def test_expired_lease_returns_phase_to_ready_work_for_another_agent(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert core.phase_status(con, "a", T0 + 10) == "IN_PROGRESS"
    after = T0 + core.PHASE_LEASE_S + 1
    assert core.phase_status(con, "a", after) == "ABANDONED"
    queue = core.ready_work(con, "g2", after)["queue"]
    assert queue == [{"priority": 2, "action": "take_over", "phase": "a", "title": "Fase a"}]
    data = core.start_phase(con, repo, "g2", "a", now=after)
    assert data["reused"] is True  # the worktree of the vanished agent is reused


def test_each_agent_call_renews_lease(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    middle = T0 + core.PHASE_LEASE_S - 60
    core.ready_work(con, "g1", middle)
    assert core.phase_status(con, "a", middle + core.PHASE_LEASE_S - 60) == "IN_PROGRESS"


def test_state_follows_xdg_state_home(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert core.state_path(repo).parent.parent == tmp_path / "xdg" / "bifrost"
    # the XDG rule: a relative path is ignored
    monkeypatch.setenv("XDG_STATE_HOME", "relative/state")
    assert core.state_path(repo).parent.parent == tmp_path / "home" / ".local/state/bifrost"


def test_state_written_before_xdg_was_read_is_still_found(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("XDG_STATE_HOME")
    old = core.state_path(repo)
    core.open_db(old).close()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert core.state_path(repo) == old
    # once the XDG root has a database for this repository, it wins
    new = tmp_path / "xdg" / "bifrost" / old.parent.name / "state.db"
    core.open_db(new).close()
    assert core.state_path(repo) == new


def test_indexes_with_the_old_names_are_dropped_on_open(tmp_path):
    path = tmp_path / "state.db"
    con = core.open_db(path)
    con.execute("CREATE INDEX idx_reviews_fase ON reviews(phase_id, id)")
    con.execute("CREATE INDEX idx_edges_destino ON edges(to_id)")
    con.execute(
        "CREATE UNIQUE INDEX idx_reviews_um_aberto ON reviews(phase_id) WHERE verdict IS NULL"
    )
    con.close()
    con = core.open_db(path)
    names = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    con.close()
    assert not names & {"idx_reviews_fase", "idx_edges_destino", "idx_reviews_um_aberto"}
    assert {"idx_reviews_phase", "idx_edges_target", "idx_agents_open"} <= names
    assert core.ONE_OPEN_REVIEW_INDEX in names


def test_start_phase_hands_the_configured_phase_env(con, repo):
    phase(con, "a")
    cfg = Config(phase_env={"APP_KEY_PREFIX": "dev-{agent}", "STAGE": "local"})
    d = core.start_phase(con, repo, "g1", "a", now=T0, config=cfg)
    assert d["env"] == {"BIFROST_AGENT": "g1", "APP_KEY_PREFIX": "dev-g1", "STAGE": "local"}


# ── start_phase ─────────────────────────────────────────────────────────────────────────────


def test_start_phase_creates_worktree_from_base_and_isolates_environment(con, repo):
    phase(con, "a")
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    assert d["branch"] == "feat/t-a" and d["base_branch"] == "integ"
    assert d["worktree"].endswith(".claude/worktrees/feat-t-a")
    assert d["env"] == {"BIFROST_AGENT": "g1"}
    base = git(repo, "rev-parse", "origin/integ")
    assert git(repo, "merge-base", "feat/t-a", "origin/integ") == base
    with pytest.raises(BifrostError, match="IN_PROGRESS"):
        core.start_phase(con, repo, "g2", "a", now=T0)


# ── request_review: locks (G2) ─────────────────────────────────────────────────────────────


def test_review_refuses_dirty_tree_and_zero_commits(con, repo):
    phase(con, "a")
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    with pytest.raises(BifrostError, match="0 commits"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    (wt / "solto.txt").write_text("x")
    with pytest.raises(BifrostError, match="uncommitted"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert d["phase"] == "a"


def test_review_requires_summary_and_tests(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError, match="required"):
        core.request_review(con, wt, "g1", "resumo", "  ", now=T0)


def test_review_refuses_protected_and_integration_branch(con, repo):
    phase(con, "a")
    git(repo, "checkout", "-q", "integ")
    with pytest.raises(BifrostError, match="protected or integration"):
        core.request_review(con, repo, "g1", "r", "ok", now=T0)
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="protected"):
        core.request_review(con, repo, "g1", "r", "ok", now=T0)


def test_review_refuses_file_outside_scope(con, repo):
    phase(con, "a", touches=["permitido/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "permitido/ok.txt")
    commit_file(wt, "intruso.txt")
    with pytest.raises(BifrostError, match=r"outside the phase's scope.*intruso.txt"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def _base_with_file(repo, name):
    """Commits `name` to the base (integ) so the phase's worktree inherits it."""
    commit_file(repo, name, "conteudo estavel de varias linhas\nsegunda\nterceira\n", "base")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "branch", "-f", "integ", "main")
    git(repo, "push", "-q", "-f", "origin", "integ")


def test_review_refuses_git_mv_from_outside_into_scope(con, repo):
    _base_with_file(repo, "docs/x.md")
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src").mkdir()
    git(wt, "mv", "docs/x.md", "src/x.md")
    git(wt, "commit", "-q", "-m", "move")
    with pytest.raises(BifrostError, match=r"outside the phase's scope.*docs/x\.md"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def test_review_is_critical_when_git_mv_removes_critical_path_file(con, repo):
    _base_with_file(repo, "infra/x.md")
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src").mkdir()
    git(wt, "mv", "infra/x.md", "src/x.md")
    git(wt, "commit", "-q", "-m", "move")
    r = core.request_review(
        con, wt, "g1", "r", "ok", now=T0, config=Config(critical_paths=("infra/",))
    )
    assert r["criticality"] == "critical"


def test_git_mv_inside_scope_stays_allowed(con, repo):
    _base_with_file(repo, "src/a/x.md")
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src/b").mkdir()
    git(wt, "mv", "src/a/x.md", "src/b/x.md")
    git(wt, "commit", "-q", "-m", "move")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert sorted(r["files"]) == ["src/a/x.md", "src/b/x.md"]


def test_new_file_inside_scope_stays_allowed(con, repo):
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "src/novo.md")
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0)["files"] == ["src/novo.md"]


def test_review_refuses_agent_that_did_not_reserve_phase(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError, match="reserved for g1"):
        core.request_review(con, wt, "g2", "r", "ok", now=T0)


def test_new_request_with_pending_review_replaces_it_in_same_round(con, repo):
    phase(con, "a")
    wt, r1 = deliver(con, repo, "g1", "a")
    commit_file(wt, "b.txt")
    r2 = core.request_review(con, wt, "g1", "novo resumo", "ok", now=T0)
    assert r2["review"] == r1["review"] and r2["commits"] == 2
    assert len(core.list_pending(con, T0)) == 1


def test_phase_critical_by_path_requires_user_ok_to_merge(con, repo):
    phase(con, "a")
    _wt, r = deliver(
        con,
        repo,
        "g1",
        "a",
        file="backend/migrations/0001.py",
        config=Config(critical_paths=("backend/migrations/",)),
    )
    assert r["criticality"] == "critical"
    core.claim_review(con, "c1", r["review"], T0)
    merge_(repo, "feat/t-a")
    with pytest.raises(BifrostError, match="user_ok"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    core.submit_review(con, repo, "c1", r["review"], "merged", user_ok=True, now=T0)
    assert core.phase_status(con, "a", T0) == "MERGED"


# ── claim and verdict (G1, G6) ───────────────────────────────────────────────────────────────


def test_reviewer_same_as_author_is_refused_and_claim_is_atomic(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    with pytest.raises(BifrostError, match="cannot be the phase's author"):
        core.claim_review(con, "g1", r["review"], T0)
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="is not available"):
        core.claim_review(con, "c2", r["review"], T0)
    # the reviewer's lease expires and another reviewer can take over
    core.claim_review(con, "c2", r["review"], T0 + core.CLAIM_REVIEW_S + 1)


def test_review_and_finding_match_by_phase_not_file_name(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    pending_blockers = core.list_pending(con, T0)
    assert pending_blockers[0]["phase"] == "a" and pending_blockers[0]["review"] == r["review"]
    assert (
        pending_blockers[0]["files"] == ["a.txt"]
        and "1 file changed" in pending_blockers[0]["stat"]
    )


def test_unverified_merge_is_refused(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="is not an ancestor of origin/integ"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    assert core.phase_status(con, "a", T0) == "IN_REVIEW"


def test_merge_into_staging_does_not_count_as_base_merge(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    git(repo, "checkout", "-q", "-b", "staging")
    git(repo, "merge", "--no-ff", "-q", "-m", "m", "feat/t-a")
    git(repo, "push", "-q", "origin", "staging")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="is not an ancestor"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)


def test_verdict_is_validated(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="invalid"):
        core.submit_review(con, repo, "c1", r["review"], "talvez", now=T0)
    with pytest.raises(BifrostError, match="findings"):
        core.submit_review(con, repo, "c1", r["review"], "changes_requested", now=T0)
    with pytest.raises(BifrostError, match=r"is missing: expected, line"):
        core.submit_review(
            con, repo, "c1", r["review"], "changes_requested",
            findings=[{"file": "a", "problem": "p"}], now=T0)  # fmt: skip
    with pytest.raises(BifrostError, match="notes"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", now=T0)
    with pytest.raises(BifrostError, match="is not claimed by g9"):
        core.submit_review(con, repo, "g9", r["review"], "blocked", notes="x", now=T0)


def test_changes_requested_becomes_p1_for_implementer_and_restarts_cycle(con, repo):
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings, now=T0)
    assert core.phase_status(con, "a", T0) == "CHANGES_REQUESTED"
    assert core.ready_work(con, "g1", T0)["queue"] == [
        {"priority": 1, "action": "fix", "phase": "a", "findings": 1}
    ]
    assert core.ready_work(con, "g2", T0)["queue"] == []  # only the implementer sees it
    commit_file(wt, "a.txt", "corrigido\n")
    r2 = core.request_review(con, wt, "g1", "corrigi", "ok", now=T0)
    assert r2["review"] != r["review"] and core.phase_status(con, "a", T0) == "IN_REVIEW"


# ── inbox / ack (G3, G4) ────────────────────────────────────────────────────────────────────


def test_inbox_is_kept_until_acked(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="depende de X", now=T0)
    first = core.inbox(con, "g1", T0)
    assert first == core.inbox(con, "g1", T0)  # reading again does not make it vanish
    assert first[0]["verdict"] == "blocked" and first[0]["notes"] == "depende de X"
    core.ack(con, "g1", r["review"])
    assert core.inbox(con, "g1", T0) == []
    with pytest.raises(BifrostError):
        core.ack(con, "g2", r["review"])


def test_inbox_query_uses_index_and_not_directory_scan(con):
    indices = {r["name"] for r in con.execute("PRAGMA index_list(reviews)").fetchall()}
    assert "idx_reviews_inbox" in indices


# ── state ──────────────────────────────────────────────────────────────────────────────────


def test_state_lives_outside_repo(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    path = core.state_path(repo)
    assert path.parent.parent == tmp_path / "home" / ".local/state/bifrost"
    assert path.parent.name.startswith("projeto-") and path.name == "state.db"
    assert repo not in path.parents


def test_status_summarizes_phases(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", blocked_by=["a"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    s = core.status(con, T0)
    assert s["merged"] == "0/2"
    assert [(f["id"], f["status"]) for f in s["phases"]] == [("a", "IN_PROGRESS"), ("b", "OPEN")]
    assert isinstance(json.dumps(s), str) and isinstance(con, sqlite3.Connection)


def test_queue_brings_one_phase_per_lane_and_only_free_slots(con):
    phase(con, "a1", lane="A")
    phase(con, "a2", lane="A")
    phase(con, "b1", lane="B")
    phase(con, "c1", lane="C")
    phase(con, "d1", lane="D")
    queue = core.ready_work(con, "g1", T0)
    assert ids(queue) == ["a1", "b1", "c1"]  # one per lane, at most 3 (agent limit)
    reasons = {x["phase"]: x["reason"] for x in queue["waiting"]}
    assert reasons["a2"] == "same lane A as a1"
    assert reasons["d1"].startswith("no slot")


def test_queue_respects_slots_when_agents_are_already_active(con, repo):
    for n in "abcd":
        phase(con, n, lane=n.upper(), touches=[f"{n}/**"])
    core.start_phase(con, repo, "g-a", "a", now=T0)
    assert ids(core.ready_work(con, "g1", T0)) == ["b", "c"]  # 1 active: 2 slots left


# ── approved: the author knows it passed; only the owner's merge is left ────────────────────────


def test_approved_notifies_author_and_holds_lane_until_merge(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", lane="A")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", notes="ok", now=T0)
    assert core.phase_status(con, "a", T0) == "APPROVED"
    msg = core.inbox(con, "g1", T0)
    assert [(m["phase"], m["verdict"]) for m in msg] == [("a", "approved")]
    core.ack(con, "g1", r["review"])
    assert core.inbox(con, "g1", T0) == []
    # the lane stays held until the merge: g1 does not get the other phase of the same lane
    assert ids(core.ready_work(con, "g1", T0)) == []
    merge_(repo, "feat/t-a")
    # the same reviewer closes the cycle, even with the review's lease expired
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 10**6)
    assert core.phase_status(con, "a", T0) == "MERGED"
    assert [m["verdict"] for m in core.inbox(con, "g1", T0)] == ["merged"]


def test_approved_only_promotes_to_merged_by_same_reviewer(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "outro", r["review"], "merged", now=T0)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=T0)


def test_changes_requested_becomes_merged_when_git_confirms_merge(con, repo):
    """Fixed by another path and merged without a new request: the same reviewer records it."""
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con,
        repo,
        "c1",
        r["review"],
        "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}],
        now=T0,
    )
    with pytest.raises(BifrostError, match=r"merge|ancestor"):  # not merged yet: git decides
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 5)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "outro", r["review"], "merged", now=T0 + 5)
    merge_(repo, "feat/t-a")
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 10**6)
    assert core.phase_status(con, "a", T0) == "MERGED"


def test_approved_does_not_unlock_dependents_before_merge(con, repo):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    assert core.blockers(con, "b", T0) == ["a"]


# ── round ceiling, severity and stats ──────────────────────────────────────────────


ACHADO = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}


def give_back(con, repo, wt, rid, severity=None):
    core.claim_review(con, "c1", rid, T0)
    f = {**ACHADO, **({"severity": severity} if severity else {})}
    core.submit_review(con, repo, "c1", rid, "changes_requested", findings=[f], now=T0)
    commit_file(wt, "a.txt", f"v{rid}\n")


def test_round_ceiling_refuses_review_and_release_round_opens_one_more(con, repo):
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
    for _ in range(Config().max_rounds):
        give_back(con, repo, wt, r["review"])
        if _ < Config().max_rounds - 1:
            r = core.request_review(con, wt, "g1", "r", "t", now=T0)
    with pytest.raises(BifrostError, match="limit of 3 returns"):
        core.request_review(con, wt, "g1", "r", "t", now=T0)
    assert core.grant_round(con, "a")["cap"] == 4
    assert core.request_review(con, wt, "g1", "r", "t", now=T0)["review"]


def test_approved_refuses_severe_finding_and_accepts_lesser(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="approved refused"):
        core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                           findings=[{**ACHADO, "severity": "MAJOR"}])  # fmt: skip
    with pytest.raises(BifrostError, match="invalid severity 'X'"):
        core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                           findings=[{**ACHADO, "severity": "X"}])  # fmt: skip
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                       findings=[{**ACHADO, "severity": "MINOR"}])  # fmt: skip
    assert core.phase_status(con, "a", T0) == "APPROVED"


def test_severity_from_problem_prefix_when_no_field():
    assert core.finding_severity({"problem": "BLOQUEANTE: x"}) == "BLOCKER"
    assert core.finding_severity({"problem": "menor: x"}) == "MINOR"
    assert core.finding_severity({"problem": "sem prefixo"}) == "MAJOR"
    assert core.finding_severity({"problem": "x", "severity": "MINOR"}) == "MINOR"


def test_stats_counts_returns_and_findings_by_severity(con, repo):
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
    give_back(con, repo, wt, r["review"], "BLOCKER")
    r2 = core.request_review(con, wt, "g1", "r", "t", now=T0)
    core.claim_review(con, "c1", r2["review"], T0)
    core.submit_review(con, repo, "c1", r2["review"], "approved", now=T0)
    s = core.stats(con)["g1"]
    assert (s["reviews"], s["returned"], s["approved"], s["phases"]) == (2, 1, 1, 1)
    assert s["findings"]["BLOCKER"] == 1 and s["returns_per_phase"] == 1.0


def test_old_db_without_extra_rounds_is_migrated(tmp_path):
    path = tmp_path / "velho.db"
    import sqlite3 as _s

    c = _s.connect(path)
    c.executescript(core.SCHEMA)
    c.commit()
    c.close()
    con = core.open_db(path)
    assert "extra_rounds" in {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
