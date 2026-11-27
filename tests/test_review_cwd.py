"""`request_review` with no `cwd`: the server runs at the repository root (on a protected branch),
so the default is the worktree of the one phase the agent is working on."""

import pytest

from bifrost import core
from bifrost.core import BifrostError
from tests.conftest import commit_file, phase
from tests.test_core import T0


def _start(con, repo, agent, phase_id):
    data = core.start_phase(con, repo, agent, phase_id, now=T0)
    return repo / data["worktree"].split("/projeto/")[-1]


def test_without_cwd_uses_worktree_of_the_agents_phase(con, repo):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    where = core.review_cwd(con, repo, "g1", now=T0)
    assert where.resolve() == wt.resolve()
    r = core.request_review(con, where, "g1", "r", "ok", now=T0)
    assert r["files"] == ["a.txt"]


def test_without_phase_falls_back_to_repo_and_refusal_says_to_pass_cwd(con, repo):
    phase(con, "a")
    assert core.review_cwd(con, repo, "g1", now=T0) == repo
    with pytest.raises(BifrostError, match="pass `cwd`"):
        core.request_review(con, repo, "g1", "r", "ok", now=T0)


def test_phase_of_another_agent_is_not_used(con, repo):
    phase(con, "a")
    _start(con, repo, "g2", "a")
    assert core.review_cwd(con, repo, "g1", now=T0) == repo


def test_two_live_phases_are_ambiguous_and_fall_back_to_repo(con, repo):
    phase(con, "a", lane="A", touches=("a.txt",))
    phase(con, "b", lane="B", touches=("b.txt",))
    _start(con, repo, "g1", "a")
    _start(con, repo, "g1", "b")
    assert core.review_cwd(con, repo, "g1", now=T0) == repo


def test_approved_phase_does_not_count_as_the_one_in_progress(con, repo):
    phase(con, "a", lane="A", touches=("a.txt",))
    phase(con, "b", lane="B", touches=("b.txt",))
    wt_a = _start(con, repo, "g1", "a")
    commit_file(wt_a, "a.txt")
    r = core.request_review(con, wt_a, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    wt_b = _start(con, repo, "g1", "b")
    assert core.review_cwd(con, repo, "g1", now=T0).resolve() == wt_b.resolve()


def test_changes_requested_phase_is_still_the_agents_phase(con, repo):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}], now=T0,
    )  # fmt: skip
    assert core.review_cwd(con, repo, "g1", now=T0).resolve() == wt.resolve()


def test_removed_worktree_falls_back_to_repo(con, repo):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    con.execute("UPDATE phases SET worktree=? WHERE id='a'", (str(wt / "sumiu"),))
    assert core.review_cwd(con, repo, "g1", now=T0) == repo
