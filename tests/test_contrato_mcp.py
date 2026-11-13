"""Contrato MCP do servidor visto por um cliente de verdade (stdio): annotations, enums no schema,
códigos de erro estáveis, prompt e resources. Só se acrescenta: o que já existia continua igual."""

import json
import re
from pathlib import Path

import pytest

from bifrost import core
from bifrost.erros import ErroBifrost
from tests.conftest import commitar
from tests.test_server import conversar
from tests.test_server import fase as fase_dict

# (readOnly, destructive, idempotent, openWorld) por ferramenta. destructive só é definido quando a
# ferramenta não é somente leitura (na especificação o hint não se aplica a readOnly).
ESPERADO = {
    "status": (True, None, None, False),
    "agents": (True, None, None, False),
    "list_pending": (True, None, None, False),
    "whoami": (True, None, None, False),
    "wait_for": (True, None, None, False),
    "ready_work": (False, False, True, False),
    "inbox": (False, False, True, False),
    "prime": (False, False, True, False),
    "ack": (False, False, True, False),
    "remember": (False, False, True, False),
    "claim_review": (False, False, False, False),
    "request_review": (False, False, False, False),
    "start_phase": (False, False, False, True),
    "submit_review": (False, False, False, True),
    "upsert_phase": (False, True, True, False),
}


def _tools(repo, tmp_path):
    async def roteiro(s):
        return {t.name: t for t in (await s.list_tools()).tools}

    return conversar(repo, tmp_path / "s.db", "g1", roteiro, admin=True)


