"""`bifrost reassign`: the owner hands a phase's claim to another agent."""

import json

import pytest

from bifrost import core
from bifrost.core import BifrostError
from tests.conftest import commit_file, phase
from tests.test_core import T0


def _start(con, repo, agent, phase_id):
    data = core.start_phase(con, repo, agent, phase_id, now=T0)
    return repo / data["worktree"].split("/projeto/")[-1]


def _claimed_by(con, phase_id):
    return con.execute("SELECT claimed_by FROM phases WHERE id=?", (phase_id,)).fetchone()[0]


def test_in_progress_phase_goes_to_new_agent_who_can_request_review(con, repo):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.reassign(con, "a", "g5", now=T0)
    assert (r["from"], r["to"], r["status"]) == ("g1", "g5", "IN_PROGRESS")
    assert _claimed_by(con, "a") == "g5"
    assert core.request_review(con, wt, "g5", "r", "ok", now=T0)["review"]
    with pytest.raises(BifrostError, match="reserved for g5"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def test_old_holder_heartbeat_no_longer_renews_the_claim(con, repo):
    phase(con, "a")
    _start(con, repo, "g1", "a")
    core.reassign(con, "a", "g5", now=T0)
    lease = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1", (T0 + 99_999, "g1")
    )
    assert con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0] == lease


def test_changes_requested_phase_can_be_reassigned(con, repo):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}], now=T0,
    )  # fmt: skip
    assert core.reassign(con, "a", "g5", now=T0)["status"] == "CHANGES_REQUESTED"


def test_abandoned_phase_can_be_reassigned(con, repo):
    phase(con, "a")
    _start(con, repo, "g1", "a")
    later = T0 + core.PHASE_LEASE_S + 1
    assert core.reassign(con, "a", "g5", now=later)["status"] == "ABANDONED"
    assert core.phase_status(con, "a", later) == "IN_PROGRESS"


@pytest.mark.parametrize("verdict", [None, "approved"])
def test_open_or_approved_review_refuses(con, repo, verdict):
    phase(con, "a")
    wt = _start(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    if verdict:
        core.claim_review(con, "c1", r["review"], T0)
        core.submit_review(con, repo, "c1", r["review"], verdict, now=T0)
    with pytest.raises(BifrostError, match="only IN_PROGRESS"):
        core.reassign(con, "a", "g5", now=T0)
    assert _claimed_by(con, "a") == "g1"


def test_open_phase_refuses_start_phase_is_the_way(con):
    phase(con, "a")
    with pytest.raises(BifrostError, match="is OPEN"):
        core.reassign(con, "a", "g5", now=T0)


def test_same_agent_and_empty_agent_refuse(con, repo):
    phase(con, "a")
    _start(con, repo, "g1", "a")
    with pytest.raises(BifrostError, match="already with g1"):
        core.reassign(con, "a", "g1", now=T0)
    with pytest.raises(BifrostError, match="needs the agent"):
        core.reassign(con, "a", "  ", now=T0)


def test_event_records_both_agents(con, repo):
    phase(con, "a")
    _start(con, repo, "g1", "a")
    core.reassign(con, "a", "g5", now=T0)
    row = con.execute("SELECT agent, data FROM events WHERE kind='phase_reassigned'").fetchone()
    assert row[0] == "owner"
    assert json.loads(row[1]) == {"previous": "g1", "to": "g5"}
