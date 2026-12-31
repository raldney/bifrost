"""MCP contract of the server seen by a real client (stdio): annotations, enums in the schema,
stable error codes, prompt and resources. Only additions: what already existed stays the same."""

import json
import re
from pathlib import Path

import pytest

from bifrost import core
from bifrost.errors import BifrostError
from tests.conftest import commit_file
from tests.test_server import _session, run_session
from tests.test_server import phase as phase_dict

# (readOnly, destructive, idempotent, openWorld) per tool. destructive is only set when the
# tool is not read-only (in the spec the hint does not apply to readOnly).
ESPERADO = {
    "status": (True, None, None, False),
    "agents": (True, None, None, False),
    "list_pending": (True, None, None, False),
    "review_history": (True, None, None, False),
    "review_search": (True, None, None, False),
    "whoami": (True, None, None, False),
    "wait_for": (True, None, None, False),
    "ready_work": (False, False, False, False),  # its news are told once: not repeatable
    "inbox": (False, False, True, False),
    "prime": (False, False, True, False),
    "ack": (False, False, True, False),
    "remember": (False, False, True, False),
    "claim_review": (False, False, False, False),
    "request_review": (False, False, False, False),
    "start_phase": (False, False, False, True),
    "submit_review": (False, False, False, True),
    "upsert_phase": (False, True, True, False),
    "journal": (False, False, False, False),
    "recall": (True, None, None, False),
    "propose_phase": (False, False, False, False),
    "request_scope": (False, False, False, False),
    "my_requests": (True, None, None, False),
    "ask_owner": (False, False, False, False),
    "submit_plan": (False, False, False, False),
    "plans_status": (True, None, None, False),
    "review_plan": (False, False, False, False),
}


def _tools(repo, tmp_path):
    async def runbook(s):
        return {t.name: t for t in (await s.list_tools()).tools}

    return run_session(repo, tmp_path / "s.db", "g1", runbook, admin=True)


