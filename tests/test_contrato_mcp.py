"""Contrato MCP do servidor visto por um cliente de verdade (stdio): annotations, enums no schema,
códigos de erro estáveis, prompt e resources. Só se acrescenta: o que já existia continua igual."""

from tests.test_server import conversar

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
