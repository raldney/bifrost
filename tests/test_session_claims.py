"""A claim belongs to the session that took it: a dead one frees the phase at once, a reused name
never inherits another session's phase. The letters (a) to (i) are the red tests of F1."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import core, server, state_mirror
from bifrost.core import BifrostError
from tests.conftest import commit_file, phase

T0 = 1_000_000.0
AFTER_LEASE = T0 + core.PHASE_LEASE_S + 60


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    yield process
    process.kill()
    process.wait()


def connect(con: Any, name: str = "c-1", pid: int = 0, now: float = T0) -> str:
    return core.agent_connect(con, name, pid=pid or os.getpid(), now=now)


def start(con: Any, repo: Path, session: str | None, agent: str = "c-1", now: float = T0) -> Path:
    data = core.start_phase(con, repo, agent, "a", now=now, session=session)
    return Path(data["worktree"])


def ask(con: Any, wt: Path, session: str | None, agent: str = "c-1", now: float = T0) -> int:
    return core.request_review(con, wt, agent, "r", "ok", now=now, session=session)["review"]


def holder(con: Any) -> tuple[str, str | None]:
    row = con.execute("SELECT claimed_by, claimed_session FROM phases WHERE id='a'").fetchone()
    return row["claimed_by"], row["claimed_session"]


def status(con: Any, now: float = T0) -> str:
    return core.phase_status(con, "a", now)


def started(con: Any, repo: Path, pid: int = 0) -> tuple[str, Path]:
    phase(con, "a")
    session = connect(con, pid=pid)
    return session, start(con, repo, session)


def decide(con: Any, verdict: str) -> None:
    con.execute("UPDATE reviews SET verdict=?, status='DONE'", (verdict,))


# (a)
def test_new_session_with_the_same_name_does_not_revive_an_expired_claim(con, repo):
    started(con, repo)
    second = connect(con, now=AFTER_LEASE)

    core.agent_heartbeat(con, second, AFTER_LEASE)
    core.inbox(con, "c-1", AFTER_LEASE, session=second)

    assert status(con, AFTER_LEASE) == "ABANDONED"


@pytest.mark.parametrize("beat", ["heartbeat", "tool call"])
def test_nobody_renews_an_expired_claim_not_even_its_own_session(con, repo, beat):
    session, _ = started(con, repo)

    if beat == "heartbeat":
        core.agent_heartbeat(con, session, AFTER_LEASE)
    else:
        core.ready_work(con, "c-1", AFTER_LEASE, session=session)

    assert status(con, AFTER_LEASE) == "ABANDONED"


# (b)
def test_disconnect_abandons_at_once_and_the_same_client_resumes(con, repo):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")

    core.agent_disconnect(con, session, T0 + 5)

    assert status(con, T0 + 5) == "ABANDONED"
    again = connect(con, now=T0 + 6)
    assert start(con, repo, again, now=T0 + 6) == wt
    assert (wt / "a.txt").is_file()
    assert holder(con) == ("c-1", again)


def test_disconnect_after_the_session_was_closed_for_silence_still_frees(con, repo):
    session, _ = started(con, repo)
    assert core.agents_online(con, T0 + 200) == []

    core.agent_disconnect(con, session, T0 + 201)

    assert status(con, T0 + 201) == "ABANDONED"


def test_disconnect_leaves_a_phase_in_review_alone(con, repo):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    ask(con, wt, session)

    core.agent_disconnect(con, session, T0 + 5)

    assert status(con, T0 + 5) == "IN_REVIEW"


# (c)
@pytest.mark.parametrize("look", ["ready_work", "read only", "start_phase"])
def test_killed_process_frees_its_phase_at_the_next_look(con, repo, sleeper, look):
    started(con, repo, pid=sleeper.pid)
    sleeper.kill()
    sleeper.wait()

    if look == "start_phase":
        start(con, repo, connect(con, "c-2"), agent="c-2")
        assert holder(con)[0] == "c-2"
    else:
        found = core.ready_work(con, "c-2", T0 + 1, renew=look == "ready_work")
        assert [(i["action"], i["phase"]) for i in found["queue"]] == [("take_over", "a")]


@pytest.mark.parametrize("corpse", ["zombie", "reused pid"])
def test_zombie_or_reused_pid_counts_as_dead(con, repo, sleeper, corpse):
    session, _ = started(con, repo, pid=sleeper.pid)
    if corpse == "zombie":
        sleeper.kill()
        os.waitid(os.P_PID, sleeper.pid, os.WEXITED | os.WNOWAIT)
    else:
        con.execute("UPDATE agents SET pid_start='1' WHERE session=?", (session,))

    core.ready_work(con, "c-2", T0 + 1)

    assert status(con, T0 + 1) == "ABANDONED"


def test_silent_live_process_keeps_its_phase_and_the_name_gives_no_access(con, repo):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    name, second = core.agent_connect_slot(con, "c", pid=os.getpid(), now=T0 + 200)

    assert name == "c-1"  # the slot of the silent session was free
    core.ready_work(con, name, T0 + 200, session=second)
    assert status(con, T0 + 200) == "IN_PROGRESS"
    with pytest.raises(BifrostError) as refused:
        ask(con, wt, second, now=T0 + 200)
    assert refused.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    assert holder(con) == ("c-1", session)


def test_process_that_dies_after_going_silent_frees_its_phase(con, repo, sleeper):
    started(con, repo, pid=sleeper.pid)
    core.agents_online(con, T0 + 200)
    sleeper.kill()
    sleeper.wait()

    core.ready_work(con, "c-2", T0 + 201)

    assert status(con, T0 + 201) == "ABANDONED"


def test_calls_of_another_session_of_the_name_do_not_renew_the_claim(con, repo):
    started(con, repo)
    second = connect(con, now=T0 + 200)

    core.ready_work(con, "c-1", T0 + 1500, session=second)
    core.inbox(con, "c-1", T0 + 1700, session=second)

    assert status(con, AFTER_LEASE) == "ABANDONED"


# (d)
def test_live_session_keeps_its_phase_beyond_thirty_minutes(con, repo):
    session, _ = started(con, repo)

    for minute in range(1, 91):
        core.agent_heartbeat(con, session, T0 + 60 * minute)

    assert status(con, T0 + 90 * 60) == "IN_PROGRESS"


def test_tool_calls_of_the_session_renew_its_claim(con, repo):
    session, _ = started(con, repo)

    core.ready_work(con, "c-1", T0 + 1500, session=session)

    assert status(con, T0 + 2500) == "IN_PROGRESS"


# request_review
def test_reassigned_claim_binds_to_the_first_call_of_the_new_holder(con, repo):
    started(con, repo)
    core.reassign(con, "a", "c-2", now=T0)
    assert holder(con) == ("c-2", None)
    other = connect(con, "c-2")

    core.ready_work(con, "c-2", T0 + 1, session=other)

    assert holder(con) == ("c-2", other)


def test_claim_without_a_session_is_taken_by_the_one_that_asks(con, repo):
    phase(con, "a")
    wt = start(con, repo, None)
    commit_file(wt, "a.txt")
    session = connect(con)

    ask(con, wt, session)

    assert holder(con) == ("c-1", session)


@pytest.mark.parametrize("verdict", ["changes_requested", "blocked"])
def test_only_a_returned_phase_goes_to_a_successor_of_an_ended_session(con, repo, verdict):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    ask(con, wt, session)
    decide(con, verdict)
    core.agent_disconnect(con, session, T0 + 5)
    second = connect(con, now=T0 + 6)
    commit_file(wt, "b.txt")

    if verdict == "changes_requested":
        ask(con, wt, second, now=T0 + 6)
        assert holder(con) == ("c-1", second)
    else:
        with pytest.raises(BifrostError) as refused:
            ask(con, wt, second, now=T0 + 6)
        assert refused.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"


def test_returned_phase_of_a_session_still_open_is_not_taken(con, repo):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    ask(con, wt, session)
    decide(con, "changes_requested")

    with pytest.raises(BifrostError) as refused:
        ask(con, wt, connect(con))

    assert refused.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"


# (f)
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE phases SET claimed_by='c-2'",
        "UPDATE phases SET claimed_session='other'",
        "UPDATE phases SET lease_until=0",
        "UPDATE phases SET dropped_at=1",
        "UPDATE reviews SET head_sha='newer'",
    ],
)
def test_claim_that_changes_while_the_gate_runs_writes_no_review(con, repo, monkeypatch, change):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    if "reviews" in change:
        ask(con, wt, session)
    before = [tuple(r) for r in con.execute("SELECT summary FROM reviews")]
    evidence = core._evidence  # pyright: ignore[reportPrivateUsage]

    def gate(*args: Any) -> dict[str, Any]:
        con.execute(change)
        return evidence(*args)

    monkeypatch.setattr(core, "_evidence", gate)

    with pytest.raises(BifrostError) as refused:
        core.request_review(con, wt, "c-1", "late", "ok", now=T0, session=session)

    assert refused.value.code == "CLAIM_CHANGED"
    assert [tuple(r) for r in con.execute("SELECT summary FROM reviews")] == before


# start_phase
@pytest.mark.parametrize("fails", [True, False], ids=["git fails", "git works"])
def test_claim_lost_while_the_worktree_is_prepared(con, repo, monkeypatch, fails):
    phase(con, "a")
    session = connect(con)
    prepare = core._prepare_worktree  # pyright: ignore[reportPrivateUsage]

    def taken(*args: Any) -> Any:
        con.execute("UPDATE phases SET claimed_session='other'")
        if fails:
            raise BifrostError("git broke")
        return prepare(*args)

    monkeypatch.setattr(core, "_prepare_worktree", taken)

    with pytest.raises(BifrostError) as refused:
        start(con, repo, session)

    assert refused.value.code == ("BIFROST_ERROR" if fails else "CLAIM_LOST")
    assert holder(con) == ("c-1", "other")
    assert "phase_started" not in [e["kind"] for e in core.events_since(con)]


def test_failed_start_restores_the_previous_session(con, repo, monkeypatch):
    session, _ = started(con, repo)
    core.agent_disconnect(con, session, T0 + 5)

    def broken(*args: Any) -> Any:
        raise BifrostError("git broke")

    monkeypatch.setattr(core, "_prepare_worktree", broken)
    with pytest.raises(BifrostError):
        start(con, repo, connect(con, now=T0 + 6), now=T0 + 6)

    assert holder(con) == ("c-1", session)


# (h)
def test_older_database_is_migrated_and_migrating_twice_is_harmless(tmp_path):
    path = tmp_path / "old.db"
    core.open_db(path).close()
    old = core.open_db(path)
    old.execute("ALTER TABLE phases DROP COLUMN claimed_session")
    old.execute("ALTER TABLE agents DROP COLUMN pid_start")
    phase(old, "a")
    old.close()

    core.open_db(path).close()
    con = core.open_db(path)

    assert con.execute("SELECT claimed_session FROM phases").fetchone()[0] is None
    assert "pid_start" in {r["name"] for r in con.execute("PRAGMA table_info(agents)")}


def test_state_mirror_leaves_the_session_out(con, repo, tmp_path):
    started(con, repo)
    file = tmp_path / "state.jsonl"
    state_mirror.export_jsonl(con, file)
    assert "claimed_session" not in file.read_text()

    file.write_text(
        file.read_text().replace('"claimed_by"', '"claimed_session": "x", "claimed_by"')
    )
    other = core.open_db(tmp_path / "other.db")
    state_mirror.import_jsonl(other, file)

    assert other.execute("SELECT claimed_session FROM phases").fetchone()[0] is None


# (i)
def wake(con: Any, name: str, session: str, now: float) -> tuple[str, str]:
    return core.agent_wake(con, name, session, pid=os.getpid(), now=now)


def test_open_session_does_not_wake(con):
    session = connect(con)

    assert wake(con, "c-1", session, T0 + 5) == ("c-1", session)


@pytest.mark.parametrize("taken", [False, True], ids=["name free", "name taken"])
def test_session_closed_for_silence_wakes_inside_the_lease(con, repo, taken):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    core.agents_online(con, T0 + 200)
    if taken:
        core.agent_connect_slot(con, "c", pid=os.getpid(), now=T0 + 200)

    name, new = wake(con, "c-1", session, T0 + 250)

    assert new != session
    assert name == ("c-2" if taken else "c-1")
    assert holder(con) == (name, new)
    ask(con, wt, new, agent=name, now=T0 + 250)


def test_wake_keeps_its_name_even_when_a_lower_one_is_free(con):
    session = connect(con, "c-2")
    core.agents_online(con, T0 + 200)

    assert wake(con, "c-2", session, T0 + 300)[0] == "c-2"


def test_session_waking_after_the_lease_gets_nothing_back(con, repo):
    session, _ = started(con, repo)
    core.agents_online(con, T0 + 200)

    _, new = wake(con, "c-1", session, AFTER_LEASE)

    assert holder(con) == ("c-1", session)
    assert status(con, AFTER_LEASE) == "ABANDONED"
    assert new != session


def test_server_wakes_once_and_tools_use_the_new_session(repo, tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    now = time.time()
    old = connect(con, now=now - 200)
    core.agents_online(con, now)
    monkeypatch.setenv("BIFROST_REPO", str(repo))
    monkeypatch.setenv("BIFROST_DB", str(db))
    monkeypatch.setenv("BIFROST_AGENT", "c-1")
    presence = server.Presence("c-1", old, client=None)
    monkeypatch.setattr(server, "_presence", presence)

    def call() -> None:
        own = core.open_db(db)
        presence.beat(own)
        own.close()

    threads = [threading.Thread(target=call) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    opened = con.execute("SELECT session FROM agents WHERE ended_at IS NULL").fetchall()
    assert [r["session"] for r in opened] == [presence.session]
    assert presence.session != old


def test_reassign_to_the_same_name_frees_a_blocked_phase_of_an_ended_session(con, repo):
    session, wt = started(con, repo)
    commit_file(wt, "a.txt")
    ask(con, wt, session)
    decide(con, "blocked")
    with pytest.raises(BifrostError) as same:
        core.reassign(con, "a", "c-1", now=T0)
    assert same.value.code == "PHASE_ALREADY_WITH_AGENT"  # its session is still open
    core.agent_disconnect(con, session, T0 + 5)
    second = connect(con, now=T0 + 6)

    core.reassign(con, "a", "c-1", now=T0 + 6)
    commit_file(wt, "b.txt")
    ask(con, wt, second, now=T0 + 6)

    assert holder(con) == ("c-1", second)


def test_server_binds_its_session_and_frees_the_current_one_on_exit(con, repo, tmp_path):
    db = tmp_path / "s.db"
    own = core.open_db(db)
    phase(own, "a")
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "c-1",
           "BIFROST_HEARTBEAT_S": "0.2"}  # fmt: skip
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bifrost.server"],
        env=env,
        cwd=Path(__file__).resolve().parent.parent,
    )
    held = "SELECT claimed_session, lease_until FROM phases WHERE id='a'"

    async def runbook() -> tuple[str, str]:
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            assert not (await s.call_tool("start_phase", {"phase_id": "a"})).is_error
            first = own.execute(held).fetchone()["claimed_session"]
            # closed behind the server's back, as after a suspension: the next beat wakes it
            own.execute("UPDATE agents SET ended_at=last_seen WHERE session=?", (first,))
            for _ in range(100):
                current = own.execute(held).fetchone()["claimed_session"]
                if current != first:
                    return first, current
                await asyncio.sleep(0.05)
            raise AssertionError("the server never woke")

    first, current = asyncio.run(runbook())

    assert first and current != first
    ended = own.execute("SELECT ended_at FROM agents WHERE session=?", (current,)).fetchone()[0]
    assert ended is not None
    assert own.execute(held).fetchone()["lease_until"] < time.time()
    assert core.phase_status(own, "a") == "ABANDONED"