def test_every_tool_declares_annotations(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    assert set(tools) == set(ESPERADO)
    obtained = {}
    for name, t in tools.items():
        a = t.annotations
        assert a is not None, name
        obtained[name] = (
            a.read_only_hint,
            a.destructive_hint,
            a.idempotent_hint,
            a.open_world_hint,
        )
    assert obtained == ESPERADO


def test_schema_declares_closed_values(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    verdict = tools["submit_review"].input_schema["properties"]["verdict"]
    assert verdict["enum"] == ["approved", "blocked", "changes_requested", "merged"]
    assert tools["wait_for"].input_schema["properties"]["what"]["enum"] == [
        "queue", "inbox", "reviews",
    ]  # fmt: skip
    kinds = ["decision", "pitfall", "meeting", "note"]
    assert tools["journal"].input_schema["properties"]["kind"]["enum"] == kinds
    recall_kind = tools["recall"].input_schema["properties"]["kind"]
    assert [x["enum"] for x in recall_kind["anyOf"] if "enum" in x] == [kinds]
    item = tools["submit_review"].input_schema["properties"]["findings"]["anyOf"][0]["items"]
    assert item["properties"]["severity"]["enum"] == ["BLOCKER", "MAJOR", "MINOR"]


def test_value_outside_enum_is_rejected_with_core_message(repo, tmp_path):
    async def runbook(s):
        v = await s.call_tool("submit_review", {"review_id": 1, "verdict": "talvez"})
        w = await s.call_tool("wait_for", {"what": "nada"})
        return v, w

    v, w = run_session(repo, tmp_path / "s.db", "g1", runbook)
    assert v.is_error and "invalid verdict 'talvez'" in v.content[0].text
    assert w.is_error and "what must be 'inbox', 'queue' or 'reviews'" in w.content[0].text


# ── stable error codes ──────────────────────────────────────────────────────────────


def test_bifrost_error_code_and_message_match_core():
    assert str(BifrostError("x")) == "x" and BifrostError("x").code == "BIFROST_ERROR"
    e = BifrostError("y", code="PHASE_BLOCKED")
    assert str(e) == "y" and e.code == "PHASE_BLOCKED"


def _db(repo, tmp_path, *phases):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, list(phases))
    con.close()
    return db


def _config(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


def _call(repo, db, agent, tool, args):
    async def runbook(s):
        return await s.call_tool(tool, args)

    return run_session(repo, db, agent, runbook)


def _refused(res, code, snippet):
    text = res.content[0].text
    assert res.is_error is True
    # the SDK prepends "Error executing tool <name>: " to any ToolError; the code comes right after
    assert re.match(rf"Error executing tool \w+: \[{code}\] ", text), text
    assert snippet in text.split("] ", 1)[1], text


def _start_and_commit(repo, db, agent, phase_id, file):
    async def runbook(s):
        ini = (await s.call_tool("start_phase", {"phase_id": phase_id})).structured_content
        commit_file(Path(ini["worktree"]), file)
        return ini["worktree"]

    return run_session(repo, db, agent, runbook)


def _start_commit_and_review(repo, db, agent, phase_id, file):
    """All in one server session: the claim does not outlive the server that took it."""

    async def runbook(s):
        ini = (await s.call_tool("start_phase", {"phase_id": phase_id})).structured_content
        commit_file(Path(ini["worktree"]), file)
        args = {"summary": "s", "tests": "t", "cwd": ini["worktree"]}
        return await s.call_tool("request_review", args)

    return run_session(repo, db, agent, runbook)


def test_code_phase_not_found(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))
    r = _call(repo, db, "g1", "start_phase", {"phase_id": "zzz"})
    _refused(r, "PHASE_NOT_FOUND", "phase 'zzz' does not exist")


def test_code_phase_blocked(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"), phase_dict("b", blocked_by=["a"]))
    r = _call(repo, db, "g1", "start_phase", {"phase_id": "b"})
    _refused(r, "PHASE_BLOCKED", "is not unblocked: waits for a")


def test_code_agent_limit_reached(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=["a/**"]), phase_dict("b", touches=["b/**"]))
    _config(repo, "max_agents = 1\n")
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "g2"}

    async def while_g1_is_up(s):
        await s.call_tool("start_phase", {"phase_id": "a"})

        async def start_b(other):
            return await other.call_tool("start_phase", {"phase_id": "b"})

        return await _session(env, start_b)

    r = run_session(repo, db, "g1", while_g1_is_up)
    _refused(r, "AGENT_LIMIT", "limit of 1 agents")


def test_code_phase_reserved_by_other_agent(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=["a.txt"]))
    wt = _start_and_commit(repo, db, "g1", "a", "a.txt")
    r = _call(repo, db, "g2", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _refused(r, "PHASE_RESERVED_BY_OTHER_AGENT", "is reserved for g1, not for g2")


def test_code_scope_violated(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=["a.txt"]))
    r = _start_commit_and_review(repo, db, "g1", "a", "fora.txt")
    _refused(r, "SCOPE_VIOLATION", "files outside the phase's scope (touches): fora.txt")


def test_code_empty_touches(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=[]))
    r = _start_commit_and_review(repo, db, "g1", "a", "x.txt")
    _refused(r, "TOUCHES_EMPTY", "does not declare `touches`")


@pytest.fixture
def review_pending(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=["a.txt"]))
    r = _start_commit_and_review(repo, db, "g1", "a", "a.txt")
    return db, r.structured_content["review"]


def test_code_reviewer_is_author(repo, tmp_path, review_pending):
    db, rid = review_pending
    r = _call(repo, db, "g1", "claim_review", {"review_id": rid})
    _refused(r, "REVIEWER_IS_AUTHOR", "the reviewer cannot be the phase's author")


