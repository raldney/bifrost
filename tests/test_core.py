import json
import sqlite3

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.core import BifrostError
from tests.conftest import commitar, git, merge_, phase

T0 = 1_000_000.0


def ids(queue):
    return [x["fase"] for x in queue["fila"]]


def entregar(con, repo, agent, phase_id, file="a.txt", *, config=None):  # noqa: PLR0913
    """Inicia a fase, commita um arquivo no worktree e pede review; devolve (worktree, review)."""
    data = core.start_phase(con, repo, agent, phase_id, now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, file)
    r = core.request_review(con, wt, agent, "resumo", "make check: ok", now=T0, config=config)
    return wt, r


# ── grafo e destravamento ───────────────────────────────────────────────────────────────────


def test_fase_so_destrava_quando_a_dependencia_esta_mesclada_na_base_nao_na_staging(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", blocked_by=["a"], lane="B")
    assert ids(core.ready_work(con, "g1", T0)) == ["a"]
    assert core.ready_work(con, "g1", T0)["aguardando"] == [{"fase": "b", "motivo": "waits for a"}]

    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    merge_(repo, "feat/t-a")
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)

    assert core.phase_status(con, "a", T0) == "MERGED"
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    assert core.ready_work(con, "g1", T0)["mescladas"] == "1/2"


def test_ciclo_e_recusado(con):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    with pytest.raises(BifrostError, match="cycle"):
        phase(con, "a", blocked_by=["b"])
    with pytest.raises(BifrostError, match="cycle"):
        phase(con, "a", blocked_by=["a"])


