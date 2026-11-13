"""Corridas e falhas parciais: cada teste reproduz um defeito apontado na revisão do bifrost."""

import threading
from pathlib import Path

import pytest

from bifrost import core
from bifrost.core import ErroBifrost
from tests.conftest import commitar, fase, git, mesclar

T0 = 1_000_000.0


def entregar(con, repo, agent, fid, arquivo="a.txt"):
    core.start_phase(con, repo, agent, fid, agora=T0)
    wt = repo / ".claude/worktrees" / core._nome_worktree(f"feat/t-{fid}")
    commitar(wt, arquivo)
    return wt, core.request_review(con, wt, agent, "resumo", "make check: ok", agora=T0)


def preparar_merge(con, repo):
    """Fase `a` entregue, assumida por c1 e já mesclada na base: só falta o `submit_review`."""
    fase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    mesclar(repo, "feat/t-a")
    return wt, r


# ── 1. o review muda entre a validação e a gravação do veredito ─────────────────────────────


def test_veredito_nao_vale_se_o_review_mudou_durante_a_verificacao_do_git(con, repo, monkeypatch):
    _, r = preparar_merge(con, repo)
    original = core._verificar_merge

    def com_troca(*args, **kwargs):
        original(*args, **kwargs)
        # a janela: o implementador substituiu o review (novo head) depois de o git ser conferido
        con.execute(
            "UPDATE reviews SET head_sha='novo', status='PENDING', claimed_by=NULL,"
            " claim_until=NULL WHERE id=?",
            (r["review"],),
        )

    monkeypatch.setattr(core, "_verificar_merge", com_troca)
    with pytest.raises(ErroBifrost, match="changed"):
        core.submit_review(
            con,
            Path(git(repo, "rev-parse", "--show-toplevel")),
            "c1",
            r["review"],
            "merged",
            agora=T0,
        )
    assert core.status_da_fase(con, "a", T0) != "MERGED"


def test_veredito_nao_vale_se_outro_revisor_assumiu_na_janela(con, repo, monkeypatch):
    _, r = preparar_merge(con, repo)
    original = core._verificar_merge

    def com_troca(*args, **kwargs):
        original(*args, **kwargs)
        con.execute(
            "UPDATE reviews SET claimed_by='c2', claim_until=? WHERE id=?",
            (T0 + 9999, r["review"]),
        )

    monkeypatch.setattr(core, "_verificar_merge", com_troca)
    with pytest.raises(ErroBifrost, match="changed"):
        core.submit_review(con, repo, "c1", r["review"], "merged", agora=T0)
    assert core.status_da_fase(con, "a", T0) != "MERGED"


def test_pedido_novo_nao_derruba_um_review_em_andamento(con, repo):
    fase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    commitar(wt, "b.txt")
    with pytest.raises(ErroBifrost, match="is being reviewed by c1"):
        core.request_review(con, wt, "g1", "novo", "ok", agora=T0 + 5)
    # com a reserva do revisor vencida, o pedido pode substituir o review
    depois = T0 + core.CLAIM_REVIEW_S + 1
    novo = core.request_review(con, wt, "g1", "novo", "ok", agora=depois)
    assert novo["review"] == r["review"] and novo["commits"] == 2


# ── 5. a reserva do revisor também vale na hora de submeter ─────────────────────────────────


def test_revisor_nao_submete_depois_que_a_reserva_expirou(con, repo):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    vencida = T0 + core.CLAIM_REVIEW_S + 1
    with pytest.raises(ErroBifrost, match="expired"):
        core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", agora=vencida)
    # dentro do prazo continua valendo
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="x", agora=T0 + 60)


# ── 3. falha ao criar o worktree não pode deixar a fase reservada ───────────────────────────


def test_start_phase_que_falha_no_git_devolve_a_reserva(con, repo):
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="a", instructions="x",
        base_branch="nao-existe", lane="A",
    )  # fmt: skip
    with pytest.raises(ErroBifrost, match="nao-existe"):
        core.start_phase(con, repo, "g1", "a", agora=T0)
    assert core.status_da_fase(con, "a", T0) == "OPEN"
    assert core.ready_work(con, "g1", T0)["ativas"] == []


