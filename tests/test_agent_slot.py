"""Agent family: each concurrent session gets the lowest free number (claude-1, claude-2)."""

import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import core

T0 = 1_000_000.0
RAIZ = Path(__file__).resolve().parent.parent


def pid_dead() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def slot(con, base, now=T0, pid=None):
    return core.agent_connect_slot(con, base, pid=os.getpid() if pid is None else pid, now=now)


def events(con, kind):
    return [e for e in core.events_since(con) if e["kind"] == kind]


def test_agent_family_and_name_without_numeric_suffix():
    assert core.agent_family("claude-1") == "claude"
    assert core.agent_family("gemini-12") == "gemini"
    assert core.agent_family("opencode-1") == "opencode"
    assert core.agent_family("meu-time-3") == "meu-time"


def test_name_without_numeric_suffix_is_not_allocated():
    assert core.agent_family("doctor") is None
    assert core.agent_family("ci") is None
    assert core.agent_family("claude-") is None
    assert core.agent_family("claude-x") is None


def test_first_session_receives_number_1(con):
    name, session = slot(con, "claude")
    assert name == "claude-1"
    assert [a["agent"] for a in core.agents_online(con, T0)] == ["claude-1"]
    assert [e["agent"] for e in events(con, "agent_connected")] == ["claude-1"]
    assert session


def test_concurrent_sessions_receive_consecutive_numbers(con):
    names = [slot(con, "claude")[0] for _ in range(3)]
    assert names == ["claude-1", "claude-2", "claude-3"]


def test_ended_session_frees_its_smaller_number(con):
    slot(con, "claude")  # claude-1 stays open
    _, of_middle = slot(con, "claude")  # claude-2
    slot(con, "claude")  # claude-3 stays open
    core.agent_disconnect(con, of_middle, T0 + 1)
    assert slot(con, "claude", now=T0 + 2)[0] == "claude-2"


def test_session_without_heartbeat_frees_its_slot(con):
    slot(con, "claude", now=T0)  # claude-1, without any heartbeat
    name, _ = slot(con, "claude", now=T0 + core.SESSION_EXPIRED_S + 1)
    assert name == "claude-1"
    assert len(events(con, "agent_lost")) == 1


def test_dead_process_frees_its_slot(con):
    slot(con, "claude", now=T0, pid=pid_dead())  # claude-1, with the process already dead
    name, _ = slot(con, "claude", now=T0 + 1)
    assert name == "claude-1"
    assert len(events(con, "agent_lost")) == 1


def test_different_families_do_not_mix(con):
    assert slot(con, "claude")[0] == "claude-1"
    assert slot(con, "gemini")[0] == "gemini-1"
    assert slot(con, "claude")[0] == "claude-2"
    assert slot(con, "gemini")[0] == "gemini-2"


def test_lost_session_of_other_family_is_not_closed_by_allocation(con):
    slot(con, "claude", now=T0)  # claude-1 without heartbeat for a long time
    slot(con, "gemini", now=T0 + core.SESSION_EXPIRED_S + 1)
    assert events(con, "agent_lost") == []  # only the request's family is swept


def test_concurrent_connections_do_not_receive_same_number(tmp_path):
    db = tmp_path / "estado" / "state.db"
    core.open_db(db).close()
    n = 8
    barrier = threading.Barrier(n, timeout=10)
    names: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def session():
        try:
            c = core.open_db(db)  # each thread with its OWN connection to the same file
            try:
                barrier.wait()
                name, _ = core.agent_connect_slot(c, "claude", pid=os.getpid(), now=T0)
            finally:
                c.close()
            with lock:
                names.append(name)
        except BaseException as e:  # a failing thread must show up in the assertion below
            errors.append(e)

    threads = [threading.Thread(target=session) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(names) == sorted(f"claude-{i}" for i in range(1, n + 1))


def test_server_allocates_number_and_exports_name_of_session(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.agent_connect(con, "claude-1", pid=os.getpid(), now=None)  # another live session
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "claude-1",
           "BIFROST_CLIENT": "teste"}  # fmt: skip
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def runbook():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return (await s.call_tool("whoami", {})).structured_content

    who = asyncio.run(runbook())
    assert who["agent"] == "claude-2"  # whoami uses the allocated name, not the environment value
    assert [a["agent"] for a in core.agents_online(con)] == ["claude-1"]  # the -2 one left on exit
    assert [e["agent"] for e in events(con, "agent_connected")] == ["claude-1", "claude-2"]
