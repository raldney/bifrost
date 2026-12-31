"""The REPO config reaches the MCP tools (server.py wiring), and an invalid config only breaks
whoever uses it."""

from pathlib import Path

import pytest

from bifrost import cli, core
from tests.conftest import commit_file, phase
from tests.test_server import _session, data, run_session
from tests.test_server import phase as phase_dict


def _config(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


def _seed(repo, tmp_path, *phases):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, list(phases))
    con.close()
    return db


def test_mcp_ready_work_respects_repo_agent_limit(repo, tmp_path):
    db = _seed(repo, tmp_path, phase_dict("a"), phase_dict("b"))

    async def queue(s):
        return [x["phase"] for x in data(await s.call_tool("ready_work", {}))["queue"]]

    assert run_session(repo, db, "g1", queue) == ["a", "b"]
    _config(repo, "max_agents = 1\n")
    assert run_session(repo, db, "g1", queue) == ["a"]


def test_mcp_start_phase_respects_repo_agent_limit(repo, tmp_path):
    db = _seed(repo, tmp_path, phase_dict("a", touches=["a/**"]), phase_dict("b", touches=["b/**"]))
    _config(repo, "max_agents = 1\n")

    async def start(phase_id):
        async def runbook(s):
            return await s.call_tool("start_phase", {"phase_id": phase_id})

        return runbook

    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "g2"}

    async def while_g1_is_up(s):
        first = await asyncio_run(start, "a")(s)
        return first, await _session(env, asyncio_run(start, "b"))

    first, blocked = run_session(repo, db, "g1", while_g1_is_up)
    assert first.is_error is False
    assert blocked.is_error is True and "limit of 1 agents" in blocked.content[0].text


def asyncio_run(fabrica, phase_id):
    async def runbook(s):
        return await (await fabrica(phase_id))(s)

    return runbook


@pytest.mark.parametrize(
    ("toml", "expected"), [('critical_paths = ["a.txt"]\n', "critical"), ("", "normal")]
)
def test_mcp_request_review_marks_critical_by_repo_config(repo, tmp_path, toml, expected):
    db = _seed(repo, tmp_path, phase_dict("a"))
    if toml:
        _config(repo, toml)

    async def runbook(s):
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        commit_file(Path(ini["worktree"]), "a.txt")
        args = {"summary": "s", "tests": "t", "cwd": ini["worktree"]}
        return data(await s.call_tool("request_review", args))

    assert run_session(repo, db, "g1", runbook)["criticality"] == expected


def test_mcp_wait_for_queue_respects_repo_agent_limit(repo, tmp_path):
    db = _seed(repo, tmp_path, phase_dict("a"), phase_dict("b"))
    _config(repo, "max_agents = 1\n")

    async def runbook(s):
        return data(await s.call_tool("wait_for", {"what": "queue", "timeout_s": 1}))["data"]

    assert [x["phase"] for x in run_session(repo, db, "g1", runbook)] == ["a"]


def test_mcp_invalid_config_is_clear_error_in_tools_that_use_it(repo, tmp_path):
    db = _seed(repo, tmp_path, phase_dict("a"))
    _config(repo, "max_agents = 0\n")

    async def runbook(s):
        return await s.call_tool("ready_work", {}), await s.call_tool("status", {})

    ready, status = run_session(repo, db, "g1", runbook)
    assert ready.is_error is True and "max_agents" in ready.content[0].text
    assert "config.toml" in ready.content[0].text
    assert status.is_error is False


def test_mcp_review_plan_is_refused_while_the_config_cannot_be_read(repo, tmp_path):
    """The defaults of a broken config would hand the owner's verdict to any agent."""
    from bifrost import plans

    db = _seed(repo, tmp_path, phase_dict("a"))
    con = core.open_db(db)
    core.start_phase(con, repo, "g1", "a")
    sent = plans.submit(con, "g1", "a", "plano")["plan"]
    con.close()
    _config(repo, 'plan_reviewer = "owner"\nmax_agents = 0\n')

    async def runbook(s):
        return await s.call_tool("review_plan", {"plan_id": sent, "verdict": "approved"})

    answer = run_session(repo, db, "c1", runbook)
    assert answer.is_error is True and "config.toml" in answer.content[0].text
    con = core.open_db(db)
    assert core.plan_state(con, "a") == "pending"
    con.close()


# ── CLI: invalid config only breaks whoever uses it ───────────────────────────────────────────────


@pytest.fixture
def repo_invalid(repo, tmp_path, monkeypatch):
    _config(repo, "max_agents = 0\n")
    db = tmp_path / "c.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    return repo


@pytest.mark.parametrize("command", [["status"], ["pending"], ["agents"], ["stats"]])
def test_cli_invalid_config_does_not_break_unrelated_commands(repo_invalid, command):
    assert cli.main(["--repo", str(repo_invalid), *command]) == 0


@pytest.mark.parametrize("command", [["grant-round", "a"], ["plan", "show", "."]])
def test_cli_invalid_config_fails_clearly_in_commands_that_use_it(repo_invalid, command, capsys):
    rc = cli.main(["--repo", str(repo_invalid), *command])
    err = capsys.readouterr().err
    assert rc == 1 and "max_agents" in err and "config.toml" in err


def test_mcp_wait_inbox_ignores_invalid_config_and_queue_failure(repo, tmp_path):
    db = _seed(repo, tmp_path, phase_dict("a"))
    _config(repo, "max_agents = 0\n")

    async def runbook(s):
        return [
            await s.call_tool("wait_for", {"what": w, "timeout_s": 1})
            for w in ("inbox", "reviews", "queue")
        ]

    inbox, reviews, queue = run_session(repo, db, "g1", runbook)
    assert inbox.is_error is False and reviews.is_error is False
    assert queue.is_error is True and "max_agents" in queue.content[0].text
    assert "config.toml" in queue.content[0].text


def test_cli_wait_without_ready_ignores_invalid_config(repo_invalid):
    rc = cli.main(["--repo", str(repo_invalid), "wait", "--inbox", "g1", "--timeout", "1"])
    assert rc != 1


def test_cli_wait_ready_with_invalid_config_is_clear_error(repo_invalid, capsys):
    rc = cli.main(["--repo", str(repo_invalid), "wait", "--ready", "g1", "--timeout", "1"])
    err = capsys.readouterr().err
    assert rc == 1 and "max_agents" in err and "config.toml" in err


@pytest.mark.parametrize(("toml", "error"), [("", True), ('empty_touches = "allow"\n', False)])
def test_mcp_request_review_with_empty_touches_follows_repo_config(repo, tmp_path, toml, error):
    db = _seed(repo, tmp_path, phase_dict("a", touches=[]))
    if toml:
        _config(repo, toml)

    async def runbook(s):
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        commit_file(Path(ini["worktree"]), "a.txt")
        args = {"summary": "s", "tests": "t", "cwd": ini["worktree"]}
        return await s.call_tool("request_review", args)

    r = run_session(repo, db, "g1", runbook)
    assert r.is_error is error
    if error:
        assert "empty_touches" in r.content[0].text
