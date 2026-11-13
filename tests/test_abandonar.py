"""`bifrost abandon`: a phase dropped from the plan for good (status DROPPED)."""

import json

import pytest

from bifrost import cli, core, estado, plano
from bifrost.core import ErroBifrost
from tests.conftest import fase
from tests.test_core import T0, entregar, ids

FORA = T0 + core.LEASE_FASE_S + 1  # the claim of a phase started at T0 has expired by now


def _dropped(con, fid):
    return con.execute(
        "SELECT dropped_at, dropped_reason FROM phases WHERE id=?", (fid,)
    ).fetchone()


# ── refusals ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("motivo", ["", "   \n\t"])
def test_motivo_vazio_ou_so_espacos_e_recusado(con, motivo):
    fase(con, "a")
    with pytest.raises(ErroBifrost) as e:
        core.abandonar(con, "a", motivo, agora=T0)
    assert e.value.codigo == "DROP_REASON_REQUIRED"
    assert _dropped(con, "a")["dropped_at"] is None


def test_fase_mesclada_e_recusada(con):
    fase(con, "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    with pytest.raises(ErroBifrost) as e:
        core.abandonar(con, "a", "motivo", agora=T0)
    assert e.value.codigo == "PHASE_ALREADY_MERGED"


def test_fase_ja_dropped_e_recusada(con):
    fase(con, "a")
    core.abandonar(con, "a", "primeiro motivo", agora=T0)
    with pytest.raises(ErroBifrost) as e:
        core.abandonar(con, "a", "outro motivo", agora=T0)
    assert e.value.codigo == "PHASE_ALREADY_DROPPED"
    assert _dropped(con, "a")["dropped_reason"] == "primeiro motivo"


def test_fase_inexistente_e_recusada(con):
    with pytest.raises(ErroBifrost) as e:
        core.abandonar(con, "nao-existe", "motivo", agora=T0)
    assert e.value.codigo == "PHASE_NOT_FOUND"


@pytest.mark.parametrize("etapa", ["IN_PROGRESS", "IN_REVIEW", "APPROVED"])
def test_em_andamento_em_revisao_ou_aprovada_e_recusada(con, repo, etapa):
    fase(con, "a")
    if etapa == "IN_PROGRESS":
        core.start_phase(con, repo, "g1", "a", agora=T0)
    else:
        _, r = entregar(con, repo, "g1", "a")  # start, commit and review request
        if etapa == "APPROVED":
            core.claim_review(con, "c1", r["review"], T0)
            core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    assert core.status_da_fase(con, "a", T0) == etapa
    with pytest.raises(ErroBifrost, match=etapa) as e:
        core.abandonar(con, "a", "motivo", agora=T0)
    assert e.value.codigo == "PHASE_IN_USE"
    assert _dropped(con, "a")["dropped_at"] is None


def test_dependente_vivo_bloqueia_e_lista_quem(con):
    fase(con, "a")
    fase(con, "b", blocked_by=["a"])
    fase(con, "c", blocked_by=["a"])
    with pytest.raises(ErroBifrost) as e:
        core.abandonar(con, "a", "motivo", agora=T0)
    assert e.value.codigo == "PHASE_HAS_DEPENDENTS"
    assert "b" in str(e.value) and "c" in str(e.value)
    assert _dropped(con, "a")["dropped_at"] is None


@pytest.mark.parametrize("dependente_sai", ["dropped", "merged"])
def test_dependente_que_saiu_ou_foi_mesclado_nao_bloqueia(con, dependente_sai):
    fase(con, "a")
    fase(con, "b", blocked_by=["a"])
    if dependente_sai == "dropped":
        core.abandonar(con, "b", "fora do plano", agora=T0)
    else:
        con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandonar(con, "a", "motivo", agora=T0)
    assert core.status_da_fase(con, "a", T0) == "DROPPED"


# ── allowed statuses ─────────────────────────────────────────────────────────────────────────


def test_open_e_permitido(con):
    fase(con, "a")
    assert core.abandonar(con, "a", "fora", agora=T0)["status"] == "DROPPED"


def test_abandoned_reserva_vencida_e_permitido(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=T0)
    assert core.status_da_fase(con, "a", FORA) == "ABANDONED"
    core.abandonar(con, "a", "reserva venceu", agora=FORA)
    assert core.status_da_fase(con, "a", FORA) == "DROPPED"


def test_changes_requested_e_permitido(con, repo):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=achados,
                       agora=T0)  # fmt: skip
    core.abandonar(con, "a", "não vale mais a pena", agora=T0)
    assert core.status_da_fase(con, "a", T0) == "DROPPED"


