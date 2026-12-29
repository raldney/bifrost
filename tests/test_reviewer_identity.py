"""Nobody reviews a phase they worked on, and a phase that changes hands takes its verdicts
along."""

import os
import sqlite3
from pathlib import Path

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.errors import BifrostError
from tests.conftest import commit_file, phase
from tests.test_server import data, run_session

T0 = 1_000_000.0
OTHER = Config(review_other_family=True)
FINDING = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]


def start(con, repo, agent, phase_id="a") -> Path:
    return Path(core.start_phase(con, repo, agent, phase_id, now=T0)["worktree"])


def ask(con, wt, agent, name="a.txt", content="x\n") -> int:
    commit_file(wt, name, content)
    return core.request_review(con, wt, agent, "r", "ok", now=T0)["review"]


def send_back(con, repo, review, reviewer="c-1"):
    core.claim_review(con, reviewer, review, T0)
    core.submit_review(
        con, repo, reviewer, review, "changes_requested", findings=FINDING, now=T0
    )


def session(con, agent, client=None, **kw):
    return core.agent_connect(con, agent, pid=os.getpid(), client=client, now=T0, **kw)


def refusal(con, agent, review, config=None) -> str:
    """The code `claim_review` refuses with, after checking `claimable_reviews` agrees."""
    offered = core.claimable_reviews(con, agent, T0, config=config)
    assert review not in [r["review"] for r in offered]
    with pytest.raises(BifrostError) as e:
        core.claim_review(con, agent, review, T0, config=config)
    return e.value.code


def inbox(con, agent):
    return [m["review"] for m in core.inbox(con, agent, renew=False)]


# ── (e) the verdicts follow the phase ────────────────────────────────────────────────────────


@pytest.mark.parametrize("read_first", [False, True])
def test_a_reassigned_phase_takes_its_verdict_along(con, repo, read_first):
    phase(con, "a")
    wt = start(con, repo, "g-1")
    review = ask(con, wt, "g-1")
    send_back(con, repo, review)
    if read_first:
        core.ack(con, "g-1", review)
    core.reassign(con, "a", "g-5", now=T0)
    assert inbox(con, "g-5") == [review] and inbox(con, "g-1") == []
    with pytest.raises(BifrostError):
        core.ack(con, "g-1", review)
    core.ack(con, "g-5", review)
    assert inbox(con, "g-5") == []


def test_asking_again_clears_the_previous_authors_verdict(con, repo):
    phase(con, "a")
    wt = start(con, repo, "g-1")
    send_back(con, repo, ask(con, wt, "g-1"))
    core.reassign(con, "a", "g-5", now=T0)
    ask(con, wt, "g-5", content="fixed\n")
    assert inbox(con, "g-5") == [] and inbox(con, "g-1") == []


# ── nobody reviews what they worked on ───────────────────────────────────────────────────────


def two_authors(con, repo) -> int:
    """Round 1 by g-1, round 2 by g-5; returns round 2."""
    phase(con, "a")
    wt = start(con, repo, "g-1")
    send_back(con, repo, ask(con, wt, "g-1"))
    core.reassign(con, "a", "g-5", now=T0)
    return ask(con, wt, "g-5", content="fixed\n")


def test_the_author_of_an_earlier_round_cannot_review_the_next(con, repo):
    assert refusal(con, "g-1", two_authors(con, repo)) == "REVIEWER_IS_AUTHOR"


def test_replacing_an_open_review_keeps_who_opened_it_out(con, repo):
    phase(con, "a")
    wt = start(con, repo, "g-1")
    ask(con, wt, "g-1")
    con.execute("UPDATE phases SET claimed_by='g-5', claimed_session=NULL")
    review = ask(con, wt, "g-5", content="more\n")
    assert refusal(con, "g-1", review) == "REVIEWER_IS_AUTHOR"
    assert refusal(con, "g-5", review) == "REVIEWER_IS_AUTHOR"
    # both stay on record: g-5 is still an author after the phase leaves its hands
    rows = con.execute("SELECT implemented_by, status FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("g-1", "SUPERSEDED"), ("g-5", "PENDING")]


def test_a_holder_renamed_on_wake_cannot_review_its_own_work(con, repo):
    phase(con, "a")
    wt = start(con, repo, "g-1")
    review = ask(con, wt, "g-1")
    con.execute("UPDATE phases SET claimed_by='g-2'")
    assert refusal(con, "g-2", review) == "REVIEWER_IS_AUTHOR"
    again = ask(con, wt, "g-2", content="more\n")
    assert refusal(con, "g-2", again) == "REVIEWER_IS_AUTHOR"


# ── families ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reviewer", "client", "author"),
    [
        ("reviewer", "claude-code", "claude-1"),
        ("bob", "agy", "gemini-1"),
        ("bob", "gemini-cli", "gemini-1"),
        ("Claude-9", None, "claude-1"),
    ],
)
def test_the_family_comes_from_the_client_before_the_name(con, repo, reviewer, client, author):
    phase(con, "a")
    review = ask(con, start(con, repo, author), author)
    session(con, reviewer, client)
    assert refusal(con, reviewer, review, OTHER) == "REVIEWER_SAME_FAMILY"


