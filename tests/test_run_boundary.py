"""The limits of a run started by the runner: phase, role and run token (`BIFROST_ONLY_PHASE`,
`BIFROST_ROLE`, `BIFROST_RUN_TOKEN`), enforced by the MCP server."""

import json
import os
from pathlib import Path

import pytest

from bifrost import core
from tests.conftest import commit_file, phase
from tests.test_server import data, run_session

MUTATING = ("start_phase", "request_review", "claim_review", "submit_review", "ack")


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "estado" / "state.db"


def run_env(only="a", role="impl", token="tok-1") -> dict[str, str]:
    return {"BIFROST_ONLY_PHASE": only, "BIFROST_ROLE": role, "BIFROST_RUN_TOKEN": token}


def call(repo, db, agent, env, tool, args=None, admin=False) -> tuple[bool, str, object]:
    """(refused, text, structured data) of one tool call in its own server session."""

    async def runbook(s):
        return await s.call_tool(tool, args or {})

    r = run_session(repo, db, agent, runbook, admin=admin, extra_env=env)
    return r.is_error, " ".join(c.text for c in r.content), data(r)


def state(con) -> list[list[tuple]]:
    queries = (
        "SELECT id, started, claimed_by, merged_sha FROM phases ORDER BY id",
        "SELECT id, phase_id, head_sha, verdict, claimed_by, acked FROM reviews ORDER BY id",
    )
    return [[tuple(r) for r in con.execute(q)] for q in queries]


def build(con, repo, verdict: str | None = None, request: bool = True) -> dict[str, dict]:
    """Phases `a` and `b`, both held by g1 with a commit; optionally with a review and a verdict."""
    out: dict[str, dict] = {}
    for name in ("a", "b"):
        phase(con, name, touches=[f"{name}.txt"])
        wt = core.start_phase(con, repo, "g1", name)["worktree"]
        commit_file(Path(wt), f"{name}.txt")
        out[name] = {"worktree": wt}
        if not request:
            continue
        review = core.request_review(con, Path(wt), "g1", "r", "ok")["review"]
        out[name]["review"] = review
        if verdict:
            core.claim_review(con, "c1", review)
            core.submit_review(con, repo, "c1", review, verdict, notes="falta X")
    return out


def scenario(con, repo, tool: str):
    """(agent, role that may call the tool, arguments for the call on a given phase)."""
    if tool == "start_phase":
        for name in ("a", "b"):
            phase(con, name, touches=[f"{name}.txt"])
        return "g1", "impl", lambda p: {"phase_id": p}
    if tool == "request_review":
        built = build(con, repo, request=False)
        return "g1", "impl", lambda p: {"summary": "s", "tests": "t", "cwd": built[p]["worktree"]}
    if tool == "claim_review":
        built = build(con, repo)
        return "c1", "rev", lambda p: {"review_id": built[p]["review"]}
    if tool == "submit_review":
        built = build(con, repo)
        for x in built.values():
            core.claim_review(con, "c1", x["review"])
        args = {"verdict": "blocked", "notes": "falta X"}
        return "c1", "rev", lambda p: {"review_id": built[p]["review"], **args}
    built = build(con, repo, verdict="blocked")
    return "g1", "impl", lambda p: {"review_id": built[p]["review"]}


@pytest.mark.parametrize("tool", MUTATING)
def test_another_phase_is_refused_and_its_own_goes_through(con, repo, db, tool):
    agent, role, args = scenario(con, repo, tool)
    before = state(con)
    refused, text, _ = call(repo, db, agent, run_env("a", role), tool, args("b"))
    assert refused and "[RUN_PHASE_MISMATCH]" in text and state(con) == before
    refused, text, _ = call(repo, db, agent, run_env("a", role), tool, args("a"))
    assert not refused, text


@pytest.mark.parametrize("tool", MUTATING)
def test_the_other_role_is_refused(con, repo, db, tool):
    agent, role, args = scenario(con, repo, tool)
    before = state(con)
    other = {"impl": "rev", "rev": "impl"}[role]
    refused, text, _ = call(repo, db, agent, run_env("a", other), tool, args("a"))
    assert refused and "[RUN_ROLE_MISMATCH]" in text and state(con) == before


