"""Agent presence (connected, heartbeat, lost session) and the event log."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import cli, core
from tests.conftest import commit_file, phase

T0 = 1_000_000.0
RAIZ = Path(__file__).resolve().parent.parent


def pid_dead() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_connected_agent_appears_online_and_vanishes_on_disconnect(con):
    s = core.agent_connect(con, "gemini-1", pid=os.getpid(), cwd="/x", client="gemini-cli", now=T0)
    on = core.agents_online(con, T0 + 5)
    assert [(a["agent"], a["client"], a["last_seen_ago_s"]) for a in on] == [
        ("gemini-1", "gemini-cli", 5)
    ]
    core.agent_disconnect(con, s, T0 + 10)
    assert core.agents_online(con, T0 + 11) == []
    assert [e["kind"] for e in core.events_since(con)] == ["agent_connected", "agent_disconnected"]


def test_heartbeat_keeps_session_alive(con):
    s = core.agent_connect(con, "claude-1", pid=os.getpid(), now=T0)
    core.agent_heartbeat(con, s, T0 + 80)
    assert [a["agent"] for a in core.agents_online(con, T0 + 120)] == [
        "claude-1"
    ]  # 40 s after the signal


def test_session_without_signal_is_lost_and_emits_event(con):
    core.agent_connect(con, "gemini-1", pid=os.getpid(), now=T0)
    assert core.agents_online(con, T0 + core.SESSION_EXPIRED_S + 1) == []
    perdidos = [e for e in core.events_since(con) if e["kind"] == "agent_lost"]
    assert [e["agent"] for e in perdidos] == ["gemini-1"]
    assert core.agents_online(con, T0 + 500) == []  # does not generate the event again
    assert len([e for e in core.events_since(con) if e["kind"] == "agent_lost"]) == 1


def test_dead_process_is_lost_even_with_recent_signal(con):
    core.agent_connect(con, "gemini-1", pid=pid_dead(), now=T0)
    assert core.agents_online(con, T0 + 1) == []
    assert any(e["kind"] == "agent_lost" for e in core.events_since(con))


def test_tool_call_counts_as_signal_of_life(con):
    s = core.agent_connect(con, "g1", pid=os.getpid(), now=T0)
    core.agent_touch(con, s, T0 + 85)
    assert [a["agent"] for a in core.agents_online(con, T0 + 120)] == ["g1"]


def test_two_agents_and_several_sessions_of_same_agent(con):
    core.agent_connect(con, "g1", pid=os.getpid(), now=T0)
    core.agent_connect(con, "g1", pid=os.getpid(), now=T0)
    core.agent_connect(con, "c1", pid=os.getpid(), now=T0)
    assert sorted(a["agent"] for a in core.agents_online(con, T0 + 1)) == ["c1", "g1", "g1"]


def test_review_flow_events_stay_registered(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=T0)
    assert [(e["kind"], e["agent"]) for e in core.events_since(con)] == [
        ("phase_started", "g1"), ("review_requested", "g1"),
        ("review_claimed", "c1"), ("review_decided", "c1"),
    ]  # fmt: skip
    assert core.events_since(con, after_id=2)[0]["kind"] == "review_claimed"


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


def test_cli_agents_and_watch_with_notification(repo, tmp_path, capsys, monkeypatch):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.agent_connect(con, "gemini-1", pid=os.getpid(), now=time.time())
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "agents"]) == 0
    assert "gemini-1" in capsys.readouterr().out

    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "_notify", lambda t, x: warnings.append((t, x)))
    assert cli.main([*base, "watch", "--since", "0", "--once", "--notify"]) == 0
    assert "gemini-1 connected" in capsys.readouterr().out
    assert warnings == [("bifrost", "gemini-1 connected")]


def test_cli_watch_without_since_shows_only_new_events(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.agent_connect(con, "velho", pid=os.getpid())
    con.close()
    assert cli.main(["--repo", str(repo), "--db", str(db), "watch", "--once"]) == 0
    assert capsys.readouterr().out == ""


# ── real server: presence through the lifecycle ────────────────────────────────────────


def test_server_registers_session_on_start_and_ends_it_on_exit(repo, tmp_path):
    db = tmp_path / "s.db"
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "gemini-1",
           "BIFROST_CLIENT": "teste", "BIFROST_HEARTBEAT_S": "0.2"}  # fmt: skip
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def runbook():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await asyncio.sleep(0.8)  # no tool called: only the heartbeat could have changed it
            c = core.open_db(db)
            signal = c.execute("SELECT started_at, last_seen FROM agents").fetchone()
            c.close()
            res = await s.call_tool("agents", {})
            return res.structured_content["online"], signal["last_seen"] - signal["started_at"]

    online, folga = asyncio.run(runbook())
    assert folga >= 0.5  # the heartbeat ran on its own, without a tool call
    assert [(a["agent"], a["client"]) for a in online] == [("gemini-1", "teste")]
    con = core.open_db(db)
    events = [e["kind"] for e in core.events_since(con)]
    assert events[0] == "agent_connected" and events[-1] == "agent_disconnected"
    assert core.agents_online(con) == []  # the session ended on exit, without waiting to expire


def test_one_server_tool_call_renews_signal_of_life(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    old = core.agent_connect(con, "gemini", pid=os.getpid(), now=time.time() - 60)
    con.close()
    env = {
        "BIFROST_REPO": str(repo),
        "BIFROST_DB": str(db),
        "BIFROST_AGENT": "gemini",  # no numeric suffix: not a family, does not get a number
        "BIFROST_BATIMENTO_S": "600",
    }  # heartbeat out of the way: only the call can renew
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def runbook():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await s.call_tool("status", {})

    asyncio.run(runbook())
    con = core.open_db(db)
    # the call renews the server's own session; another one of the same name is not touched
    rows = dict(con.execute("SELECT session = ?, last_seen - started_at FROM agents", (old,)))
    assert rows[1] == 0
    assert rows[0] > 0


def test_launcher_preserves_client_work_directory(repo, tmp_path):
    """The `cwd` default in `request_review` is the server's: the launcher cannot change it."""
    work = tmp_path / "onde-o-cliente-esta"
    work.mkdir()
    db = tmp_path / "s.db"
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "gemini-1",
           "PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}  # fmt: skip
    params = StdioServerParameters(command=str(RAIZ / "bin" / "bifrost-server"), env=env, cwd=work)

    async def runbook():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return (await s.call_tool("agents", {})).structured_content["online"]

    online = asyncio.run(runbook())
    assert [a["cwd"] for a in online] == [str(work.resolve())]