def test_blocked_e_permitido(con, repo):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="sem acesso", agora=T0)
    core.abandonar(con, "a", "fora do plano", agora=T0)
    assert core.status_da_fase(con, "a", T0) == "DROPPED"


# ── effects ──────────────────────────────────────────────────────────────────────────────────


def test_dropped_some_do_ready_work_e_nao_pode_iniciar(con, repo):
    fase(con, "a")
    fase(con, "b")
    core.abandonar(con, "a", "fora", agora=T0)
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    with pytest.raises(ErroBifrost, match="DROPPED") as e:
        core.start_phase(con, repo, "g1", "a", agora=T0)
    assert e.value.codigo == "PHASE_STATUS_INVALID"


def test_dropped_em_correcao_sai_da_fila_do_implementador(con, repo):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=achados,
                       agora=T0)  # fmt: skip
    assert core.ready_work(con, "g1", T0)["fila"][0]["acao"] == "corrigir"
    core.abandonar(con, "a", "fora", agora=T0)
    assert core.ready_work(con, "g1", T0)["fila"] == []


def test_dropped_nao_ocupa_raia_nem_arquivos(con, repo):
    fase(con, "a", lane="A", touches=("a.txt",))
    fase(con, "b", lane="A", touches=("a.txt",))
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=achados,
                       agora=T0)  # fmt: skip
    assert "lane A occupied by a" in core.ready_work(con, "g2", T0)["aguardando"][0]["motivo"]
    core.abandonar(con, "a", "fora", agora=T0)
    assert ids(core.ready_work(con, "g2", T0)) == ["b"]


def test_mescladas_do_status_nao_conta_a_dropped(con):
    fase(con, "a")
    fase(con, "b")
    fase(con, "c")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandonar(con, "a", "fora", agora=T0)
    s = core.status(con, T0)
    assert s["mescladas"] == "1/2"
    assert {f["id"]: f["status"] for f in s["fases"]} == {
        "a": "DROPPED", "b": "MERGED", "c": "OPEN"
    }  # fmt: skip


def test_dependencia_em_dropped_nao_segura_fase_nova(con):
    fase(con, "a")
    core.abandonar(con, "a", "fora", agora=T0)
    fase(con, "b", blocked_by=["a"])  # o plano ainda cita a dropada: quem depende dela anda
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    assert core.bloqueios(con, "b", T0) == []


def test_sync_nao_ressuscita_fase_dropped(con, repo, tmp_path):
    fichas_dir = tmp_path / "docs" / "plans" / "unidades"
    fichas_dir.mkdir(parents=True)
    plano_md = tmp_path / "plano.md"
    plano_md.write_text(f"# P\n{plano.MARCA_INICIO}\n{plano.MARCA_FIM}\n")
    plano_fichas = [("pjc-1", None), ("pjc-2", "pjc-1")]
    for fid, dep in plano_fichas:
        extra = f'depende_de = ["{dep}"]\n' if dep else ""
        (fichas_dir / f"ut-{fid}.md").write_text(
            f'+++\nid = "{fid}"\ntitulo = "{fid}"\n{extra}+++\n\ncorpo\n'
        )
    fichas = plano.ler_fichas(fichas_dir)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano=str(plano_md))
    core.abandonar(con, "pjc-2", "fora", agora=T0)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano=str(plano_md))
    assert core.status_da_fase(con, "pjc-2", T0) == "DROPPED"
    assert _dropped(con, "pjc-2")["dropped_reason"] == "fora"
    assert "🗑 dropped" in plano.tabela(con, fichas, T0)