def test_start_phase_que_falha_restaura_o_estado_abandonado_anterior(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    depois = T0 + core.LEASE_FASE_S + 1
    assert core.status_da_fase(con, "a", depois) == "ABANDONED"
    con.execute("UPDATE phases SET base_branch='nao-existe' WHERE id='a'")
    # o worktree do agente anterior some, então o git é chamado e falha
    git(repo, "worktree", "remove", "--force", ".claude/worktrees/feat-t-a")
    with pytest.raises(ErroBifrost):
        core.start_phase(con, repo, "g2", "a", agora=depois)
    assert core.status_da_fase(con, "a", depois) == "ABANDONED"
    assert con.execute("SELECT claimed_by FROM phases WHERE id='a'").fetchone()[0] == "g1"


# ── fetch que falha: não confirmar merge contra referência possivelmente velha ───────────────


def quebrar_origin(repo):
    git(repo, "remote", "set-url", "origin", "/caminho/que/nao/existe.git")


def test_merge_nao_e_verificado_quando_o_fetch_falha(con, repo):
    _, r = preparar_merge(con, repo)
    quebrar_origin(repo)
    with pytest.raises(ErroBifrost, match="could not update origin/integ"):
        core.submit_review(con, repo, "c1", r["review"], "merged", agora=T0)
    assert core.status_da_fase(con, "a", T0) == "IN_REVIEW"


def test_mark_merged_tambem_falha_fechado_e_fetch_false_e_decisao_explicita(con, repo):
    fase(con, "a")
    sha = git(repo, "rev-parse", "origin/integ")
    quebrar_origin(repo)
    with pytest.raises(ErroBifrost, match="could not update"):
        core.mark_merged(con, repo, "a", sha)
    core.mark_merged(
        con, repo, "a", sha, fetch=False
    )  # quem pede sem fetch assume a referência local
    assert core.status_da_fase(con, "a", T0) == "MERGED"


def test_start_phase_com_fetch_quebrado_segue_mas_avisa(con, repo):
    fase(con, "a")
    quebrar_origin(repo)
    d = core.start_phase(con, repo, "g1", "a", agora=T0)
    assert "fetch" in d["aviso"] and Path(d["worktree"]).exists()


# ── 2. identidade do banco ──────────────────────────────────────────────────────────────────


def test_repositorios_com_o_mesmo_nome_em_pastas_diferentes_nao_dividem_o_banco(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    repos = []
    for pasta in ("a", "b"):
        r = tmp_path / pasta / "api"
        r.mkdir(parents=True)
        git(r, "init", "-q") if False else core._git(r, "init", "-q")
        repos.append(r)
    pa, pb = core.caminho_estado(repos[0]), core.caminho_estado(repos[1])
    assert pa != pb and pa.parent.name.startswith("api-") and pb.parent.name.startswith("api-")


def test_worktrees_do_mesmo_repositorio_compartilham_o_banco(con, repo, monkeypatch, tmp_path):
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    assert core.caminho_estado(wt) == core.caminho_estado(repo)


# ── concorrência real: a reserva do revisor tem um único vencedor ───────────────────────────


def test_claim_concorrente_tem_um_unico_vencedor(con, repo, tmp_path):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    db = tmp_path / "estado" / "state.db"
    barreira = threading.Barrier(6)
    resultados: list[str] = []

    def disputar(nome: str) -> None:
        c = core.abrir(db)
        try:
            barreira.wait()
            core.claim_review(c, nome, r["review"], T0)
            resultados.append("ok")
        except ErroBifrost:
            resultados.append("recusado")
        finally:
            c.close()

    fios = [threading.Thread(target=disputar, args=(f"c{i}",)) for i in range(6)]
    [f.start() for f in fios]
    [f.join() for f in fios]
    assert sorted(resultados) == ["ok"] + ["recusado"] * 5


def test_veredito_nao_vale_se_a_reserva_venceu_durante_a_verificacao_do_git(con, repo, monkeypatch):
    _, r = preparar_merge(con, repo)
    original = core._verificar_merge

    def vence_no_meio(*args, **kwargs):
        original(*args, **kwargs)
        con.execute("UPDATE reviews SET claim_until=? WHERE id=?", (T0 - 1, r["review"]))

    monkeypatch.setattr(core, "_verificar_merge", vence_no_meio)
    with pytest.raises(ErroBifrost, match="changed"):
        core.submit_review(con, repo, "c1", r["review"], "merged", agora=T0)
    assert core.status_da_fase(con, "a", T0) != "MERGED"