def test_toda_ferramenta_declara_annotations(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    assert set(tools) == set(ESPERADO)
    obtido = {}
    for nome, t in tools.items():
        a = t.annotations
        assert a is not None, nome
        obtido[nome] = (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint)
    assert obtido == ESPERADO


def test_schema_declara_os_valores_fechados(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    veredito = tools["submit_review"].input_schema["properties"]["verdict"]
    assert veredito["enum"] == ["approved", "blocked", "changes_requested", "merged"]
    assert tools["wait_for"].input_schema["properties"]["what"]["enum"] == [
        "fila", "inbox", "reviews",
    ]  # fmt: skip
    item = tools["submit_review"].input_schema["properties"]["findings"]["anyOf"][0]["items"]
    assert item["properties"]["severity"]["enum"] == ["BLOQUEANTE", "IMPORTANTE", "MENOR"]


def test_valor_fora_do_enum_continua_com_a_mensagem_do_core(repo, tmp_path):
    async def roteiro(s):
        v = await s.call_tool("submit_review", {"review_id": 1, "verdict": "talvez"})
        w = await s.call_tool("wait_for", {"what": "nada"})
        return v, w

    v, w = conversar(repo, tmp_path / "s.db", "g1", roteiro)
    assert v.is_error and "invalid verdict 'talvez'" in v.content[0].text
    assert w.is_error and "what must be 'inbox', 'fila' or 'reviews'" in w.content[0].text


# ── códigos de erro estáveis ──────────────────────────────────────────────────────────────


def test_erro_bifrost_tem_codigo_e_a_mensagem_continua_igual():
    assert str(ErroBifrost("x")) == "x" and ErroBifrost("x").codigo == "BIFROST_ERROR"
    e = ErroBifrost("y", codigo="PHASE_BLOCKED")
    assert str(e) == "y" and e.codigo == "PHASE_BLOCKED"


def _banco(repo, tmp_path, *fases):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.semear(con, repo, list(fases))
    con.close()
    return db


def _config(repo: Path, texto: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(texto)


def _chamar(repo, db, agent, ferramenta, args):
    async def roteiro(s):
        return await s.call_tool(ferramenta, args)

    return conversar(repo, db, agent, roteiro)


def _recusou(res, codigo, trecho):
    texto = res.content[0].text
    assert res.is_error is True
    # o SDK antepõe "Error executing tool <nome>: " a qualquer ToolError; o código vem logo depois
    assert re.match(rf"Error executing tool \w+: \[{codigo}\] ", texto), texto
    assert trecho in texto.split("] ", 1)[1], texto


def _iniciar_e_commitar(repo, db, agent, fid, arquivo):
    async def roteiro(s):
        ini = (await s.call_tool("start_phase", {"phase_id": fid})).structured_content
        commitar(Path(ini["worktree"]), arquivo)
        return ini["worktree"]

    return conversar(repo, db, agent, roteiro)


def test_codigo_fase_inexistente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    r = _chamar(repo, db, "g1", "start_phase", {"phase_id": "zzz"})
    _recusou(r, "PHASE_NOT_FOUND", "phase 'zzz' does not exist")


def test_codigo_fase_bloqueada(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"), fase_dict("b", blocked_by=["a"]))
    r = _chamar(repo, db, "g1", "start_phase", {"phase_id": "b"})
    _recusou(r, "PHASE_BLOCKED", "is not unblocked: waits for a")


def test_codigo_limite_de_agentes(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a/**"]), fase_dict("b", touches=["b/**"]))
    _config(repo, "limite_agentes = 1\n")
    _chamar(repo, db, "g1", "start_phase", {"phase_id": "a"})
    r = _chamar(repo, db, "g2", "start_phase", {"phase_id": "b"})
    _recusou(r, "AGENT_LIMIT", "limit of 1 agents")


def test_codigo_fase_reservada_para_outro_agente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "a.txt")
    r = _chamar(repo, db, "g2", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "PHASE_RESERVED_BY_OTHER_AGENT", "is reserved for g1, not for g2")


def test_codigo_escopo_violado(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "fora.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "SCOPE_VIOLATION", "files outside the phase's scope (touches): fora.txt")


def test_codigo_touches_vazio(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=[]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "x.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "TOUCHES_EMPTY", "does not declare `touches`")


@pytest.fixture
def review_pendente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "a.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    return db, r.structured_content["review"]


def test_codigo_revisor_igual_ao_autor(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(repo, db, "g1", "claim_review", {"review_id": rid})
    _recusou(r, "REVIEWER_IS_AUTHOR", "the reviewer cannot be the phase's author")


def test_codigo_review_nao_assumido(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(
        repo, db, "c1", "submit_review", {"review_id": rid, "verdict": "blocked", "notes": "n"}
    )
    _recusou(r, "REVIEW_NOT_CLAIMED", f"review {rid} is not claimed by c1")


def test_codigo_veredito_invalido_e_review_inexistente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    v = _chamar(repo, db, "c1", "submit_review", {"review_id": 1, "verdict": "talvez"})
    _recusou(v, "VERDICT_INVALID", "invalid verdict 'talvez'")
    n = _chamar(repo, db, "c1", "claim_review", {"review_id": 99})
    _recusou(n, "REVIEW_NOT_FOUND", "review 99 does not exist")


def test_codigo_ack_sem_veredito(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(repo, db, "g1", "ack", {"review_id": rid})
    _recusou(r, "NO_VERDICT_TO_ACK", "there is no verdict")


def test_codigo_config_invalida(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    _config(repo, "limite_agentes = 0\n")
    r = _chamar(repo, db, "g1", "ready_work", {})
    _recusou(r, "CONFIG_INVALID", "limite_agentes")


def test_codigo_wait_for_parametro_invalido(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    r = _chamar(repo, db, "g1", "wait_for", {"what": "nada"})
    _recusou(r, "PARAMETER_INVALID", "what must be 'inbox', 'fila' or 'reviews'")


def test_codigo_ambiente_sem_repo_e_agente(tmp_path):
    import asyncio
    import sys

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from tests.test_server import RAIZ

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env={"BIFROST_DB": "x"}, cwd=RAIZ
    )

    async def rodar():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool("status", {})

    _recusou(asyncio.run(rodar()), "ENVIRONMENT_NOT_CONFIGURED", "BIFROST_REPO and BIFROST_AGENT")


# ── prompt e resources somente leitura ────────────────────────────────────────────────────


def test_prime_tambem_e_prompt_com_o_mesmo_texto_da_ferramenta(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))

    async def roteiro(s):
        prompts = (await s.list_prompts()).prompts
        p = await s.get_prompt("prime")
        ferramenta = (await s.call_tool("prime", {})).structured_content["result"]
        return prompts, p, ferramenta

    prompts, p, ferramenta = conversar(repo, db, "g1", roteiro)
    assert [x.name for x in prompts] == ["prime"]
    assert p.messages[0].content.text == ferramenta
    assert "# Project memory" in ferramenta


def test_status_fila_e_ficha_como_resources(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]), fase_dict("b", blocked_by=["a"]))

    async def roteiro(s):
        uris = {str(r.uri) for r in (await s.list_resources()).resources}
        modelos = {t.uri_template for t in (await s.list_resource_templates()).resource_templates}
        lido = {
            u: json.loads((await s.read_resource(u)).contents[0].text)
            for u in ("bifrost://status", "bifrost://queue", "bifrost://phase/b")
        }
        return uris, modelos, lido

    uris, modelos, lido = conversar(repo, db, "g1", roteiro)
    assert uris == {"bifrost://status", "bifrost://queue"} and modelos == {
        "bifrost://phase/{phase_id}"
    }
    assert lido["bifrost://status"]["mescladas"] == "0/2"
    assert [x["fase"] for x in lido["bifrost://queue"]["fila"]] == ["a"]
    b = lido["bifrost://phase/b"]
    assert b["status"] == "OPEN" and b["bloqueada_por"] == ["a"] and b["instructions"] == "faça"


def test_resource_de_fase_inexistente_e_recusado_sem_gravar_nada(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))

    async def roteiro(s):
        try:
            await s.read_resource("bifrost://phase/zzz")
        except Exception as e:
            erro = str(e)
        else:
            erro = ""
        inicio = (await s.call_tool("ready_work", {})).structured_content["fila"]
        return erro, inicio

    erro, fila = conversar(repo, db, "g1", roteiro)
    assert "phase 'zzz' does not exist" in erro and [x["fase"] for x in fila] == ["a"]


# ── outputSchema nas ferramentas de retorno estável ───────────────────────────────────────

SAIDAS = {
    "ack": {"review", "confirmado"},
    "claim_review": {"review", "assumido_por"},
    "remember": {"id"},
    "inbox": {"mensagens"},
    "agents": {"online"},
    "list_pending": {"reviews"},
    "wait_for": {"achou", "dados"},
    "status": {"mescladas", "fases"},
}


def test_ferramentas_de_retorno_estavel_declaram_output_schema(repo, tmp_path):
    tools = _tools(repo, tmp_path)
    for nome, chaves in SAIDAS.items():
        esquema = tools[nome].output_schema
        assert esquema is not None and set(esquema["properties"]) == chaves, nome
        assert set(esquema["required"]) == chaves, nome
    # as de forma variável seguem com o esquema genérico (objeto aberto)
    assert "properties" not in tools["ready_work"].output_schema


def test_chave_extra_do_aviso_de_servidor_desatualizado_continua_no_retorno(
    repo, tmp_path, monkeypatch
):
    import asyncio

    from bifrost import server

    db = _banco(repo, tmp_path, fase_dict("a"))
    monkeypatch.setenv("BIFROST_REPO", str(repo))
    monkeypatch.setenv("BIFROST_DB", str(db))
    monkeypatch.setenv("BIFROST_AGENT", "g1")
    monkeypatch.setattr(server, "_codigo_mudou", lambda: True)
    r = asyncio.run(server.criar_servidor().call_tool("status", {}))
    assert r.structured_content is not None
    assert "restart the client session" in r.structured_content["aviso"]
    assert r.structured_content["mescladas"] == "0/1"