# ── bifrost wait: wake whoever waits, without renewing anyone's lease ─────────────────────────


def _db_with_review(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    return db, con, r


def test_wait_reviews_returns_at_once_if_review_pending(repo, tmp_path, capsys):
    db, con, r = _db_with_review(repo, tmp_path)
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--reviews", "--timeout", "5", "--interval", "0.1"]) == 0
    output = capsys.readouterr().out
    assert '"pending_reviews"' in output and f'"review": {r["review"]}' in output


def test_wait_with_nothing_times_out_with_exit_2(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    core.open_db(db).close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--reviews", "--timeout", "0.3", "--interval", "0.1"]) == 2
    assert "timed out" in capsys.readouterr().err


def test_wait_requires_saying_what_to_wait_for(repo, tmp_path, capsys):
    assert cli.main(["--repo", str(repo), "--db", str(tmp_path / "s.db"), "wait"]) == 1
    assert "say what to wait for" in capsys.readouterr().err


def test_wait_wakes_when_review_arrives_during_wait(repo, tmp_path, capsys):
    import threading

    db, con, r = _db_with_review(repo, tmp_path)
    con.execute("UPDATE reviews SET status='CLAIMED', claimed_by='c1', claim_until=? WHERE id=?",
                (time.time() + 9999, r["review"]))  # fmt: skip
    base = ["--repo", str(repo), "--db", str(db)]

    def release():
        time.sleep(0.4)
        c2 = core.open_db(db)  # SQLite does not accept the connection from another thread
        c2.execute(
            "UPDATE reviews SET status='PENDING', claimed_by=NULL WHERE id=?", (r["review"],)
        )
        c2.close()

    thread = threading.Thread(target=release)
    thread.start()
    start = time.time()
    assert cli.main([*base, "wait", "--reviews", "--timeout", "10", "--interval", "0.1"]) == 0
    thread.join()
    assert 0.3 < time.time() - start < 5  # waited for the release and woke right after
    con.close()


def test_wait_inbox_verdict_does_not_renew_agent_lease(repo, tmp_path, capsys):
    # REAL time: with a fake clock the lease is born expired and the renewal cannot be seen
    ag = time.time() - 120
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=ag)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=ag)
    core.claim_review(con, "c1", r["review"], ag)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=ag)
    before = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    assert before > time.time()  # the lease is still valid, so an improper renewal would show up
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--inbox", "g1", "--timeout", "5", "--interval", "0.1"]) == 0
    assert '"blocked"' in capsys.readouterr().out
    con = core.open_db(db)
    after = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    assert after == before  # waiting from outside does not keep another agent's phase alive


