"""Races and partial failures: each test reproduces a defect pointed out in the bifrost review."""

import threading
from pathlib import Path

import pytest

from bifrost import core
from bifrost.core import BifrostError
from tests.conftest import commit_file, git, merge_, phase

T0 = 1_000_000.0


def deliver(con, repo, agent, phase_id, file="a.txt"):
    core.start_phase(con, repo, agent, phase_id, now=T0)
    wt = repo / ".claude/worktrees" / core._worktree_name(f"feat/t-{phase_id}")
    commit_file(wt, file)
    return wt, core.request_review(con, wt, agent, "resumo", "make check: ok", now=T0)


def prepare_merge(con, repo):
    """Phase `a` delivered, taken by c1 and merged into the base: only `submit_review` left."""
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    merge_(repo, "feat/t-a")
    return wt, r


# ── 1. the review changes between validation and saving the verdict ─────────────────────────────


def test_verdict_not_applied_if_review_changed_during_git_check(con, repo, monkeypatch):
    _, r = prepare_merge(con, repo)
    original = core._verify_merge

    def with_swaps(*args, **kwargs):
        original(*args, **kwargs)
        # the window: the implementer replaced the review (new head) after git was checked
        con.execute(
            "UPDATE reviews SET head_sha='novo', status='PENDING', claimed_by=NULL,"
            " claim_until=NULL WHERE id=?",
            (r["review"],),
        )

    monkeypatch.setattr(core, "_verify_merge", with_swaps)
    with pytest.raises(BifrostError, match="changed"):
        core.submit_review(
            con,
            Path(git(repo, "rev-parse", "--show-toplevel")),
            "c1",
            r["review"],
            "merged",
            now=T0,
        )
    assert core.phase_status(con, "a", T0) != "MERGED"


def test_verdict_not_applied_if_other_reviewer_took_review_in_window(con, repo, monkeypatch):
    _, r = prepare_merge(con, repo)
    original = core._verify_merge

    def with_swaps(*args, **kwargs):
        original(*args, **kwargs)
        con.execute(
            "UPDATE reviews SET claimed_by='c2', claim_until=? WHERE id=?",
            (T0 + 9999, r["review"]),
        )

    monkeypatch.setattr(core, "_verify_merge", with_swaps)
    with pytest.raises(BifrostError, match="changed"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    assert core.phase_status(con, "a", T0) != "MERGED"


def test_new_review_request_does_not_crash_with_review_in_progress(con, repo):
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    commit_file(wt, "b.txt")
    with pytest.raises(BifrostError, match="is being reviewed by c1"):
        core.request_review(con, wt, "g1", "novo", "ok", now=T0 + 5)
    # with the reviewer's lease expired, the request may replace the review
    after = T0 + core.CLAIM_REVIEW_S + 1
    new = core.request_review(con, wt, "g1", "novo", "ok", now=after)
    assert new["review"] == r["review"] and new["commits"] == 2


# ── 5. the reviewer's lease also counts when submitting ─────────────────────────────────


def test_reviewer_cannot_submit_after_lease_expired(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    expired = T0 + core.CLAIM_REVIEW_S + 1
    with pytest.raises(BifrostError, match="expired"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=expired)
    # within the deadline it still counts
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=T0 + 60)


# ── 3. a failed worktree creation must not leave the phase reserved ───────────────────────────


def test_start_phase_git_failure_releases_lease(con, repo):
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="a", instructions="x",
        base_branch="nao-existe", lane="A",
    )  # fmt: skip
    with pytest.raises(BifrostError, match="nao-existe"):
        core.start_phase(con, repo, "g1", "a", now=T0)
    assert core.phase_status(con, "a", T0) == "OPEN"
    assert core.ready_work(con, "g1", T0)["active"] == []


def test_start_phase_failure_restores_previous_abandoned_state(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    after = T0 + core.PHASE_LEASE_S + 1
    assert core.phase_status(con, "a", after) == "ABANDONED"
    con.execute("UPDATE phases SET base_branch='nao-existe' WHERE id='a'")
    # the previous agent's worktree vanishes, so git is called and fails
    git(repo, "worktree", "remove", "--force", ".claude/worktrees/feat-t-a")
    with pytest.raises(BifrostError):
        core.start_phase(con, repo, "g2", "a", now=after)
    assert core.phase_status(con, "a", after) == "ABANDONED"
    assert con.execute("SELECT claimed_by FROM phases WHERE id='a'").fetchone()[0] == "g1"


# ── failing fetch: do not confirm a merge against a possibly stale ref ───────────────


def break_origin(repo):
    git(repo, "remote", "set-url", "origin", "/caminho/que/nao/existe.git")


def test_merge_is_not_verified_when_fetch_fails(con, repo):
    _, r = prepare_merge(con, repo)
    break_origin(repo)
    with pytest.raises(BifrostError, match="could not update origin/integ"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    assert core.phase_status(con, "a", T0) == "IN_REVIEW"


def test_mark_merged_failure_closes_and_fetch_false_keeps_explicit_decision(con, repo):
    phase(con, "a")
    sha = git(repo, "rev-parse", "origin/integ")
    break_origin(repo)
    with pytest.raises(BifrostError, match="could not update"):
        core.mark_merged(con, repo, "a", sha)
    core.mark_merged(
        con, repo, "a", sha, fetch=False
    )  # whoever asks without fetch assumes the local ref
    assert core.phase_status(con, "a", T0) == "MERGED"


def test_start_phase_with_broken_fetch_continues_with_warning(con, repo):
    phase(con, "a")
    break_origin(repo)
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    assert "fetch" in d["warning"] and Path(d["worktree"]).exists()


# ── 2. db identity ──────────────────────────────────────────────────────────────────


def test_repos_with_same_name_in_different_folders_do_not_share_db(tmp_path, monkeypatch):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    repos = []
    for folder in ("a", "b"):
        r = tmp_path / folder / "api"
        r.mkdir(parents=True)
        git(r, "init", "-q") if False else core._git(r, "init", "-q")
        repos.append(r)
    pa, pb = core.state_path(repos[0]), core.state_path(repos[1])
    assert pa != pb and pa.parent.name.startswith("api-") and pb.parent.name.startswith("api-")


def test_worktrees_of_same_repo_share_db(con, repo, monkeypatch, tmp_path):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    assert core.state_path(wt) == core.state_path(repo)


# ── real concurrency: the reviewer's lease has a single winner ───────────────────────────


def test_concurrent_claim_has_single_winner(con, repo, tmp_path):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    db = tmp_path / "estado" / "state.db"
    barrier = threading.Barrier(6)
    results: list[str] = []

    def contend(name: str) -> None:
        c = core.open_db(db)
        try:
            barrier.wait()
            core.claim_review(c, name, r["review"], T0)
            results.append("ok")
        except BifrostError:
            results.append("recusado")
        finally:
            c.close()

    threads = [threading.Thread(target=contend, args=(f"c{i}",)) for i in range(6)]
    [f.start() for f in threads]
    [f.join() for f in threads]
    assert sorted(results) == ["ok"] + ["recusado"] * 5


def test_verdict_not_applied_if_lease_expires_during_git_check(con, repo, monkeypatch):
    _, r = prepare_merge(con, repo)
    original = core._verify_merge

    def expires_in_middle(*args, **kwargs):
        original(*args, **kwargs)
        con.execute("UPDATE reviews SET claim_until=? WHERE id=?", (T0 - 1, r["review"]))

    monkeypatch.setattr(core, "_verify_merge", expires_in_middle)
    with pytest.raises(BifrostError, match="changed"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    assert core.phase_status(con, "a", T0) != "MERGED"