def test_prune_nao_apaga_dropped_mas_apaga_open_fora_do_plano(con, repo, tmp_path):
    fichas_dir = tmp_path / "docs" / "plans" / "unidades"
    fichas_dir.mkdir(parents=True)
    (fichas_dir / "ut-pjc-1.md").write_text('+++\nid = "pjc-1"\ntitulo = "1"\n+++\n\ncorpo\n')
    (fichas_dir / "ut-pjc-2.md").write_text('+++\nid = "pjc-2"\ntitulo = "2"\n+++\n\ncorpo\n')
    fichas = plano.ler_fichas(fichas_dir)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    core.upsert_phase(con, "pjc-velha", plan="pjc", phase="velha", slug="v", title="V",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.upsert_phase(con, "pjc-morta", plan="pjc", phase="morta", slug="m", title="M",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.abandonar(con, "pjc-morta", "saiu do plano", agora=T0)
    apagadas = plano.podar(con, fichas, agora=T0)
    assert apagadas == ["pjc-velha"]
    ids_no_banco = {r["id"] for r in con.execute("SELECT id FROM phases")}
    assert "pjc-morta" in ids_no_banco
    assert _dropped(con, "pjc-morta")["dropped_reason"] == "saiu do plano"


def test_estado_exporta_e_importa_a_fase_dropped_com_o_motivo(con, repo, tmp_path):
    fase(con, "a")
    fase(con, "b")
    core.abandonar(con, "a", "fora do plano", agora=T0)
    arq = tmp_path / "estado.jsonl"
    estado.exportar(con, arq)
    nova = core.abrir(tmp_path / "outra.db")
    estado.importar(nova, arq)
    assert core.status_da_fase(nova, "a", T0) == "DROPPED"
    assert _dropped(nova, "a")["dropped_reason"] == "fora do plano"
    assert core.status_da_fase(nova, "b", T0) == "OPEN"


def test_import_de_arquivo_antigo_sem_as_colunas_novas(con, tmp_path):
    fase(con, "a")
    arq = tmp_path / "estado.jsonl"
    estado.exportar(con, arq)
    linhas = []
    for linha in arq.read_text().splitlines():
        d = json.loads(linha)
        d.pop("dropped_at", None)
        d.pop("dropped_reason", None)
        linhas.append(json.dumps(d))
    arq.write_text("\n".join(linhas) + "\n")
    nova = core.abrir(tmp_path / "outra.db")
    assert estado.importar(nova, arq)["phase"] == 1
    assert core.status_da_fase(nova, "a", T0) == "OPEN"


def test_bancos_antigos_ganham_as_colunas_novas(tmp_path):
    db = tmp_path / "velho.db"
    con = core.abrir(db)
    con.execute("ALTER TABLE phases DROP COLUMN dropped_reason")
    con.execute("ALTER TABLE phases DROP COLUMN dropped_at")
    con.close()
    con = core.abrir(db)
    colunas = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    assert {"dropped_at", "dropped_reason"} <= colunas


def test_sem_motivo_a_cli_nem_roda(tmp_path, repo, capsys):
    db = tmp_path / "s.db"
    with pytest.raises(SystemExit) as e:
        cli.main(["--repo", str(repo), "--db", str(db), "abandon", "a"])
    assert e.value.code == 2


def test_cli_abandon_imprime_json_e_recusa_com_codigo_1(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    fase(con, "a")
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "abandon", "a", "--reason", "fora do plano"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "fase": "a", "status": "DROPPED", "motivo": "fora do plano"
    }  # fmt: skip
    assert cli.main([*base, "abandon", "a", "--reason", "de novo"]) == 1
    erro = capsys.readouterr().err
    assert erro.startswith("bifrost: ") and "DROPPED" in erro
    assert cli.main([*base, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["fases"][0]["status"] == "DROPPED"


def test_request_review_de_fase_dropped_e_recusado(con, repo):
    fase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}], agora=T0,
    )  # fmt: skip
    core.abandonar(con, "a", "saiu do plano", agora=T0)
    reviews = con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "resumo", "make check: ok", agora=T0)
    assert e.value.codigo == "PHASE_DROPPED"
    assert con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == reviews
