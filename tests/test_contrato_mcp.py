"""Contrato MCP do servidor visto por um cliente de verdade (stdio): annotations, enums no schema,
códigos de erro estáveis, prompt e resources. Só se acrescenta: o que já existia continua igual."""

import json
import re
from pathlib import Path

import pytest

from ponte import core
from ponte.erros import ErroPonte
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
    assert v.is_error and "veredito 'talvez' inválido" in v.content[0].text
    assert w.is_error and "what deve ser 'inbox', 'fila' ou 'reviews'" in w.content[0].text


# ── códigos de erro estáveis ──────────────────────────────────────────────────────────────


def test_erro_ponte_tem_codigo_e_a_mensagem_continua_igual():
    assert str(ErroPonte("x")) == "x" and ErroPonte("x").codigo == "ERRO_PONTE"
    e = ErroPonte("y", codigo="FASE_BLOQUEADA")
    assert str(e) == "y" and e.codigo == "FASE_BLOQUEADA"


def _banco(repo, tmp_path, *fases):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.semear(con, repo, list(fases))
    con.close()
    return db


def _config(repo: Path, texto: str) -> None:
    (repo / ".ponte").mkdir(exist_ok=True)
    (repo / ".ponte" / "config.toml").write_text(texto)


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
    _recusou(r, "FASE_INEXISTENTE", "fase 'zzz' não existe")


def test_codigo_fase_bloqueada(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"), fase_dict("b", blocked_by=["a"]))
    r = _chamar(repo, db, "g1", "start_phase", {"phase_id": "b"})
    _recusou(r, "FASE_BLOQUEADA", "não está destravada: aguarda a")


def test_codigo_limite_de_agentes(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a/**"]), fase_dict("b", touches=["b/**"]))
    _config(repo, "limite_agentes = 1\n")
    _chamar(repo, db, "g1", "start_phase", {"phase_id": "a"})
    r = _chamar(repo, db, "g2", "start_phase", {"phase_id": "b"})
    _recusou(r, "LIMITE_AGENTES", "limite de 1 agentes")


def test_codigo_fase_reservada_para_outro_agente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "a.txt")
    r = _chamar(repo, db, "g2", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "FASE_RESERVADA_OUTRO_AGENTE", "está reservada para g1, não para g2")


def test_codigo_escopo_violado(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "fora.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "ESCOPO_VIOLADO", "arquivos fora do escopo (touches) da fase: fora.txt")


def test_codigo_touches_vazio(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=[]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "x.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    _recusou(r, "TOUCHES_VAZIO", "não declara `touches`")


@pytest.fixture
def review_pendente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]))
    wt = _iniciar_e_commitar(repo, db, "g1", "a", "a.txt")
    r = _chamar(repo, db, "g1", "request_review", {"summary": "s", "tests": "t", "cwd": wt})
    return db, r.structured_content["review"]


def test_codigo_revisor_igual_ao_autor(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(repo, db, "g1", "claim_review", {"review_id": rid})
    _recusou(r, "REVISOR_IGUAL_AUTOR", "o revisor não pode ser o autor da fase")


def test_codigo_review_nao_assumido(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(
        repo, db, "c1", "submit_review", {"review_id": rid, "verdict": "blocked", "notes": "n"}
    )
    _recusou(r, "REVIEW_NAO_ASSUMIDO", f"o review {rid} não está assumido por c1")


def test_codigo_veredito_invalido_e_review_inexistente(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    v = _chamar(repo, db, "c1", "submit_review", {"review_id": 1, "verdict": "talvez"})
    _recusou(v, "VEREDITO_INVALIDO", "veredito 'talvez' inválido")
    n = _chamar(repo, db, "c1", "claim_review", {"review_id": 99})
    _recusou(n, "REVIEW_INEXISTENTE", "review 99 não existe")


def test_codigo_ack_sem_veredito(repo, tmp_path, review_pendente):
    db, rid = review_pendente
    r = _chamar(repo, db, "g1", "ack", {"review_id": rid})
    _recusou(r, "SEM_VEREDITO_PARA_CONFIRMAR", "não há veredito")


def test_codigo_config_invalida(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    _config(repo, "limite_agentes = 0\n")
    r = _chamar(repo, db, "g1", "ready_work", {})
    _recusou(r, "CONFIG_INVALIDA", "limite_agentes")


def test_codigo_wait_for_parametro_invalido(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))
    r = _chamar(repo, db, "g1", "wait_for", {"what": "nada"})
    _recusou(r, "PARAMETRO_INVALIDO", "what deve ser 'inbox', 'fila' ou 'reviews'")


def test_codigo_ambiente_sem_repo_e_agente(tmp_path):
    import asyncio
    import sys

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from tests.test_server import RAIZ

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "ponte.server"], env={"PONTE_DB": "x"}, cwd=RAIZ
    )

    async def rodar():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool("status", {})

    _recusou(asyncio.run(rodar()), "AMBIENTE_NAO_CONFIGURADO", "PONTE_REPO e PONTE_AGENT")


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
    assert "# Memória do projeto" in ferramenta


def test_status_fila_e_ficha_como_resources(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a", touches=["a.txt"]), fase_dict("b", blocked_by=["a"]))

    async def roteiro(s):
        uris = {str(r.uri) for r in (await s.list_resources()).resources}
        modelos = {t.uri_template for t in (await s.list_resource_templates()).resource_templates}
        lido = {
            u: json.loads((await s.read_resource(u)).contents[0].text)
            for u in ("ponte://status", "ponte://queue", "ponte://phase/b")
        }
        return uris, modelos, lido

    uris, modelos, lido = conversar(repo, db, "g1", roteiro)
    assert uris == {"ponte://status", "ponte://queue"} and modelos == {"ponte://phase/{phase_id}"}
    assert lido["ponte://status"]["mescladas"] == "0/2"
    assert [x["fase"] for x in lido["ponte://queue"]["fila"]] == ["a"]
    b = lido["ponte://phase/b"]
    assert b["status"] == "OPEN" and b["bloqueada_por"] == ["a"] and b["instructions"] == "faça"


def test_resource_de_fase_inexistente_e_recusado_sem_gravar_nada(repo, tmp_path):
    db = _banco(repo, tmp_path, fase_dict("a"))

    async def roteiro(s):
        try:
            await s.read_resource("ponte://phase/zzz")
        except Exception as e:
            erro = str(e)
        else:
            erro = ""
        inicio = (await s.call_tool("ready_work", {})).structured_content["fila"]
        return erro, inicio

    erro, fila = conversar(repo, db, "g1", roteiro)
    assert "fase 'zzz' não existe" in erro and [x["fase"] for x in fila] == ["a"]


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

    from ponte import server

    db = _banco(repo, tmp_path, fase_dict("a"))
    monkeypatch.setenv("PONTE_REPO", str(repo))
    monkeypatch.setenv("PONTE_DB", str(db))
    monkeypatch.setenv("PONTE_AGENT", "g1")
    monkeypatch.setattr(server, "_codigo_mudou", lambda: True)
    r = asyncio.run(server.criar_servidor().call_tool("status", {}))
    assert r.structured_content is not None
    assert "reinicie a sessão" in r.structured_content["aviso"]
    assert r.structured_content["mescladas"] == "0/1"
