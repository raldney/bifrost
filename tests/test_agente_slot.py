"""Família de agentes: cada sessão simultânea recebe o menor número livre (claude-1, claude-2)."""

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


def pid_morto() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def slot(con, base, agora=T0, pid=None):
    return core.agent_connect_slot(con, base, pid=os.getpid() if pid is None else pid, agora=agora)


def eventos(con, kind):
    return [e for e in core.eventos_desde(con) if e["kind"] == kind]


def test_familia_e_o_nome_sem_o_sufixo_numerico():
    assert core.familia_do_agente("claude-1") == "claude"
    assert core.familia_do_agente("gemini-12") == "gemini"
    assert core.familia_do_agente("opencode-1") == "opencode"
    assert core.familia_do_agente("meu-time-3") == "meu-time"


def test_nome_sem_sufixo_numerico_nao_e_alocado():
    assert core.familia_do_agente("doctor") is None
    assert core.familia_do_agente("ci") is None
    assert core.familia_do_agente("claude-") is None
    assert core.familia_do_agente("claude-x") is None


def test_primeira_sessao_recebe_o_numero_1(con):
    nome, sessao = slot(con, "claude")
    assert nome == "claude-1"
    assert [a["agent"] for a in core.agents_online(con, T0)] == ["claude-1"]
    assert [e["agent"] for e in eventos(con, "agent_connected")] == ["claude-1"]
    assert sessao


def test_sessoes_simultaneas_recebem_numeros_consecutivos(con):
    nomes = [slot(con, "claude")[0] for _ in range(3)]
    assert nomes == ["claude-1", "claude-2", "claude-3"]


def test_sessao_encerrada_libera_o_menor_numero_livre(con):
    slot(con, "claude")  # claude-1 continua aberta
    _, do_meio = slot(con, "claude")  # claude-2
    slot(con, "claude")  # claude-3 continua aberta
    core.agent_disconnect(con, do_meio, T0 + 1)
    assert slot(con, "claude", agora=T0 + 2)[0] == "claude-2"


def test_sessao_sem_batimento_libera_a_vaga_na_hora(con):
    slot(con, "claude", agora=T0)  # claude-1, sem nenhum batimento
    nome, _ = slot(con, "claude", agora=T0 + core.SESSAO_VENCIDA_S + 1)
    assert nome == "claude-1"
    assert len(eventos(con, "agent_lost")) == 1


def test_processo_morto_libera_a_vaga_na_hora(con):
    slot(con, "claude", agora=T0, pid=pid_morto())  # claude-1, com o processo já morto
    nome, _ = slot(con, "claude", agora=T0 + 1)
    assert nome == "claude-1"
    assert len(eventos(con, "agent_lost")) == 1


def test_familias_diferentes_nao_se_misturam(con):
    assert slot(con, "claude")[0] == "claude-1"
    assert slot(con, "gemini")[0] == "gemini-1"
    assert slot(con, "claude")[0] == "claude-2"
    assert slot(con, "gemini")[0] == "gemini-2"


def test_sessao_perdida_de_outra_familia_nao_e_fechada_pela_alocacao(con):
    slot(con, "claude", agora=T0)  # claude-1 sem batimento há muito tempo
    slot(con, "gemini", agora=T0 + core.SESSAO_VENCIDA_S + 1)
    assert eventos(con, "agent_lost") == []  # só a família do pedido é varrida


def test_conexoes_concorrentes_nao_recebem_o_mesmo_numero(tmp_path):
    db = tmp_path / "estado" / "state.db"
    core.abrir(db).close()
    n = 8
    barreira = threading.Barrier(n, timeout=10)
    nomes: list[str] = []
    erros: list[BaseException] = []
    trava = threading.Lock()

    def sessao():
        try:
            c = core.abrir(db)  # cada thread com a SUA conexão ao mesmo arquivo
            try:
                barreira.wait()
                nome, _ = core.agent_connect_slot(c, "claude", pid=os.getpid(), agora=T0)
            finally:
                c.close()
            with trava:
                nomes.append(nome)
        except BaseException as e:  # a failing thread must show up in the assertion below
            erros.append(e)

    threads = [threading.Thread(target=sessao) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert erros == []
    assert sorted(nomes) == sorted(f"claude-{i}" for i in range(1, n + 1))


def test_servidor_aloca_o_numero_e_exporta_o_nome_da_sessao(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.agent_connect(con, "claude-1", pid=os.getpid(), agora=None)  # outra sessão, viva
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "claude-1",
           "BIFROST_CLIENT": "teste"}  # fmt: skip
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def roteiro():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return (await s.call_tool("whoami", {})).structured_content

    quem = asyncio.run(roteiro())
    assert quem["agente"] == "claude-2"  # whoami usa o nome alocado, não o valor do ambiente
    assert [a["agent"] for a in core.agents_online(con)] == ["claude-1"]  # a de -2 saiu ao sair
    assert [e["agent"] for e in eventos(con, "agent_connected")] == ["claude-1", "claude-2"]