def test_code_review_not_claimed(repo, tmp_path, review_pending):
    db, rid = review_pending
    r = _call(
        repo, db, "c1", "submit_review", {"review_id": rid, "verdict": "blocked", "notes": "n"}
    )
    _refused(r, "REVIEW_NOT_CLAIMED", f"review {rid} is not claimed by c1")


def test_code_invalid_verdict_and_missing_review(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))
    v = _call(repo, db, "c1", "submit_review", {"review_id": 1, "verdict": "talvez"})
    _refused(v, "VERDICT_INVALID", "invalid verdict 'talvez'")
    n = _call(repo, db, "c1", "claim_review", {"review_id": 99})
    _refused(n, "REVIEW_NOT_FOUND", "review 99 does not exist")


def test_code_ack_without_verdict(repo, tmp_path, review_pending):
    db, rid = review_pending
    r = _call(repo, db, "g1", "ack", {"review_id": rid})
    _refused(r, "NO_VERDICT_TO_ACK", "there is no verdict")


def test_code_config_invalid(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))
    _config(repo, "max_agents = 0\n")
    r = _call(repo, db, "g1", "ready_work", {})
    _refused(r, "CONFIG_INVALID", "max_agents")


def test_code_wait_for_invalid_parameter(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))
    r = _call(repo, db, "g1", "wait_for", {"what": "nada"})
    _refused(r, "PARAMETER_INVALID", "what must be 'inbox', 'queue' or 'reviews'")


def test_code_environment_missing_repo_and_agent(tmp_path):
    import asyncio
    import sys

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from tests.test_server import RAIZ

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env={"BIFROST_DB": "x"}, cwd=RAIZ
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool("status", {})

    _refused(asyncio.run(run()), "ENVIRONMENT_NOT_CONFIGURED", "BIFROST_REPO and BIFROST_AGENT")


# ── read-only prompt and resources ────────────────────────────────────────────────────


def test_prime_prompt_has_same_text_as_tool(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))

    async def runbook(s):
        prompts = (await s.list_prompts()).prompts
        p = await s.get_prompt("prime")
        tool = (await s.call_tool("prime", {})).structured_content["result"]
        return prompts, p, tool

    prompts, p, tool = run_session(repo, db, "g1", runbook)
    assert [x.name for x in prompts] == ["prime"]
    assert p.messages[0].content.text == tool
    assert "# Project memory" in tool