def test_upsert_nao_apaga_o_estado_da_fase(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    phase(con, "a")  # recadastra
    assert core.phase_status(con, "a", T0) == "IN_PROGRESS"


# ── raia, arquivos e limite de agentes ──────────────────────────────────────────────────────


def test_mesma_raia_nao_roda_junto(con, repo):
    phase(con, "a", lane="B")
    phase(con, "b", lane="B")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert ids(core.ready_work(con, "g2", T0)) == []
    assert core.ready_work(con, "g2", T0)["aguardando"][0]["motivo"] == "lane B occupied by a"
    with pytest.raises(BifrostError, match="lane B occupied"):
        core.start_phase(con, repo, "g2", "b", now=T0)


def test_arquivos_em_disputa_bloqueiam_mesmo_em_raias_diferentes(con, repo):
    phase(con, "a", lane="A", touches=["backend/x/**"])
    phase(con, "b", lane="B", touches=["backend/x/y.py"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert "contested" in core.ready_work(con, "g2", T0)["aguardando"][0]["motivo"]


def test_raias_diferentes_sem_disputa_rodam_em_paralelo_ate_o_limite(con, repo):
    for n in "abcd":
        phase(con, n, lane=n.upper(), touches=[f"{n}/**"])
    for n in "abc":
        core.start_phase(con, repo, f"g-{n}", n, now=T0)
    assert ids(core.ready_work(con, "g-d", T0)) == []
    assert "limit of 3" in core.ready_work(con, "g-d", T0)["aguardando"][0]["motivo"]


# ── reserva (lease) ─────────────────────────────────────────────────────────────────────────


def test_reserva_vencida_devolve_a_fase_para_ready_work_e_outro_agente_assume(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert core.phase_status(con, "a", T0 + 10) == "IN_PROGRESS"
    after = T0 + core.PHASE_LEASE_S + 1
    assert core.phase_status(con, "a", after) == "ABANDONED"
    queue = core.ready_work(con, "g2", after)["fila"]
    assert queue == [{"prioridade": 2, "acao": "assumir", "fase": "a", "titulo": "Fase a"}]
    data = core.start_phase(con, repo, "g2", "a", now=after)
    assert data["reaproveitado"] is True  # o worktree do agente que sumiu é reaproveitado


def test_cada_chamada_do_agente_renova_a_reserva(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    meio = T0 + core.PHASE_LEASE_S - 60
    core.ready_work(con, "g1", meio)
    assert core.phase_status(con, "a", meio + core.PHASE_LEASE_S - 60) == "IN_PROGRESS"


# ── start_phase ─────────────────────────────────────────────────────────────────────────────


def test_start_phase_cria_worktree_a_partir_da_base_e_isola_o_ambiente(con, repo):
    phase(con, "a")
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    assert d["branch"] == "feat/t-a" and d["base_branch"] == "integ"
    assert d["worktree"].endswith(".claude/worktrees/feat-t-a")
    assert d["env"] == {"BIFROST_AGENT": "g1", "S3_PREFIXO_CHAVES": "dev-g1"}
    base = git(repo, "rev-parse", "origin/integ")
    assert git(repo, "merge-base", "feat/t-a", "origin/integ") == base
    with pytest.raises(BifrostError, match="IN_PROGRESS"):
        core.start_phase(con, repo, "g2", "a", now=T0)


# ── request_review: travas (G2) ─────────────────────────────────────────────────────────────


def test_review_recusa_arvore_suja_e_zero_commits(con, repo):
    phase(con, "a")
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    with pytest.raises(BifrostError, match="0 commits"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    (wt / "solto.txt").write_text("x")
    with pytest.raises(BifrostError, match="uncommitted"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert d["fase"] == "a"


def test_review_exige_summary_e_tests(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "a.txt")
    with pytest.raises(BifrostError, match="required"):
        core.request_review(con, wt, "g1", "resumo", "  ", now=T0)


def test_review_recusa_branch_protegido_e_de_integracao(con, repo):
    phase(con, "a")
    git(repo, "checkout", "-q", "integ")
    with pytest.raises(BifrostError, match="protected or integration"):
        core.request_review(con, repo, "g1", "r", "ok", now=T0)
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="protected"):
        core.request_review(con, repo, "g1", "r", "ok", now=T0)


def test_review_recusa_arquivo_fora_do_escopo(con, repo):
    phase(con, "a", touches=["permitido/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "permitido/ok.txt")
    commitar(wt, "intruso.txt")
    with pytest.raises(BifrostError, match=r"outside the phase's scope.*intruso.txt"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def _base_com_arquivo(repo, name):
    """Versiona `nome` na base (integ) para que o worktree da fase o herde."""
    commitar(repo, name, "conteudo estavel de varias linhas\nsegunda\nterceira\n", "base")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "branch", "-f", "integ", "main")
    git(repo, "push", "-q", "-f", "origin", "integ")


def test_review_recusa_git_mv_de_fora_do_escopo_para_dentro(con, repo):
    _base_com_arquivo(repo, "docs/x.md")
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src").mkdir()
    git(wt, "mv", "docs/x.md", "src/x.md")
    git(wt, "commit", "-q", "-m", "move")
    with pytest.raises(BifrostError, match=r"outside the phase's scope.*docs/x\.md"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def test_review_critico_quando_git_mv_tira_arquivo_de_caminho_critico(con, repo):
    _base_com_arquivo(repo, "infra/x.md")
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src").mkdir()
    git(wt, "mv", "infra/x.md", "src/x.md")
    git(wt, "commit", "-q", "-m", "move")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=Config(criticos=("infra/",)))
    assert r["criticidade"] == "critica"


def test_git_mv_dentro_do_escopo_continua_permitido(con, repo):
    _base_com_arquivo(repo, "src/a/x.md")
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    (wt / "src/b").mkdir()
    git(wt, "mv", "src/a/x.md", "src/b/x.md")
    git(wt, "commit", "-q", "-m", "move")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert sorted(r["arquivos"]) == ["src/a/x.md", "src/b/x.md"]


def test_arquivo_novo_dentro_do_escopo_continua_permitido(con, repo):
    phase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "src/novo.md")
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0)["arquivos"] == ["src/novo.md"]


def test_review_recusa_agente_que_nao_reservou_a_fase(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "a.txt")
    with pytest.raises(BifrostError, match="reserved for g1"):
        core.request_review(con, wt, "g2", "r", "ok", now=T0)


def test_novo_pedido_com_review_pendente_substitui_na_mesma_rodada(con, repo):
    phase(con, "a")
    wt, r1 = entregar(con, repo, "g1", "a")
    commitar(wt, "b.txt")
    r2 = core.request_review(con, wt, "g1", "novo resumo", "ok", now=T0)
    assert r2["review"] == r1["review"] and r2["commits"] == 2
    assert len(core.list_pending(con, T0)) == 1


def test_fase_critica_por_caminho_exige_user_ok_para_o_merge(con, repo):
    phase(con, "a")
    _wt, r = entregar(
        con,
        repo,
        "g1",
        "a",
        file="backend/migrations/0001.py",
        config=Config(criticos=("backend/migrations/",)),
    )
    assert r["criticidade"] == "critica"
    core.claim_review(con, "c1", r["review"], T0)
    merge_(repo, "feat/t-a")
    with pytest.raises(BifrostError, match="user_ok"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    core.submit_review(con, repo, "c1", r["review"], "merged", user_ok=True, now=T0)
    assert core.phase_status(con, "a", T0) == "MERGED"


# ── claim e veredito (G1, G6) ───────────────────────────────────────────────────────────────


def test_revisor_igual_ao_autor_e_recusado_e_claim_e_atomico(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    with pytest.raises(BifrostError, match="cannot be the phase's author"):
        core.claim_review(con, "g1", r["review"], T0)
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="is not available"):
        core.claim_review(con, "c2", r["review"], T0)
    # a reserva do revisor expira e outro revisor pode assumir
    core.claim_review(con, "c2", r["review"], T0 + core.CLAIM_REVIEW_S + 1)


def test_review_e_achado_pela_fase_e_nao_por_nome_de_arquivo(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    pending_blockers = core.list_pending(con, T0)
    assert pending_blockers[0]["fase"] == "a" and pending_blockers[0]["review"] == r["review"]
    assert (
        pending_blockers[0]["arquivos"] == ["a.txt"]
        and "1 file changed" in pending_blockers[0]["stat"]
    )


def test_merge_nao_verificado_e_recusado(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="is not an ancestor of origin/integ"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)
    assert core.phase_status(con, "a", T0) == "IN_REVIEW"


def test_merge_em_staging_nao_conta_a_base_da_fase_e_a_integ(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    git(repo, "checkout", "-q", "-b", "staging")
    git(repo, "merge", "--no-ff", "-q", "-m", "m", "feat/t-a")
    git(repo, "push", "-q", "origin", "staging")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="is not an ancestor"):
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0)


def test_veredito_e_validado(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="invalid"):
        core.submit_review(con, repo, "c1", r["review"], "talvez", now=T0)
    with pytest.raises(BifrostError, match="findings"):
        core.submit_review(con, repo, "c1", r["review"], "changes_requested", now=T0)
    with pytest.raises(BifrostError, match=r"is missing: expected, line"):
        core.submit_review(
            con, repo, "c1", r["review"], "changes_requested",
            findings=[{"file": "a", "problem": "p"}], now=T0)  # fmt: skip
    with pytest.raises(BifrostError, match="notes"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", now=T0)
    with pytest.raises(BifrostError, match="is not claimed by g9"):
        core.submit_review(con, repo, "g9", r["review"], "blocked", notes="x", now=T0)


def test_changes_requested_vira_p1_para_quem_implementou_e_o_ciclo_recomeca(con, repo):
    phase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings, now=T0)
    assert core.phase_status(con, "a", T0) == "CHANGES_REQUESTED"
    assert core.ready_work(con, "g1", T0)["fila"] == [
        {"prioridade": 1, "acao": "corrigir", "fase": "a", "achados": 1}
    ]
    assert core.ready_work(con, "g2", T0)["fila"] == []  # só quem implementou vê
    commitar(wt, "a.txt", "corrigido\n")
    r2 = core.request_review(con, wt, "g1", "corrigi", "ok", now=T0)
    assert r2["review"] != r["review"] and core.phase_status(con, "a", T0) == "IN_REVIEW"


# ── inbox / ack (G3, G4) ────────────────────────────────────────────────────────────────────


def test_inbox_nao_consome_a_mensagem_so_o_ack(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="depende de X", now=T0)
    primeira = core.inbox(con, "g1", T0)
    assert primeira == core.inbox(con, "g1", T0)  # ler de novo não some
    assert primeira[0]["veredito"] == "blocked" and primeira[0]["notes"] == "depende de X"
    core.ack(con, "g1", r["review"])
    assert core.inbox(con, "g1", T0) == []
    with pytest.raises(BifrostError):
        core.ack(con, "g2", r["review"])


def test_inbox_consulta_por_indice_e_nao_varre_diretorio(con):
    indices = {r["name"] for r in con.execute("PRAGMA index_list(reviews)").fetchall()}
    assert "idx_reviews_inbox" in indices


# ── estado ──────────────────────────────────────────────────────────────────────────────────


def test_estado_vive_fora_do_repositorio(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    path = core.state_path(repo)
    assert path.parent.parent == tmp_path / "home" / ".local/state/bifrost"
    assert path.parent.name.startswith("projeto-") and path.name == "state.db"
    assert repo not in path.parents


def test_status_resume_as_fases(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", blocked_by=["a"])
    core.start_phase(con, repo, "g1", "a", now=T0)
    s = core.status(con, T0)
    assert s["mescladas"] == "0/2"
    assert [(f["id"], f["status"]) for f in s["fases"]] == [("a", "IN_PROGRESS"), ("b", "OPEN")]
    assert isinstance(json.dumps(s), str) and isinstance(con, sqlite3.Connection)


def test_fila_traz_uma_fase_por_raia_e_so_as_vagas_livres(con):
    phase(con, "a1", lane="A")
    phase(con, "a2", lane="A")
    phase(con, "b1", lane="B")
    phase(con, "c1", lane="C")
    phase(con, "d1", lane="D")
    queue = core.ready_work(con, "g1", T0)
    assert ids(queue) == ["a1", "b1", "c1"]  # uma por raia, no máximo 3 (limite de agentes)
    motivos = {x["fase"]: x["motivo"] for x in queue["aguardando"]}
    assert motivos["a2"] == "same lane A as a1"
    assert motivos["d1"].startswith("no slot")


def test_fila_respeita_as_vagas_quando_ja_ha_agentes_ativos(con, repo):
    for n in "abcd":
        phase(con, n, lane=n.upper(), touches=[f"{n}/**"])
    core.start_phase(con, repo, "g-a", "a", now=T0)
    assert ids(core.ready_work(con, "g1", T0)) == ["b", "c"]  # 1 ativa: sobram 2 vagas


# ── approved: o autor sabe que passou e que só falta o merge do dono ────────────────────────


def test_approved_avisa_o_autor_segura_a_raia_e_vira_merged_depois_do_merge(con, repo):
    phase(con, "a", lane="A")
    phase(con, "b", lane="A")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", notes="ok", now=T0)
    assert core.phase_status(con, "a", T0) == "APPROVED"
    msg = core.inbox(con, "g1", T0)
    assert [(m["fase"], m["veredito"]) for m in msg] == [("a", "approved")]
    core.ack(con, "g1", r["review"])
    assert core.inbox(con, "g1", T0) == []
    # a raia continua presa até o merge: g1 não recebe a outra fase da mesma raia
    assert ids(core.ready_work(con, "g1", T0)) == []
    merge_(repo, "feat/t-a")
    # o mesmo revisor fecha o ciclo, mesmo com a reserva do review vencida
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 10**6)
    assert core.phase_status(con, "a", T0) == "MERGED"
    assert [m["veredito"] for m in core.inbox(con, "g1", T0)] == ["merged"]


def test_approved_so_promove_para_merged_pelo_mesmo_revisor(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "outro", r["review"], "merged", now=T0)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", now=T0)


def test_changes_requested_vira_merged_quando_o_git_confirma_o_merge(con, repo):
    """Corrigido por outro caminho e mesclado sem novo pedido: o mesmo revisor registra o merge."""
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con,
        repo,
        "c1",
        r["review"],
        "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}],
        now=T0,
    )
    with pytest.raises(BifrostError, match=r"merge|ancestor"):  # ainda não mesclado: o git manda
        core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 5)
    with pytest.raises(BifrostError, match="is not claimed"):
        core.submit_review(con, repo, "outro", r["review"], "merged", now=T0 + 5)
    merge_(repo, "feat/t-a")
    core.submit_review(con, repo, "c1", r["review"], "merged", now=T0 + 10**6)
    assert core.phase_status(con, "a", T0) == "MERGED"


def test_approved_nao_destrava_quem_depende_so_o_merge(con, repo):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    assert core.blockers(con, "b", T0) == ["a"]


# ── teto de rodadas, severidade e estatísticas ──────────────────────────────────────────────


ACHADO = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}


def devolver(con, repo, wt, rid, severidade=None):
    core.claim_review(con, "c1", rid, T0)
    f = {**ACHADO, **({"severity": severidade} if severidade else {})}
    core.submit_review(con, repo, "c1", rid, "changes_requested", findings=[f], now=T0)
    commitar(wt, "a.txt", f"v{rid}\n")


def test_teto_de_rodadas_recusa_o_review_e_liberar_rodada_abre_mais_uma(con, repo):
    phase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    for _ in range(Config().max_rodadas):
        devolver(con, repo, wt, r["review"])
        if _ < Config().max_rodadas - 1:
            r = core.request_review(con, wt, "g1", "r", "t", now=T0)
    with pytest.raises(BifrostError, match="limit of 3 returns"):
        core.request_review(con, wt, "g1", "r", "t", now=T0)
    assert core.grant_round(con, "a")["teto"] == 4
    assert core.request_review(con, wt, "g1", "r", "t", now=T0)["review"]


def test_approved_recusa_achado_grave_e_aceita_menor(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    with pytest.raises(BifrostError, match="approved refused"):
        core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                           findings=[{**ACHADO, "severity": "IMPORTANTE"}])  # fmt: skip
    with pytest.raises(BifrostError, match="invalid severity 'X'"):
        core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                           findings=[{**ACHADO, "severity": "X"}])  # fmt: skip
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0,
                       findings=[{**ACHADO, "severity": "MENOR"}])  # fmt: skip
    assert core.phase_status(con, "a", T0) == "APPROVED"


def test_severidade_pelo_prefixo_do_problema_quando_nao_ha_campo():
    assert core.finding_severity({"problem": "BLOQUEANTE: x"}) == "BLOQUEANTE"
    assert core.finding_severity({"problem": "menor: x"}) == "MENOR"
    assert core.finding_severity({"problem": "sem prefixo"}) == "IMPORTANTE"
    assert core.finding_severity({"problem": "x", "severity": "MENOR"}) == "MENOR"


def test_stats_conta_devolucoes_e_achados_por_severidade(con, repo):
    phase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    devolver(con, repo, wt, r["review"], "BLOQUEANTE")
    r2 = core.request_review(con, wt, "g1", "r", "t", now=T0)
    core.claim_review(con, "c1", r2["review"], T0)
    core.submit_review(con, repo, "c1", r2["review"], "approved", now=T0)
    s = core.stats(con)["g1"]
    assert (s["reviews"], s["devolvidos"], s["aprovados"], s["fases"]) == (2, 1, 1, 1)
    assert s["achados"]["BLOQUEANTE"] == 1 and s["devolucoes_por_fase"] == 1.0


def test_banco_antigo_sem_extra_rounds_e_migrado(tmp_path):
    path = tmp_path / "velho.db"
    import sqlite3 as _s

    c = _s.connect(path)
    c.executescript(core.SCHEMA)
    c.commit()
    c.close()
    con = core.open_db(path)
    assert "extra_rounds" in {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
