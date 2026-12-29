"""factory-3c: what `bifrost run` would start next, and why not the rest (F3)."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bifrost import core, factory_queue
from bifrost.config import Config
from tests.conftest import phase

NOW = 1_000_000.0
COMMANDS = {
    role: [f"{role}-client", "{phase}", "{review}", "{worktree}", "--as={agent}"]
    for role in ("impl", "fix", "rev")
}
PERSON = "claude-1"


def impl(phase_id: str) -> str:
    return f"factory-{phase_id}-impl"


def held(
    con: sqlite3.Connection,
    phase_id: str,
    agent: str,
    *,
    lease: float = NOW + 60,
    worktree: str | None = None,
) -> None:
    con.execute(
        "UPDATE phases SET started=1, claimed_by=?, lease_until=?, worktree=? WHERE id=?",
        (agent, lease, worktree, phase_id),
    )


def review(
    con: sqlite3.Connection,
    phase_id: str,
    author: str,
    *,
    verdict: str | None = None,
    reviewer: str | None = None,
    until: float | None = None,
) -> int:
    status = "DONE" if verdict else "CLAIMED" if reviewer else "PENDING"
    cursor = con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, status, claimed_by, claim_until, verdict, created_at)"
        " VALUES (?,?,'abc','s','t','[]',1,?,?,?,?,?)",
        (phase_id, author, status, reviewer, until, verdict, NOW),
    )
    return int(cursor.lastrowid or 0)


def plan(con: sqlite3.Connection, repo: Path, **options: Any) -> factory_queue.Plan:
    return factory_queue.plan_runs(con, repo, COMMANDS, now=NOW, **options)


def started(result: factory_queue.Plan) -> list[tuple[str, str]]:
    return [(r.phase, r.command) for r in result.runs]


def reasons(result: factory_queue.Plan) -> dict[str, str]:
    return {s.phase: s.reason for s in result.skipped}


def test_order_reviews_then_returned_then_abandoned_then_open(con, repo):
    for name, priority in (("open", 0), ("gone", 1), ("back", 2), ("rev", 3)):
        phase(con, name, priority=priority, touches=(f"{name}.py",))
    held(con, "gone", impl("gone"), lease=NOW - 1)
    held(con, "back", impl("back"))
    review(con, "back", impl("back"), verdict="changes_requested")
    held(con, "rev", impl("rev"))
    review(con, "rev", impl("rev"))
    assert started(plan(con, repo)) == [
        ("rev", "rev"),
        ("back", "fix"),
        ("gone", "impl"),
        ("open", "impl"),
    ]


def test_same_database_gives_the_same_order_whatever_the_insertion_order(tmp_path, repo):
    results = []
    for n, names in enumerate((["a", "b", "c"], ["c", "a", "b"])):
        con = core.open_db(tmp_path / f"{n}.db")
        for name in names:
            phase(con, name, touches=(f"{name}.py",))
        results.append(plan(con, repo))
        con.close()
    assert results[0] == results[1]
    assert [r.phase for r in results[0].runs] == ["a", "b", "c"]


def test_pending_reviews_go_oldest_first(con, repo):
    for name in ("a", "b"):
        phase(con, name, touches=(f"{name}.py",))
        held(con, name, impl(name))
    review(con, "b", impl("b"))
    review(con, "a", impl("a"))
    assert started(plan(con, repo)) == [("b", "rev"), ("a", "rev")]


def test_placeholders_and_ids_for_each_role(con, repo, tmp_path):
    for name in ("open", "gone", "back", "rev"):
        phase(con, name, touches=(f"{name}.py",))
    trees = {name: tmp_path / f"wt {{agent}} {name}" for name in ("gone", "back", "rev")}
    for tree in trees.values():
        tree.mkdir()
    held(con, "gone", impl("gone"), lease=NOW - 1, worktree=str(trees["gone"]))
    held(con, "back", impl("back"), worktree=str(trees["back"]))
    returned = review(con, "back", impl("back"), verdict="changes_requested")
    held(con, "rev", impl("rev"), worktree=str(trees["rev"]))
    pending = review(con, "rev", impl("rev"))
    runs = {r.phase: r for r in plan(con, repo).runs}
    expected = {
        "rev": ("rev", "factory-rev-rev", str(pending), str(trees["rev"])),
        "back": ("impl", "factory-back-impl", str(returned), str(trees["back"])),
        "gone": ("impl", "factory-gone-impl", "", str(trees["gone"])),
        "open": ("impl", "factory-open-impl", "", str(repo)),
    }
    for name, (role, agent, review_id, tree) in expected.items():
        run = runs[name]
        assert (run.role, run.agent, run.review, run.worktree) == (role, agent, review_id, tree)
        # one argument stays one argument, and a value is never expanded again
        assert run.argv == (f"{run.command}-client", name, review_id, tree, f"--as={agent}")
        assert run.values == {
            "phase": name,
            "review": review_id,
            "worktree": tree,
            "agent": agent,
        }


def test_missing_worktree_falls_back_to_the_repository_root(con, repo, tmp_path):
    phase(con, "a")
    held(con, "a", impl("a"), lease=NOW - 1, worktree=str(tmp_path / "removed"))
    assert plan(con, repo).runs[0].worktree == str(repo)


@pytest.mark.parametrize("state", ["in_review", "returned", "abandoned", "working"])
def test_a_phase_held_by_a_person_is_listed_and_never_run(con, repo, state):
    phase(con, "a")
    held(con, "a", PERSON, lease=NOW - 1 if state == "abandoned" else NOW + 60)
    if state == "in_review":
        review(con, "a", PERSON)
    if state == "returned":
        review(con, "a", PERSON, verdict="changes_requested")
    result = plan(con, repo)
    assert result.runs == ()
    assert PERSON in reasons(result)["a"]


@pytest.mark.parametrize("holder", ["factory-1", "factory-other-impl", "factory-a-rev"])
def test_only_the_phases_own_implementer_id_is_resumed(con, repo, holder):
    phase(con, "a")
    held(con, "a", holder)
    review(con, "a", holder, verdict="changes_requested")
    result = plan(con, repo)
    assert result.runs == ()
    assert holder in reasons(result)["a"]


def test_a_reviewer_id_that_authored_a_round_is_not_offered(con, repo):
    phase(con, "a")
    held(con, "a", impl("a"))
    review(con, "a", "factory-a-rev", verdict="changes_requested")
    review(con, "a", impl("a"))
    result = plan(con, repo)
    assert result.runs == ()
    assert "author" in reasons(result)["a"]


def test_review_other_family_does_not_hide_the_review(con, repo):
    # the family of a reviewer that never connected comes from the runner's config, not the db
    phase(con, "a")
    held(con, "a", impl("a"))
    review(con, "a", impl("a"))
    result = plan(con, repo, config=Config(review_other_family=True))
    assert started(result) == [("a", "rev")]


def test_a_review_claim_is_skipped_while_live_and_offered_once_expired(con, repo):
    for name in ("live", "dead"):
        phase(con, name, touches=(f"{name}.py",))
        held(con, name, impl(name))
    review(con, "live", impl("live"), reviewer="codex-1", until=NOW + 60)
    review(con, "dead", impl("dead"), reviewer="factory-dead-rev", until=NOW - 1)
    result = plan(con, repo)
    assert started(result) == [("dead", "rev")]
    assert "codex-1" in reasons(result)["live"]


def test_states_the_runner_never_touches_are_listed(con, repo):
    for name in ("approved", "blocked", "pr", "busy", "waits", "done", "out"):
        phase(con, name, touches=(f"{name}.py",))
    for name in ("approved", "blocked", "pr", "busy"):
        held(con, name, impl(name))
    review(con, "approved", impl("approved"), verdict="approved")
    review(con, "blocked", impl("blocked"), verdict="blocked")
    review(con, "pr", impl("pr"), verdict="approved")
    con.execute("UPDATE phases SET pr_url='u', pr_sha='abc' WHERE id='pr'")
    con.execute("INSERT INTO edges (from_id, to_id) VALUES ('busy', 'waits')")
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='done'")
    con.execute("UPDATE phases SET dropped_at=1 WHERE id='out'")
    result = plan(con, repo)
    assert result.runs == ()
    got = reasons(result)
    assert sorted(got) == ["approved", "blocked", "busy", "pr", "waits"]
    assert "APPROVED" in got["approved"]
    assert "BLOCKED" in got["blocked"]
    assert "PR_OPEN" in got["pr"]
    assert "IN_PROGRESS" in got["busy"]
    assert got["waits"] == "waits for busy"


@pytest.mark.parametrize("lease", [NOW + 60, NOW - 1])
def test_return_limit_stops_fix_and_take_over_until_a_round_is_granted(con, repo, lease):
    phase(con, "a")
    held(con, "a", impl("a"), lease=lease)
    for _ in range(3):
        review(con, "a", impl("a"), verdict="changes_requested")
    if lease < NOW:
        # an expired claim whose last review was superseded is ABANDONED, not CHANGES_REQUESTED
        review(con, "a", impl("a"), verdict="superseded")
    result = plan(con, repo)
    assert result.runs == ()
    assert "RETURN_LIMIT_REACHED" in reasons(result)["a"]
    core.grant_round(con, "a", 1, config=Config())
    assert [r.phase for r in plan(con, repo).runs] == ["a"]


def test_a_conflict_return_is_fixed_and_does_not_count(con, repo):
    phase(con, "a")
    held(con, "a", impl("a"))
    approved = review(con, "a", impl("a"), verdict="approved")
    returned = core.return_for_conflict(con, "a", approved, ["x.py"], now=NOW)
    result = plan(con, repo, config=Config(max_rounds=1))
    assert started(result) == [("a", "fix")]
    assert result.runs[0].review == str(returned)


@pytest.mark.parametrize("state", ["open", "abandoned", "returned", "in_review"])
def test_parked_phases_are_skipped_in_every_state(con, repo, state):
    phase(con, "a")
    if state != "open":
        held(con, "a", impl("a"), lease=NOW - 1 if state == "abandoned" else NOW + 60)
    if state == "returned":
        review(con, "a", impl("a"), verdict="changes_requested")
    if state == "in_review":
        review(con, "a", impl("a"))
    result = plan(con, repo, parked={"a"})
    assert result.runs == ()
    assert "parked" in reasons(result)["a"]


def test_open_phases_respect_lanes_and_the_agent_limit(con, repo):
    phase(con, "busy", lane="x", touches=("busy.py",))
    phase(con, "same", lane="x", touches=("same.py",))
    phase(con, "free", touches=("free.py",))
    held(con, "busy", PERSON)
    assert reasons(plan(con, repo))["same"] == "lane x occupied by busy"
    assert reasons(plan(con, repo, config=Config(max_agents=1)))["free"].startswith("limit of 1")


def test_reading_writes_nothing_and_renews_no_claim(tmp_path, con, repo):
    phase(con, "a", touches=("a.py",))
    phase(con, "b", touches=("b.py",))
    held(con, "a", impl("a"))
    held(con, "b", PERSON)
    # a claim of a session whose process is gone: `ready_work` would expire it
    con.execute(
        "INSERT INTO agents (session, agent, pid, started_at, last_seen) VALUES ('s',?,?,0,0)",
        (PERSON, 2**22 + 1),
    )
    con.execute("UPDATE phases SET claimed_session='s' WHERE id='b'")
    before = list(con.iterdump())
    reader = sqlite3.connect(
        f"{(tmp_path / 'estado' / 'state.db').as_uri()}?mode=ro", uri=True, isolation_level=None
    )
    reader.row_factory = sqlite3.Row
    assert sorted(reasons(plan(reader, repo))) == ["a", "b"]
    assert not reader.in_transaction
    reader.close()
    assert list(con.iterdump()) == before


def test_one_snapshot_even_if_the_queue_changes_midway(
    tmp_path, con, repo, monkeypatch: pytest.MonkeyPatch
):
    phase(con, "a")
    held(con, "a", impl("a"))
    pending = review(con, "a", impl("a"))
    other = core.open_db(tmp_path / "estado" / "state.db")
    original = core._board

    def board_then_claim(c: sqlite3.Connection, now: float) -> Any:
        result = original(c, now)
        other.execute(
            "UPDATE reviews SET status='CLAIMED', claimed_by='codex-1', claim_until=? WHERE id=?",
            (NOW + 60, pending),
        )
        return result

    monkeypatch.setattr(core, "_board", board_then_claim)
    assert started(plan(con, repo)) == [("a", "rev")]
    other.close()


def test_an_abandoned_phase_start_phase_would_refuse_is_not_offered(con, repo):
    phase(con, "busy", lane="x", touches=("busy.py",))
    phase(con, "gone", lane="x", touches=("gone.py",))
    held(con, "busy", PERSON)
    held(con, "gone", impl("gone"), lease=NOW - 1)
    result = plan(con, repo)
    assert result.runs == ()
    assert reasons(result)["gone"] == "lane x occupied by busy"
