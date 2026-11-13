"""A config do REPO chega às ferramentas MCP (fiação de server.py) e config inválida só derruba
quem a usa."""

from pathlib import Path

import pytest

from bifrost import cli, core
from tests.conftest import commitar, phase
from tests.test_server import conversar, data
from tests.test_server import phase as fase_dict


def _config(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


def _semear(repo, tmp_path, *phases):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, list(phases))
    con.close()
    return db


def test_mcp_ready_work_respeita_limite_agentes_do_repo(repo, tmp_path):
    db = _semear(repo, tmp_path, fase_dict("a"), fase_dict("b"))

    async def queue(s):
        return [x["fase"] for x in data(await s.call_tool("ready_work", {}))["fila"]]

    assert conversar(repo, db, "g1", queue) == ["a", "b"]
    _config(repo, "limite_agentes = 1\n")
    assert conversar(repo, db, "g1", queue) == ["a"]


def test_mcp_start_phase_respeita_limite_agentes_do_repo(repo, tmp_path):
    db = _semear(repo, tmp_path, fase_dict("a", touches=["a/**"]), fase_dict("b", touches=["b/**"]))
    _config(repo, "limite_agentes = 1\n")

    async def start(phase_id):
        async def roteiro(s):
            return await s.call_tool("start_phase", {"phase_id": phase_id})

        return roteiro

    assert conversar(repo, db, "g1", asyncio_run(start, "a")).is_error is False
    barrado = conversar(repo, db, "g2", asyncio_run(start, "b"))
    assert barrado.is_error is True and "limit of 1 agents" in barrado.content[0].text


def asyncio_run(fabrica, phase_id):
    async def roteiro(s):
        return await (await fabrica(phase_id))(s)

    return roteiro


@pytest.mark.parametrize(
    ("toml", "esperada"), [('criticos = ["a.txt"]\n', "critica"), ("", "normal")]
)
def test_mcp_request_review_marca_critico_pelo_criticos_do_repo(repo, tmp_path, toml, esperada):
    db = _semear(repo, tmp_path, fase_dict("a"))
    if toml:
        _config(repo, toml)

    async def roteiro(s):
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        commitar(Path(ini["worktree"]), "a.txt")
        args = {"summary": "s", "tests": "t", "cwd": ini["worktree"]}
        return data(await s.call_tool("request_review", args))

    assert conversar(repo, db, "g1", roteiro)["criticidade"] == esperada


def test_mcp_wait_for_fila_respeita_limite_agentes_do_repo(repo, tmp_path):
    db = _semear(repo, tmp_path, fase_dict("a"), fase_dict("b"))
    _config(repo, "limite_agentes = 1\n")

    async def roteiro(s):
        return data(await s.call_tool("wait_for", {"what": "fila", "timeout_s": 1}))["dados"]

    assert [x["fase"] for x in conversar(repo, db, "g1", roteiro)] == ["a"]


def test_mcp_config_invalida_vira_erro_claro_nas_ferramentas_que_a_usam(repo, tmp_path):
    db = _semear(repo, tmp_path, fase_dict("a"))
    _config(repo, "limite_agentes = 0\n")

    async def roteiro(s):
        return await s.call_tool("ready_work", {}), await s.call_tool("status", {})

    pronto, status = conversar(repo, db, "g1", roteiro)
    assert pronto.is_error is True and "limite_agentes" in pronto.content[0].text
    assert "config.toml" in pronto.content[0].text
    assert status.is_error is False


# ── CLI: config inválida só quebra quem a usa ───────────────────────────────────────────────


@pytest.fixture
def repo_invalido(repo, tmp_path, monkeypatch):
    _config(repo, "limite_agentes = 0\n")
    db = tmp_path / "c.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    return repo


@pytest.mark.parametrize("command", [["status"], ["pending"], ["agents"], ["stats"]])
def test_cli_config_invalida_nao_quebra_comandos_que_nao_a_usam(repo_invalido, command):
    assert cli.main(["--repo", str(repo_invalido), *command]) == 0


@pytest.mark.parametrize("command", [["liberar-rodada", "a"], ["plan", "show", "."]])
def test_cli_config_invalida_quebra_com_mensagem_clara_nos_que_a_usam(
    repo_invalido, command, capsys
):
    rc = cli.main(["--repo", str(repo_invalido), *command])
    err = capsys.readouterr().err
    assert rc == 1 and "limite_agentes" in err and "config.toml" in err


def test_mcp_wait_for_inbox_e_reviews_ignoram_config_invalida_e_fila_falha(repo, tmp_path):
    db = _semear(repo, tmp_path, fase_dict("a"))
    _config(repo, "limite_agentes = 0\n")

    async def roteiro(s):
        return [
            await s.call_tool("wait_for", {"what": w, "timeout_s": 1})
            for w in ("inbox", "reviews", "fila")
        ]

    inbox, reviews, queue = conversar(repo, db, "g1", roteiro)
    assert inbox.is_error is False and reviews.is_error is False
    assert queue.is_error is True and "limite_agentes" in queue.content[0].text
    assert "config.toml" in queue.content[0].text


def test_cli_wait_sem_ready_ignora_config_invalida(repo_invalido):
    rc = cli.main(["--repo", str(repo_invalido), "wait", "--inbox", "g1", "--timeout", "1"])
    assert rc != 1


def test_cli_wait_ready_com_config_invalida_da_erro_claro(repo_invalido, capsys):
    rc = cli.main(["--repo", str(repo_invalido), "wait", "--ready", "g1", "--timeout", "1"])
    err = capsys.readouterr().err
    assert rc == 1 and "limite_agentes" in err and "config.toml" in err


@pytest.mark.parametrize(("toml", "error"), [("", True), ('touches_vazio = "livre"\n', False)])
def test_mcp_request_review_com_touches_vazio_segue_o_config_do_repo(repo, tmp_path, toml, error):
    db = _semear(repo, tmp_path, fase_dict("a", touches=[]))
    if toml:
        _config(repo, toml)

    async def roteiro(s):
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        commitar(Path(ini["worktree"]), "a.txt")
        args = {"summary": "s", "tests": "t", "cwd": ini["worktree"]}
        return await s.call_tool("request_review", args)

    r = conversar(repo, db, "g1", roteiro)
    assert r.is_error is error
    if error:
        assert "touches_vazio" in r.content[0].text
