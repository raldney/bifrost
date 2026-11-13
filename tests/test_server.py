"""O servidor MCP de verdade: um subprocesso por stdio e um cliente MCP falando com ele."""

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import core
from tests.conftest import commitar

RAIZ = Path(__file__).resolve().parent.parent


def phase(phase_id, **kw):
    return {"id": phase_id, "plan": "t", "phase": phase_id, "slug": phase_id,
            "title": f"Fase {phase_id}", "instructions": "faça", "base_branch": "integ",
            "touches": ["**"], **kw}  # fmt: skip


async def _sessao(env: dict[str, str], roteiro) -> Any:
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )
    async with stdio_client(params) as (read_only, escrita), ClientSession(read_only, escrita) as s:
        await s.initialize()
        return await roteiro(s)


def conversar(repo, db, agent, roteiro, admin=False):
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": agent}
    if admin:
        env["BIFROST_ADMIN"] = "1"
    return asyncio.run(_sessao(env, roteiro))


def data(result) -> Any:
    return result.structured_content


def test_ferramentas_expostas_e_user_ok_nao_esta_entre_os_parametros(repo, tmp_path):
    async def roteiro(s):
        return (await s.list_tools()).tools

    tools = {t.name: t for t in conversar(repo, tmp_path / "s.db", "g1", roteiro)}
    assert set(tools) == {
        "ready_work", "start_phase", "request_review", "list_pending", "claim_review",
        "submit_review", "inbox", "ack", "status", "agents", "remember", "prime",
        "whoami", "wait_for",
    }  # fmt: skip
    assert "user_ok" not in tools["submit_review"].input_schema["properties"]
    assert "upsert_phase" not in tools  # administrativo: só com BIFROST_ADMIN=1


def test_upsert_phase_so_existe_para_o_admin(repo, tmp_path):
    async def roteiro(s):
        return {t.name for t in (await s.list_tools()).tools}

    assert "upsert_phase" in conversar(repo, tmp_path / "s.db", "c1", roteiro, admin=True)


def test_fluxo_completo_pelo_protocolo(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a", lane="A", touches=["a.txt"]), phase("b", blocked_by=["a"])])
    con.close()

    async def implementar(s):
        queue = data(await s.call_tool("ready_work", {}))["fila"]
        assert [x["fase"] for x in queue] == ["a"]
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        assert ini["env"]["S3_PREFIXO_CHAVES"] == "dev-g1" and ini["touches"] == ["a.txt"]
        commitar(Path(ini["worktree"]), "a.txt")
        pedido = data(
            await s.call_tool(
                "request_review",
                {"summary": "fiz a", "tests": "pytest: ok", "cwd": ini["worktree"]},
            )
        )
        return pedido["review"]

    review = conversar(repo, db, "g1", implementar)

    async def revisar(s):
        pending_blockers = data(await s.call_tool("list_pending", {}))["reviews"]
        assert [p["review"] for p in pending_blockers] == [review]
        await s.call_tool("claim_review", {"review_id": review})
        return await s.call_tool(
            "submit_review",
            {"review_id": review, "verdict": "blocked", "notes": "falta decidir X"},
        )

    assert data(conversar(repo, db, "c1", revisar))["veredito"] == "blocked"

    async def ler(s):
        msgs = data(await s.call_tool("inbox", {}))["mensagens"]
        await s.call_tool("ack", {"review_id": review})
        after = data(await s.call_tool("inbox", {}))["mensagens"]
        return msgs, after

    msgs, after = conversar(repo, db, "g1", ler)
    assert msgs[0]["veredito"] == "blocked" and after == []


def test_trava_do_core_chega_ao_cliente_como_erro_legivel(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a")])
    con.close()

    async def roteiro(s):
        return await s.call_tool("request_review", {"summary": "x", "tests": "y", "cwd": str(repo)})

    r = conversar(repo, db, "g1", roteiro)
    assert r.is_error is True
    assert "protected or integration" in r.content[0].text


def test_sem_configuracao_o_erro_diz_o_que_definir(repo, tmp_path):
    async def roteiro(s):
        return await s.call_tool("status", {})

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env={"BIFROST_DB": "x"}, cwd=RAIZ
    )

    async def rodar():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await roteiro(s)

    res = asyncio.run(rodar())
    assert res.is_error is True and "BIFROST_REPO and BIFROST_AGENT" in res.content[0].text


@pytest.mark.parametrize("field_name", ["BIFROST_REPO", "BIFROST_AGENT"])
def test_precisa_dos_dois(field_name, repo, tmp_path):
    async def roteiro(s):
        return await s.call_tool("status", {})

    env = {"BIFROST_REPO": str(repo), "BIFROST_AGENT": "g1", "BIFROST_DB": str(tmp_path / "s.db")}
    del env[field_name]
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def rodar():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await roteiro(s)

    assert asyncio.run(rodar()).is_error is True


def test_whoami_diz_quem_sou_e_expoe_as_ferramentas(repo, tmp_path):
    async def roteiro(s):
        return await s.call_tool("whoami", {})

    d = data(conversar(repo, tmp_path / "s.db", "g7", roteiro))
    assert d["agente"] == "g7" and d["repo"] == str(repo)
    assert {"ready_work", "whoami", "wait_for"} <= set(d["ferramentas"])
    assert isinstance(d["codigo_mudou"], bool) and d["versao"]


def test_wait_for_sem_novidade_volta_com_achou_falso_e_recusa_tipo_invalido(repo, tmp_path):
    async def roteiro(s):
        ok = await s.call_tool("wait_for", {"what": "inbox", "timeout_s": 1})
        ruim = await s.call_tool("wait_for", {"what": "xyz"})
        return ok, " ".join(getattr(c, "text", "") for c in ruim.content)

    ok, error = conversar(repo, tmp_path / "s.db", "g7", roteiro)
    assert data(ok) == {"achou": False, "dados": []}
    assert "must be 'inbox'" in error
