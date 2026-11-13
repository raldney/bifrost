"""Presença dos agentes (conectado, batimento, sessão perdida) e o registro de eventos."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from bifrost import cli, core
from tests.conftest import commitar, fase

T0 = 1_000_000.0
RAIZ = Path(__file__).resolve().parent.parent


def pid_morto() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def test_agente_conectado_aparece_online_e_some_ao_desconectar(con):
    s = core.agent_connect(
        con, "gemini-1", pid=os.getpid(), cwd="/x", client="gemini-cli", agora=T0
    )
    on = core.agents_online(con, T0 + 5)
    assert [(a["agent"], a["client"], a["ultimo_sinal_ha_s"]) for a in on] == [
        ("gemini-1", "gemini-cli", 5)
    ]
    core.agent_disconnect(con, s, T0 + 10)
    assert core.agents_online(con, T0 + 11) == []
    assert [e["kind"] for e in core.eventos_desde(con)] == ["agent_connected", "agent_disconnected"]


def test_batimento_mantem_a_sessao_viva(con):
    s = core.agent_connect(con, "claude-1", pid=os.getpid(), agora=T0)
    core.agent_heartbeat(con, s, T0 + 80)
    assert [a["agent"] for a in core.agents_online(con, T0 + 120)] == ["claude-1"]  # 40 s do sinal


def test_sessao_sem_sinal_vira_perdida_e_gera_evento(con):
    core.agent_connect(con, "gemini-1", pid=os.getpid(), agora=T0)
    assert core.agents_online(con, T0 + core.SESSAO_VENCIDA_S + 1) == []
    perdidos = [e for e in core.eventos_desde(con) if e["kind"] == "agent_lost"]
    assert [e["agent"] for e in perdidos] == ["gemini-1"]
    assert core.agents_online(con, T0 + 500) == []  # não gera o evento de novo
    assert len([e for e in core.eventos_desde(con) if e["kind"] == "agent_lost"]) == 1


def test_processo_morto_vira_perdido_mesmo_com_sinal_recente(con):
    core.agent_connect(con, "gemini-1", pid=pid_morto(), agora=T0)
    assert core.agents_online(con, T0 + 1) == []
    assert any(e["kind"] == "agent_lost" for e in core.eventos_desde(con))


def test_chamar_ferramenta_conta_como_sinal_de_vida(con):
    core.agent_connect(con, "g1", pid=os.getpid(), agora=T0)
    core.agent_touch(con, "g1", T0 + 85)
    assert [a["agent"] for a in core.agents_online(con, T0 + 120)] == ["g1"]


def test_dois_agentes_e_varias_sessoes_do_mesmo_agente(con):
    core.agent_connect(con, "g1", pid=os.getpid(), agora=T0)
    core.agent_connect(con, "g1", pid=os.getpid(), agora=T0)
    core.agent_connect(con, "c1", pid=os.getpid(), agora=T0)
    assert sorted(a["agent"] for a in core.agents_online(con, T0 + 1)) == ["c1", "g1", "g1"]


def test_eventos_do_fluxo_de_review_ficam_registrados(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", agora=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", agora=T0)
    assert [(e["kind"], e["agent"]) for e in core.eventos_desde(con)] == [
        ("phase_started", "g1"), ("review_requested", "g1"),
        ("review_claimed", "c1"), ("review_decided", "c1"),
    ]  # fmt: skip
    assert core.eventos_desde(con, depois_de=2)[0]["kind"] == "review_claimed"


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


def test_cli_agents_e_watch_com_notificacao(repo, tmp_path, capsys, monkeypatch):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.agent_connect(con, "gemini-1", pid=os.getpid(), agora=time.time())
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "agents"]) == 0
    assert "gemini-1" in capsys.readouterr().out

    avisos: list[tuple[str, str]] = []
    monkeypatch.setattr(cli, "_notificar", lambda t, x: avisos.append((t, x)))
    assert cli.main([*base, "watch", "--desde", "0", "--uma-vez", "--notify"]) == 0
    assert "gemini-1 connected" in capsys.readouterr().out
    assert avisos == [("bifrost", "gemini-1 connected")]


def test_cli_watch_sem_desde_so_mostra_o_que_vier_depois(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.agent_connect(con, "velho", pid=os.getpid())
    con.close()
    assert cli.main(["--repo", str(repo), "--db", str(db), "watch", "--uma-vez"]) == 0
    assert capsys.readouterr().out == ""


# ── servidor de verdade: presença pelo ciclo de vida ────────────────────────────────────────


def test_servidor_registra_a_sessao_ao_subir_e_encerra_ao_sair(repo, tmp_path):
    db = tmp_path / "s.db"
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "gemini-1",
           "BIFROST_CLIENT": "teste", "BIFROST_BATIMENTO_S": "0.2"}  # fmt: skip
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def roteiro():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await asyncio.sleep(0.8)  # nenhuma ferramenta chamada: só o batimento pode ter mexido
            c = core.abrir(db)
            sinal = c.execute("SELECT started_at, last_seen FROM agents").fetchone()
            c.close()
            res = await s.call_tool("agents", {})
            return res.structured_content["online"], sinal["last_seen"] - sinal["started_at"]

    online, folga = asyncio.run(roteiro())
    assert folga >= 0.5  # o batimento rodou sozinho, sem chamada de ferramenta
    assert [(a["agent"], a["client"]) for a in online] == [("gemini-1", "teste")]
    con = core.abrir(db)
    eventos = [e["kind"] for e in core.eventos_desde(con)]
    assert eventos[0] == "agent_connected" and eventos[-1] == "agent_disconnected"
    assert core.agents_online(con) == []  # a sessão foi encerrada ao sair, sem esperar vencer


def test_chamar_uma_ferramenta_do_servidor_renova_o_sinal_de_vida(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    antiga = core.agent_connect(con, "gemini", pid=os.getpid(), agora=time.time() - 60)
    con.close()
    env = {
        "BIFROST_REPO": str(repo),
        "BIFROST_DB": str(db),
        "BIFROST_AGENT": "gemini",  # sem sufixo numérico: não é família, não ganha número
        "BIFROST_BATIMENTO_S": "600",
    }  # batimento fora do caminho: só a chamada pode renovar
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "bifrost.server"], env=env, cwd=RAIZ
    )

    async def roteiro():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            await s.call_tool("status", {})

    asyncio.run(roteiro())
    con = core.abrir(db)
    ultimo = con.execute("SELECT last_seen FROM agents WHERE session=?", (antiga,)).fetchone()
    assert ultimo["last_seen"] > time.time() - 10


def test_lancador_preserva_o_diretorio_de_trabalho_do_cliente(repo, tmp_path):
    """O padrão de `cwd` em `request_review` é o do servidor: o lançador não pode trocá-lo."""
    trabalho = tmp_path / "onde-o-cliente-esta"
    trabalho.mkdir()
    db = tmp_path / "s.db"
    env = {"BIFROST_REPO": str(repo), "BIFROST_DB": str(db), "BIFROST_AGENT": "gemini-1",
           "PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}  # fmt: skip
    params = StdioServerParameters(
        command=str(RAIZ / "bin" / "bifrost-server"), env=env, cwd=trabalho
    )

    async def roteiro():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return (await s.call_tool("agents", {})).structured_content["online"]

    online = asyncio.run(roteiro())
    assert [a["cwd"] for a in online] == [str(trabalho.resolve())]


# ── bifrost wait: acordar quem espera, sem renovar reserva de ninguém ─────────────────────────


def _db_com_review(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", agora=T0)
    return db, con, r


def test_wait_reviews_volta_na_hora_se_ja_ha_review_pendente(repo, tmp_path, capsys):
    db, con, r = _db_com_review(repo, tmp_path)
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--reviews", "--timeout", "5", "--intervalo", "0.1"]) == 0
    saida = capsys.readouterr().out
    assert '"reviews_pendentes"' in saida and f'"review": {r["review"]}' in saida


def test_wait_sem_nada_esgota_o_tempo_com_saida_2(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    core.abrir(db).close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--reviews", "--timeout", "0.3", "--intervalo", "0.1"]) == 2
    assert "timed out" in capsys.readouterr().err


def test_wait_exige_dizer_o_que_esperar(repo, tmp_path, capsys):
    assert cli.main(["--repo", str(repo), "--db", str(tmp_path / "s.db"), "wait"]) == 1
    assert "say what to wait for" in capsys.readouterr().err


def test_wait_acorda_quando_o_review_chega_durante_a_espera(repo, tmp_path, capsys):
    import threading

    db, con, r = _db_com_review(repo, tmp_path)
    con.execute("UPDATE reviews SET status='CLAIMED', claimed_by='c1', claim_until=? WHERE id=?",
                (time.time() + 9999, r["review"]))  # fmt: skip
    base = ["--repo", str(repo), "--db", str(db)]

    def liberar():
        time.sleep(0.4)
        c2 = core.abrir(db)  # o SQLite não aceita a conexão de outra thread
        c2.execute(
            "UPDATE reviews SET status='PENDING', claimed_by=NULL WHERE id=?", (r["review"],)
        )
        c2.close()

    fio = threading.Thread(target=liberar)
    fio.start()
    inicio = time.time()
    assert cli.main([*base, "wait", "--reviews", "--timeout", "10", "--intervalo", "0.1"]) == 0
    fio.join()
    assert 0.3 < time.time() - inicio < 5  # esperou a liberação e acordou logo depois
    con.close()


def test_wait_inbox_espera_veredito_sem_renovar_a_reserva_do_agente(repo, tmp_path, capsys):
    # tempo REAL: com o relógio falso a reserva já nasce vencida e não dá para ver a renovação
    ag = time.time() - 120
    db = tmp_path / "s.db"
    con = core.abrir(db)
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=ag)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", agora=ag)
    core.claim_review(con, "c1", r["review"], ag)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", agora=ag)
    antes = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    assert antes > time.time()  # a reserva ainda vale, então uma renovação indevida apareceria
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--inbox", "g1", "--timeout", "5", "--intervalo", "0.1"]) == 0
    assert '"blocked"' in capsys.readouterr().out
    con = core.abrir(db)
    depois = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    assert depois == antes  # esperar por fora não mantém viva a fase de outro agente


def test_wait_ready_acorda_quando_surge_trabalho_novo_e_nao_renova_reserva(repo, tmp_path, capsys):
    import threading

    db = tmp_path / "s.db"
    con = core.abrir(db)
    fase(con, "a", lane="A")
    fase(con, "b", blocked_by=["a"], lane="B")
    ag = time.time() - 120
    core.start_phase(con, repo, "g1", "a", agora=ag)  # `a` ativa; `b` aguarda
    antes = con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0]
    base = ["--repo", str(repo), "--db", str(db)]

    def liberar():
        time.sleep(0.4)
        c2 = core.abrir(db)  # a dependência é mesclada: a fase `b` passa a estar pronta
        c2.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
        c2.close()

    fio = threading.Thread(target=liberar)
    fio.start()
    inicio = time.time()
    assert cli.main([*base, "wait", "--ready", "g1", "--timeout", "10", "--intervalo", "0.1"]) == 0
    fio.join()
    assert 0.3 < time.time() - inicio < 5
    assert '"fase": "b"' in capsys.readouterr().out
    assert con.execute("SELECT lease_until FROM phases WHERE id='a'").fetchone()[0] == antes
    con.close()


def test_wait_ready_sem_trabalho_esgota_o_tempo(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    core.abrir(db).close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "wait", "--ready", "g1", "--timeout", "0.3", "--intervalo", "0.1"]) == 2


def test_batimento_mantem_a_reserva_da_fase_de_quem_esta_vivo_mesmo_sem_chamar_ferramenta(
    con, repo
):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    s = core.agent_connect(con, "g1", pid=os.getpid(), agora=T0)
    depois = (
        T0 + core.LEASE_FASE_S + 600
    )  # passou mais que a reserva, sem nenhuma chamada de ferramenta
    assert core.status_da_fase(con, "a", depois) == "ABANDONED"
    core.agent_heartbeat(con, s, depois)
    assert core.status_da_fase(con, "a", depois + 60) == "IN_PROGRESS"


def test_sem_batimento_a_reserva_expira_e_batimento_de_outro_agente_nao_a_renova(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    outro = core.agent_connect(con, "g2", pid=os.getpid(), agora=T0)
    depois = T0 + core.LEASE_FASE_S + 600
    core.agent_heartbeat(con, outro, depois)  # g2 está vivo, mas a fase é do g1
    assert core.status_da_fase(con, "a", depois + 60) == "ABANDONED"


def test_batimento_de_sessao_encerrada_nao_renova_nada(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    s = core.agent_connect(con, "g1", pid=os.getpid(), agora=T0)
    core.agent_disconnect(con, s, T0 + 5)
    depois = T0 + core.LEASE_FASE_S + 600
    core.agent_heartbeat(con, s, depois)
    assert core.status_da_fase(con, "a", depois + 60) == "ABANDONED"


def test_watch_imprime_uma_linha_por_evento_no_formato_hora_agente_verbo(repo, tmp_path, capsys):
    """Um monitor filtra estas linhas: o formato `HH:MM:SS  <agente> <verbo> ...` é contrato."""
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core._evento(con, "agent_connected", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "agent_disconnected", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "agent_lost", "g1", "s1")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "phase_started", "g1", "a")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "review_requested", "g1", "a")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "review_claimed", "c1", "a")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "review_decided", "c1", "a", verdict="approved")  # pyright: ignore[reportPrivateUsage]
    core._evento(con, "merge_confirmed", "dono", "a", review=3, tty=True)  # pyright: ignore[reportPrivateUsage]
    con.close()
    assert (
        cli.main(["--repo", str(repo), "--db", str(db), "watch", "--desde", "0", "--uma-vez"]) == 0
    )
    linhas = [ln.split("  ", 1)[1] for ln in capsys.readouterr().out.splitlines()]
    assert linhas == [
        "g1 connected",
        "g1 disconnected",
        "g1 lost session",
        "g1 started a",
        "g1 requested review of a",
        "c1 claimed review of a",
        "c1 decided a: approved",
        "dono owner confirmed merge of a",
    ]