def test_status_queue_and_card_resources(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a", touches=["a.txt"]), phase_dict("b", blocked_by=["a"]))

    async def runbook(s):
        uris = {str(r.uri) for r in (await s.list_resources()).resources}
        modelos = {t.uri_template for t in (await s.list_resource_templates()).resource_templates}
        read = {
            u: json.loads((await s.read_resource(u)).contents[0].text)
            for u in ("bifrost://status", "bifrost://queue", "bifrost://phase/b")
        }
        return uris, modelos, read

    uris, modelos, read = run_session(repo, db, "g1", runbook)
    assert uris == {"bifrost://status", "bifrost://queue"} and modelos == {
        "bifrost://phase/{phase_id}"
    }
    assert read["bifrost://status"]["merged"] == "0/2"
    assert [x["phase"] for x in read["bifrost://queue"]["queue"]] == ["a"]
    b = read["bifrost://phase/b"]
    assert b["status"] == "OPEN" and b["blocked_by"] == ["a"] and b["instructions"] == "faça"


def test_phase_resource_missing_is_refused_without_saving(repo, tmp_path):
    db = _db(repo, tmp_path, phase_dict("a"))

    async def runbook(s):
        try:
            await s.read_resource("bifrost://phase/zzz")
        except Exception as e:
            error = str(e)
        else:
            error = ""
        start = (await s.call_tool("ready_work", {})).structured_content["queue"]
        return error, start

    error, queue = run_session(repo, db, "g1", runbook)
    assert "phase 'zzz' does not exist" in error and [x["phase"] for x in queue] == ["a"]


# ── outputSchema on tools with a stable return ───────────────────────────────────────

SAIDAS = {
    "ack": {"review", "confirmed"},
    "claim_review": {"review", "claimed_by"},
    "remember": {"id"},
    "inbox": {"messages"},
    "agents": {"online"},
    "list_pending": {"reviews"},
    "wait_for": {"found", "data"},
    "status": {"merged", "phases"},
    "journal": {"id", "path", "committed", "commit_warning"},
    "recall": {"hits", "note", "untrusted", "security_notice", "cross_project"},
}


def test_tools_return_stable_output_schema(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    for name, keys in SAIDAS.items():
        schema = tools[name].output_schema
        assert schema is not None and set(schema["properties"]) == keys, name
        assert set(schema["required"]) == keys, name
    # variable-shape ones keep the generic schema (open object)
    assert "properties" not in tools["ready_work"].output_schema


def test_outdated_server_warning_key_is_returned(repo, tmp_path, monkeypatch):
    import asyncio

    from bifrost import server

    db = _db(repo, tmp_path, phase_dict("a"))
    monkeypatch.setenv("BIFROST_REPO", str(repo))
    monkeypatch.setenv("BIFROST_DB", str(db))
    monkeypatch.setenv("BIFROST_AGENT", "g1")
    monkeypatch.setattr(server, "_code_changed", lambda: True)
    r = asyncio.run(server.create_server().call_tool("status", {}))
    assert r.structured_content is not None
    assert "restart the client session" in r.structured_content["warning"]
    assert r.structured_content["merged"] == "0/1"


# ── brain-3: journal / recall contract ───────────────────────────────────────────────


def test_journal_and_recall_input_schemas_are_exact(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    journal = tools["journal"].input_schema
    assert list(journal["properties"]) == ["kind", "title", "body", "tags", "supersedes"]
    assert journal["required"] == ["kind", "title", "body"]
    recall = tools["recall"].input_schema
    assert list(recall["properties"]) == [
        "query", "kind", "all_projects", "note_id", "limit",
        "tag", "since", "until", "status", "offset",
    ]  # fmt: skip
    assert recall.get("required", []) == []
    assert recall["properties"]["all_projects"]["default"] is False
    assert recall["properties"]["limit"]["default"] == 5
    assert recall["properties"]["status"]["default"] == "active"
    assert recall["properties"]["offset"]["default"] == 0


@pytest.fixture
def vault(tmp_path):
    from bifrost import brain

    path = tmp_path / "vault"
    brain.init_vault(path)  # writes [brain].vault_path in the isolated user config
    return path


def test_code_brain_not_configured(repo, tmp_path):
    r = _call(repo, tmp_path / "s.db", "g1", "journal", {"kind": "note", "title": "t", "body": "b"})
    _refused(r, "BRAIN_NOT_CONFIGURED", "vault_path")


def test_code_brain_invalid_kind(repo, tmp_path, vault):
    r = _call(
        repo, tmp_path / "s.db", "g1", "journal", {"kind": "gossip", "title": "t", "body": "b"}
    )
    _refused(r, "BRAIN_INVALID_KIND", "kind must be one of")


def test_code_brain_secret_detected_never_echoes_the_secret(repo, tmp_path, vault):
    args = {"kind": "note", "title": "t", "body": "key AKIAABCDEFGHIJKLMNOP"}
    r = _call(repo, tmp_path / "s.db", "g1", "journal", args)
    _refused(r, "BRAIN_SECRET_DETECTED", "")
    assert "AKIAABCDEFGHIJKLMNOP" not in r.content[0].text


def test_code_brain_cross_project_disabled_and_note_not_found(repo, tmp_path, vault):
    db = tmp_path / "s.db"
    r = _call(repo, db, "g1", "recall", {"all_projects": True})
    _refused(r, "BRAIN_CROSS_PROJECT_DISABLED", "disabled")
    r = _call(repo, db, "g1", "recall", {"note_id": "deadbeef"})
    _refused(r, "BRAIN_NOTE_NOT_FOUND", "not found")