@pytest.mark.parametrize("tool", ["claim_review", "submit_review", "ack"])
def test_a_review_that_does_not_exist_is_refused_in_a_run(con, repo, db, tool):
    agent, role, args = scenario(con, repo, tool)
    missing = {**args("a"), "review_id": 99}
    refused, text, _ = call(repo, db, agent, run_env("a", role), tool, missing)
    assert refused and "[RUN_PHASE_MISMATCH]" in text


@pytest.mark.parametrize("tool", MUTATING)
def test_without_the_variables_nothing_changes(con, repo, db, tool):
    agent, _role, args = scenario(con, repo, tool)
    # a client may register `${VAR:-}`: empty is the same as absent
    refused, text, _ = call(repo, db, agent, run_env("", "", ""), tool, args("b"))
    assert not refused, text


@pytest.mark.parametrize(
    "env",
    [
        {"BIFROST_ONLY_PHASE": "a"},
        {"BIFROST_ROLE": "impl"},
        {"BIFROST_RUN_TOKEN": "tok-1"},
        run_env("a", "fix"),
        run_env("a", "IMPL"),
    ],
)
def test_a_half_set_boundary_refuses_every_tool_that_writes(con, repo, db, env):
    async def runbook(s):
        tools = (await s.list_tools()).tools
        writers = [t for t in tools if not (t.annotations and t.annotations.read_only_hint)]
        assert set(MUTATING) | {"upsert_phase", "remember", "journal"} <= {t.name for t in writers}
        out = {}
        for t in writers:
            required = t.input_schema.get("required", [])
            args = {k: _dummy(t.input_schema["properties"][k]) for k in required}
            r = await s.call_tool(t.name, args)
            out[t.name] = " ".join(c.text for c in r.content)
        read = await s.call_tool("status", {})
        return out, read.is_error

    phase(con, "a")
    before = state(con)
    refusals, read_failed = run_session(repo, db, "g1", runbook, admin=True, extra_env=env)
    assert all("[RUN_BOUNDARY_INVALID]" in text for text in refusals.values()), refusals
    assert not read_failed and state(con) == before
    assert "tok-1" not in json.dumps(refusals)


def _dummy(schema: dict) -> object:
    if "enum" in schema:
        return schema["enum"][0]
    return {"integer": 1, "boolean": False, "array": []}.get(schema.get("type", ""), "x")


def test_the_token_is_stored_and_shown_nowhere(con, repo, db, tmp_path):
    log_file = tmp_path / "server.log"
    env = {**run_env(token="segredo-42"), "BIFROST_LOG_FILE": str(log_file), "BIFROST_QUIET": "0"}
    phase(con, "a")

    async def runbook(s):
        outputs = [await s.call_tool(t, {}) for t in ("agents", "whoami", "status", "prime")]
        outputs.append(await s.call_tool("start_phase", {"phase_id": "a"}))
        return " ".join(c.text for r in outputs for c in r.content)

    shown = run_session(repo, db, "g1", runbook, extra_env=env)
    rows = con.execute("SELECT agent, run_token FROM agents").fetchall()
    assert [tuple(r) for r in rows] == [("g1", "segredo-42")]
    events = " ".join(r[0] for r in con.execute("SELECT data FROM events"))
    exported = json.dumps(core.export_jsonl(con))
    logged = log_file.read_text()
    assert "start_phase" in logged
    assert not any("segredo-42" in x for x in (shown, events, exported, logged))


def test_a_numbered_session_records_the_token_too(con, repo, db):
    call(repo, db, "claude-1", run_env(), "whoami")
    assert con.execute("SELECT run_token FROM agents").fetchone()[0] == "tok-1"


def test_a_session_that_wakes_keeps_its_token(con):
    session = core.agent_connect(con, "g1", pid=os.getpid(), run_token="tok-1")
    core.agent_disconnect(con, session)
    _, new = core.agent_wake(con, "g1", session, pid=os.getpid())
    row = con.execute("SELECT run_token FROM agents WHERE session=?", (new,)).fetchone()
    assert new != session and row[0] == "tok-1"


def test_an_older_database_gets_the_column_once(con, db):
    con.execute("ALTER TABLE agents DROP COLUMN run_token")
    for _ in range(2):
        again = core.open_db(db)
        columns = [r["name"] for r in again.execute("PRAGMA table_info(agents)")]
        again.close()
        assert columns.count("run_token") == 1
