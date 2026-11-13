"""The real MCP server: a subprocess over stdio and an MCP client talking to it."""

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import core
from tests.conftest import commit_file

RAIZ = Path(__file__).resolve().parent.parent


def phase(phase_id, **kw):
    return {"id": phase_id, "plan": "t", "phase": phase_id, "slug": phase_id,
            "title": f"Fase {phase_id}", "instructions": "faça", "base_branch": "integ",
            "touches": ["**"], **kw}  # fmt: skip


async def _session(env: dict[str, str], runbook) -> Any:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )
    async with stdio_client(params) as (read_only, write), ClientSession(read_only, write) as s:
        await s.initialize()
        return await runbook(s)


def run_session(repo, db, agent, runbook, admin=False):
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": agent}
    if admin:
        env["BIFROST_ADMIN"] = "1"
    return asyncio.run(_session(env, runbook))


def data(result) -> Any:
    return result.structured_content


def test_tools_exposed_and_user_ok_is_not_a_parameter(repo, tmp_path):
    async def runbook(s):
        return (await s.list_tools()).tools

    tools = {t.name: t for t in run_session(repo, tmp_path / "s.db", "g1", runbook)}
    assert set(tools) == {
        "ready_work", "start_phase", "request_review", "list_pending", "claim_review",
        "submit_review", "inbox", "ack", "status", "agents", "remember", "prime",
        "whoami", "wait_for",
    }  # fmt: skip
    assert "user_ok" not in tools["submit_review"].input_schema["properties"]
    assert "upsert_phase" not in tools  # admin: only with BIFROST_ADMIN=1


def test_upsert_phase_only_exists_for_admin(repo, tmp_path):
    async def runbook(s):
        return {t.name for t in (await s.list_tools()).tools}

    assert "upsert_phase" in run_session(repo, tmp_path / "s.db", "c1", runbook, admin=True)


def test_full_flow_over_protocol(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a", lane="A", touches=["a.txt"]), phase("b", blocked_by=["a"])])
    con.close()

    async def implementar(s):
        queue = data(await s.call_tool("ready_work", {}))["queue"]
        assert [x["phase"] for x in queue] == ["a"]
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        assert ini["env"]["S3_PREFIXO_CHAVES"] == "dev-g1" and ini["touches"] == ["a.txt"]
        commit_file(Path(ini["worktree"]), "a.txt")
        request = data(
            await s.call_tool(
                "request_review",
                {"summary": "fiz a", "tests": "pytest: ok", "cwd": ini["worktree"]},
            )
        )
        return request["review"]

    review = run_session(repo, db, "g1", implementar)

    async def revisar(s):
        pending_blockers = data(await s.call_tool("list_pending", {}))["reviews"]
        assert [p["review"] for p in pending_blockers] == [review]
        await s.call_tool("claim_review", {"review_id": review})
        return await s.call_tool(
            "submit_review",
            {"review_id": review, "verdict": "blocked", "notes": "falta decidir X"},
        )

    assert data(run_session(repo, db, "c1", revisar))["verdict"] == "blocked"

    async def read(s):
        msgs = data(await s.call_tool("inbox", {}))["messages"]
        await s.call_tool("ack", {"review_id": review})
        after = data(await s.call_tool("inbox", {}))["messages"]
        return msgs, after

    msgs, after = run_session(repo, db, "g1", read)
    assert msgs[0]["verdict"] == "blocked" and after == []


def test_core_lock_reaches_client_as_readable_error(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a")])
    con.close()

    async def runbook(s):
        return await s.call_tool("request_review", {"summary": "x", "tests": "y", "cwd": str(repo)})

    r = run_session(repo, db, "g1", runbook)
    assert r.is_error is True
    assert "protected or integration" in r.content[0].text


def test_missing_configuration_error_says_what_to_define(repo, tmp_path):
    async def runbook(s):
        return await s.call_tool("status", {})

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env={"BIFROST_DB": "x"}, cwd=RAIZ
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await runbook(s)

    res = asyncio.run(run())
    assert res.is_error is True and "BIFROST_REPO and BIFROST_AGENT" in res.content[0].text


@pytest.mark.parametrize("field_name", ["BIFROST_REPO", "BIFROST_AGENT"])
def test_server_requires_each_bifrost_env_var(field_name, repo, tmp_path):
    async def runbook(s):
        return await s.call_tool("status", {})

    env = {"BIFROST_REPO": str(repo), "BIFROST_AGENT": "g1", "BIFROST_DB": str(tmp_path / "s.db")}
    del env[field_name]
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await runbook(s)

    assert asyncio.run(run()).is_error is True


def test_whoami_says_who_am_i_and_exposes_tools(repo, tmp_path):
    async def runbook(s):
        return await s.call_tool("whoami", {})

    d = data(run_session(repo, tmp_path / "s.db", "g7", runbook))
    assert d["agent"] == "g7" and d["repo"] == str(repo)
    assert {"ready_work", "whoami", "wait_for"} <= set(d["tools"])
    assert isinstance(d["code_changed"], bool) and d["version"]


def test_wait_without_news_returns_fake_found_and_refuses_invalid_type(repo, tmp_path):
    async def runbook(s):
        ok = await s.call_tool("wait_for", {"what": "inbox", "timeout_s": 1})
        bad = await s.call_tool("wait_for", {"what": "xyz"})
        return ok, " ".join(getattr(c, "text", "") for c in bad.content)

    ok, error = run_session(repo, tmp_path / "s.db", "g7", runbook)
    assert data(ok) == {"found": False, "data": []}
    assert "must be 'inbox'" in error
