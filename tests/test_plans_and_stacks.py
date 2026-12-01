"""A plan approved before the code, a phase stacked on an approved one, a person as the reviewer,
a question to the owner, where the queue is held and the batch merge with bisection."""

import json

import pytest

from bifrost import cli, core, requests
from bifrost.config import Config
from bifrost.core import BifrostError
from bifrost.merge import merge_phase
from tests.conftest import commit_file, git, phase

T0 = 1_000_000.0


def run(repo, db, capsys, *args):
    """Runs the CLI; returns (exit code, the JSON it printed or None)."""
    capsys.readouterr()
    code = cli.main(["--repo", str(repo), "--db", str(db), *args])
    out = capsys.readouterr().out
    return code, json.loads(out) if code == 0 and out.strip() else None


def started(con, repo, agent, phase_id, **kw):
    data = core.start_phase(con, repo, agent, phase_id, now=kw.pop("now", T0), **kw)
    return repo / data["worktree"].split("/projeto/")[-1], data


def approved(con, repo, agent, phase_id, file, content="x\n", reviewer="c1"):
    """Starts the phase, commits `file` and gets it APPROVED. Returns (worktree, review)."""
    wt, _ = started(con, repo, agent, phase_id)
    commit_file(wt, file, content)
    r = core.request_review(con, wt, agent, "resumo", "ok", now=T0)
    core.claim_review(con, reviewer, r["review"], T0)
    core.submit_review(con, repo, reviewer, r["review"], "approved", now=T0)
    return wt, r["review"]


def stacked(con, phase_id, parent, touches=("**",), **kw):
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=f"Fase {phase_id}",
        instructions="faça", base_branch="integ", touches=touches, stack_on=parent, **kw,
    )  # fmt: skip


def integration(repo):
    """The repository itself as the integration checkout: on `integ`, worktrees ignored."""
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n")
    git(repo, "checkout", "-q", "integ")


# ── a phase stacked on an approved one ───────────────────────────────────────────────────────


def test_a_stacked_phase_starts_from_its_approved_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    phase(con, "c", blocked_by=("a",))
    wt_a, _ = started(con, repo, "g1", "a")
    commit_file(wt_a, "a.txt", "da mãe\n")
    r = core.request_review(con, wt_a, "g1", "resumo", "ok", now=T0)
    with pytest.raises(BifrostError) as e:  # in review is not approved yet
        core.start_phase(con, repo, "g2", "b", now=T0)
    assert e.value.code == "PHASE_BLOCKED"
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    queue = core.ready_work(con, "g2", T0)
    assert [x["phase"] for x in queue["queue"]] == ["b"]  # `c` only depends: it still waits
    assert {"phase": "c", "reason": "waits for a"} in queue["waiting"]
    wt_b, data = started(con, repo, "g2", "b")
    assert data["stacked_on"] == {"phase": "a", "branch": "feat/t-a"}
    assert (wt_b / "a.txt").read_text() == "da mãe\n"  # grew from the parent's branch


def test_the_review_of_a_stacked_phase_shows_only_its_own_work(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b, _ = started(con, repo, "g2", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g2", "resumo", "ok", now=T0)
    assert (r["files"], r["commits"]) == (["b.txt"], 1)


def test_a_stacked_phase_is_not_merged_before_its_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b, _ = started(con, repo, "g2", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g2", "resumo", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"
    merge_phase(con, repo, Config(), "a")
    merge_phase(con, repo, Config(), "b")  # no rebase: its history already holds the parent's
    assert [core.phase_status(con, x) for x in ("a", "b")] == ["MERGED", "MERGED"]
    assert (repo / "a.txt").exists() and (repo / "b.txt").exists()


def test_status_says_when_the_parent_moved_under_a_stacked_phase(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    wt_a, _ = approved(con, repo, "g1", "a", "a.txt")
    started(con, repo, "g2", "b")

    def row():
        return next(x for x in core.status(con, T0, repo=repo)["phases"] if x["id"] == "b")

    assert (row()["stacked_on"], row()["parent_moved"]) == ("a", False)
    commit_file(wt_a, "a2.txt")
    assert row()["parent_moved"] is True


def test_stacking_needs_the_same_base_and_adds_the_dependency(con):
    phase(con, "a")
    with pytest.raises(BifrostError) as e:
        core.upsert_phase(
            con, "b", plan="t", phase="b", slug="b", title="B", instructions="x",
            base_branch="outra", stack_on="a",
        )  # fmt: skip
    assert e.value.code == "PHASE_FIELD_INVALID"
    stacked(con, "b", "a")
    assert core.blockers(con, "b", T0) == ["a"]


# ── a question to the owner ──────────────────────────────────────────────────────────────────


def test_a_phase_waiting_for_the_owner_is_not_stalled(con, repo, tmp_path, capsys):
    import time

    phase(con, "a")
    now = time.time()
    core.start_phase(con, repo, "g1", "a", now=now)
    later = now + 3 * 60 * 60
    con.execute("UPDATE phases SET lease_until=?", (later + 60,))
    assert core.status(con, later, repo=repo)["phases"][0]["stalled"] is True
    asked = requests.ask_owner(con, "g1", "a", "posso trocar a lib?", later)
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert (row["stalled"], row["needs_answer"]) == (False, True)
    db = tmp_path / "estado" / "state.db"
    code, _ = run(repo, db, capsys, "requests", "answer", str(asked["request"]))
    assert code == 1  # a question needs the answer text
    code, out = run(
        repo, db, capsys, "requests", "answer", str(asked["request"]), "--answer", "pode"
    )
    assert code == 0 and out["status"] == "answered"
    (mine,) = requests.listing(con, agent="g1")
    assert (mine["question"], mine["answer"]) == ("posso trocar a lib?", "pode")
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert "needs_answer" not in row and row["stalled"] is True


def test_only_the_holder_asks_and_the_question_cannot_be_empty(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g2", "a", "?")
    assert e.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g1", "a", " ")
    assert e.value.code == "REQUEST_DATA_REQUIRED"