def test_wait_ready_wakes_on_new_work_without_renewing_lease(repo, tmp_path, capsys):
    import threading

    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a", lane="A")
    phase(con, "b", blocked_by=["a"], lane="B")
    ag = time.time() - 120
    core.start_phase(con, repo, "g1", "a", now=ag)  # `a` active; `b` waits
    before = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    base = ["--repo", str(repo), "--db", str(db)]

    def release():
        time.sleep(0.4)
        c2 = core.open_db(db)  # the dependency is merged: phase `b` becomes ready
        c2.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
        c2.close()

    thread = threading.Thread(target=release)
    thread.start()
    start = time.time()
    assert cli.main([*base, "wait", "--ready", "g1", "--timeout", "10", "--interval", "0.1"]) == 0
    thread.join()
    assert 0.3 < time.time() - start < 5
    assert '"phase": "b"' in capsys.readouterr().out
    assert con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0] == before
    con.close()


def test_wait_ready_without_work_times_out(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    core.open_db(db).close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--ready", "g1", "--timeout", "0.3", "--interval", "0.1"]) == 2


def test_heartbeat_keeps_lease_of_live_agent_without_tool_call(con, repo):
    phase(con, "a")
    s = core.agent_connect(con, "g1", pid=os.getpid(), now=T0)
    core.start_phase(con, repo, "g1", "a", now=T0, session=s)
    after = T0 + core.PHASE_LEASE_S + 600  # longer than the lease, without any tool call
    assert core.phase_status(con, "a", after) == "ABANDONED"
    for beat in range(int(T0), int(after) + 1, 60):
        core.agent_heartbeat(con, s, beat)
    assert core.phase_status(con, "a", after + 60) == "IN_PROGRESS"


def test_without_heartbeat_lease_expires_and_other_agent_heartbeat_does_not_renew(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    other = core.agent_connect(con, "g2", pid=os.getpid(), now=T0)
    after = T0 + core.PHASE_LEASE_S + 600
    core.agent_heartbeat(con, other, after)  # g2 is alive, but the phase is g1's
    assert core.phase_status(con, "a", after + 60) == "ABANDONED"


def test_heartbeat_of_ended_session_renews_nothing(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    s = core.agent_connect(con, "g1", pid=os.getpid(), now=T0)
    core.agent_disconnect(con, s, T0 + 5)
    after = T0 + core.PHASE_LEASE_S + 600
    core.agent_heartbeat(con, s, after)
    assert core.phase_status(con, "a", after + 60) == "ABANDONED"


def test_watch_prints_one_line_per_event_as_time_agent_verb(repo, tmp_path, capsys):
    """A monitor filters these lines: the format `HH:MM:SS  <agent> <verb> ...` is a contract."""
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core._event(con, "agent_connected", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "agent_disconnected", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "agent_lost", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "phase_started", "g1", "a")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "review_requested", "g1", "a")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "review_claimed", "c1", "a")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "review_decided", "c1", "a", verdict="approved")  # pyright: ignore[reportPrivateUsage]
    core._event(con, "merge_confirmed", "dono", "a", review=3, tty=True)  # pyright: ignore[reportPrivateUsage]
    con.close()
    assert cli.main(["--repo", str(repo), "--db", str(db), "watch", "--since", "0", "--once"]) == 0
    lines = [ln.split("  ", 1)[1] for ln in capsys.readouterr().out.splitlines()]
    assert lines == [
        "g1 connected",
        "g1 disconnected",
        "g1 lost session",
        "g1 started a",
        "g1 requested review of a",
        "c1 claimed review of a",
        "c1 decided a: approved",
        "dono owner confirmed merge of a",
    ]


def test_wait_reviews_for_an_agent_skips_what_it_cannot_claim(repo, tmp_path, capsys):
    """The author waiting on its inbox and on reviews is not woken by its own review."""
    db, con, r = _db_with_review(repo, tmp_path)
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    quick = ["--timeout", "0.3", "--interval", "0.1"]
    assert cli.main([*base, "wait", "--reviews", "g1", *quick]) == 2
    assert cli.main([*base, "wait", "--reviews", "--inbox", "g1", *quick]) == 2
    capsys.readouterr()
    assert cli.main([*base, "wait", "--reviews", "c1", *quick]) == 0
    assert f'"review": {r["review"]}' in capsys.readouterr().out
    con = core.open_db(db)
    con.execute("UPDATE phases SET review_mode='human'")
    con.close()
    assert cli.main([*base, "wait", "--reviews", "c1", *quick]) == 2
    assert cli.main([*base, "wait", "--reviews", "owner", *quick]) == 0