def test_a_declared_family_wins_over_the_client(con, repo):
    phase(con, "a")
    session(con, "alice", "claude-code", family=" Qwen ")
    review = ask(con, start(con, repo, "alice"), "alice")
    session(con, "bob", "codex", family="qwen")
    assert refusal(con, "bob", review, OTHER) == "REVIEWER_SAME_FAMILY"
    session(con, "carol", "claude-code")
    core.claim_review(con, "carol", review, T0, config=OTHER)


def test_the_family_of_every_round_counts(con, repo):
    phase(con, "a")
    wt = start(con, repo, "claude-1")
    send_back(con, repo, ask(con, wt, "claude-1"))
    core.reassign(con, "a", "codex-1", now=T0)
    review = ask(con, wt, "codex-1", content="fixed\n")
    assert refusal(con, "claude-2", review, OTHER) == "REVIEWER_SAME_FAMILY"
    core.claim_review(con, "gemini-1", review, T0, config=OTHER)


def test_one_name_under_two_clients_keeps_both_families(con, repo):
    phase(con, "a")
    wt = start(con, repo, "dev")
    first = session(con, "dev", "claude-code")
    send_back(con, repo, ask(con, wt, "dev"))
    core.agent_disconnect(con, first, now=T0)
    core.agent_connect(con, "dev", pid=os.getpid(), client="codex", now=T0 + 1)
    review = ask(con, wt, "dev", content="fixed\n")
    assert refusal(con, "claude-9", review, OTHER) == "REVIEWER_SAME_FAMILY"


def test_opencode_says_nothing_about_the_model(con, repo):
    phase(con, "a")
    review = ask(con, start(con, repo, "claude-1"), "claude-1")
    session(con, "claude-2", "opencode")
    assert refusal(con, "claude-2", review, OTHER) == "REVIEWER_SAME_FAMILY"


@pytest.mark.parametrize(("author", "reviewer"), [("claude-1", "alice"), ("alice", "claude-1")])
def test_an_unknown_family_is_refused_only_when_another_one_is_asked_for(
    con, repo, author, reviewer
):
    phase(con, "a")
    review = ask(con, start(con, repo, author), author)
    assert refusal(con, reviewer, review, OTHER) == "REVIEWER_FAMILY_UNKNOWN"
    with pytest.raises(BifrostError, match=r"alice.*BIFROST_FAMILY"):
        core.claim_review(con, reviewer, review, T0, config=OTHER)
    core.claim_review(con, reviewer, review, T0)


def test_the_family_survives_a_wake_and_a_return(con, repo):
    old = session(con, "alice", family="qwen")
    core.agent_disconnect(con, old, now=T0)
    name, new = core.agent_wake(con, "alice", old, pid=os.getpid(), now=T0)
    assert con.execute("SELECT family FROM agents WHERE session=?", (new,)).fetchone()[0] == "qwen"
    phase(con, "a")
    review = ask(con, start(con, repo, name), name)
    core.claim_review(con, "c-1", review, T0)
    core.submit_review(con, repo, "c-1", review, "approved", now=T0)
    core.return_to_author(con, "a", review, FINDING, "n", reason="x", now=T0)
    assert [r[0] for r in con.execute("SELECT family FROM reviews")] == ["qwen", "qwen"]


def test_an_older_database_is_migrated_and_its_rows_still_resolve(con, repo, tmp_path):
    phase(con, "a")
    review = ask(con, start(con, repo, "claude-1"), "claude-1")
    db = tmp_path / "estado" / "state.db"
    con.execute("ALTER TABLE reviews DROP COLUMN family")
    con.execute("ALTER TABLE agents DROP COLUMN family")
    for _ in range(2):
        again = core.open_db(db)
        assert "family" in {r[1] for r in again.execute("PRAGMA table_info(agents)")}
        assert refusal(again, "claude-2", review, OTHER) == "REVIEWER_SAME_FAMILY"
        again.close()


# ── the merged count ─────────────────────────────────────────────────────────────────────────


def test_ready_work_and_status_count_the_same_phases(con, repo):
    phase(con, "a")
    phase(con, "b")
    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
    core.upsert_phase(
        con, "c", plan="t", phase="c", slug="c", title="c", instructions="x",
        base_branch="integ", touches=("c.txt",),
    )  # fmt: skip
    con.execute("UPDATE phases SET dropped_at=? WHERE id='c'", (T0,))
    assert core.ready_work(con, "g-1", T0)["merged"] == core.status(con, T0)["merged"] == "1/2"


# ── the server ───────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("agent", ["alice", "codex-1"])
def test_the_server_stores_the_declared_family(repo, tmp_path, agent):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    con.close()

    async def script(s):
        wt = Path(data(await s.call_tool("start_phase", {"phase_id": "a"}))["worktree"])
        commit_file(wt, "a.txt")
        await s.call_tool("request_review", {"summary": "r", "tests": "ok", "cwd": str(wt)})

    run_session(repo, db, agent, script, extra_env={"BIFROST_FAMILY": "Qwen"})
    con = sqlite3.connect(db)
    assert con.execute("SELECT DISTINCT family FROM agents").fetchall() == [("qwen",)]
    assert con.execute("SELECT family FROM reviews").fetchall() == [("qwen",)]
    con.close()
