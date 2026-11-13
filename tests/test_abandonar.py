"""`bifrost abandon`: a phase dropped from the plan for good (status DROPPED)."""

import json

import pytest

from bifrost import cli, core, plan, state_mirror
from bifrost.core import BifrostError
from tests.conftest import phase
from tests.test_core import T0, entregar, ids

FORA = T0 + core.PHASE_LEASE_S + 1  # the claim of a phase started at T0 has expired by now


def _dropped(con, phase_id):
    return con.execute(
        "SELECT dropped_at, dropped_reason FROM phases WHERE id=?", (phase_id,)
    ).fetchone()


# ── refusals ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reason", ["", "   \n\t"])
def test_motivo_vazio_ou_so_espacos_e_recusado(con, reason):
    phase(con, "a")
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", reason, now=T0)
    assert e.value.code == "DROP_REASON_REQUIRED"
    assert _dropped(con, "a")["dropped_at"] is None


def test_fase_mesclada_e_recusada(con):
    phase(con, "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "motivo", now=T0)
    assert e.value.code == "PHASE_ALREADY_MERGED"


def test_fase_ja_dropped_e_recusada(con):
    phase(con, "a")
    core.abandon(con, "a", "primeiro motivo", now=T0)
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "outro motivo", now=T0)
    assert e.value.code == "PHASE_ALREADY_DROPPED"
    assert _dropped(con, "a")["dropped_reason"] == "primeiro motivo"


def test_fase_inexistente_e_recusada(con):
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "nao-existe", "motivo", now=T0)
    assert e.value.code == "PHASE_NOT_FOUND"


@pytest.mark.parametrize("stage", ["IN_PROGRESS", "IN_REVIEW", "APPROVED"])
def test_em_andamento_em_revisao_ou_aprovada_e_recusada(con, repo, stage):
    phase(con, "a")
    if stage == "IN_PROGRESS":
        core.start_phase(con, repo, "g1", "a", now=T0)
    else:
        _, r = entregar(con, repo, "g1", "a")  # start, commit and review request
        if stage == "APPROVED":
            core.claim_review(con, "c1", r["review"], T0)
            core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    assert core.phase_status(con, "a", T0) == stage
    with pytest.raises(BifrostError, match=stage) as e:
        core.abandon(con, "a", "motivo", now=T0)
    assert e.value.code == "PHASE_IN_USE"
    assert _dropped(con, "a")["dropped_at"] is None


def test_dependente_vivo_bloqueia_e_lista_quem(con):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    phase(con, "c", blocked_by=["a"])
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "motivo", now=T0)
    assert e.value.code == "PHASE_HAS_DEPENDENTS"
    assert "b" in str(e.value) and "c" in str(e.value)
    assert _dropped(con, "a")["dropped_at"] is None


@pytest.mark.parametrize("dependente_sai", ["dropped", "merged"])
def test_dependente_que_saiu_ou_foi_mesclado_nao_bloqueia(con, dependente_sai):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    if dependente_sai == "dropped":
        core.abandon(con, "b", "fora do plano", now=T0)
    else:
        con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandon(con, "a", "motivo", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


# ── allowed statuses ─────────────────────────────────────────────────────────────────────────


def test_open_e_permitido(con):
    phase(con, "a")
    assert core.abandon(con, "a", "fora", now=T0)["status"] == "DROPPED"


def test_abandoned_reserva_vencida_e_permitido(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert core.phase_status(con, "a", FORA) == "ABANDONED"
    core.abandon(con, "a", "reserva venceu", now=FORA)
    assert core.phase_status(con, "a", FORA) == "DROPPED"


def test_changes_requested_e_permitido(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    core.abandon(con, "a", "não vale mais a pena", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


def test_blocked_e_permitido(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="sem acesso", now=T0)
    core.abandon(con, "a", "fora do plano", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


# ── effects ──────────────────────────────────────────────────────────────────────────────────


def test_dropped_some_do_ready_work_e_nao_pode_iniciar(con, repo):
    phase(con, "a")
    phase(con, "b")
    core.abandon(con, "a", "fora", now=T0)
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    with pytest.raises(BifrostError, match="DROPPED") as e:
        core.start_phase(con, repo, "g1", "a", now=T0)
    assert e.value.code == "PHASE_STATUS_INVALID"


def test_dropped_em_correcao_sai_da_fila_do_implementador(con, repo):
    phase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    assert core.ready_work(con, "g1", T0)["fila"][0]["acao"] == "corrigir"
    core.abandon(con, "a", "fora", now=T0)
    assert core.ready_work(con, "g1", T0)["fila"] == []


def test_dropped_nao_ocupa_raia_nem_arquivos(con, repo):
    phase(con, "a", lane="A", touches=("a.txt",))
    phase(con, "b", lane="A", touches=("a.txt",))
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    assert "lane A occupied by a" in core.ready_work(con, "g2", T0)["aguardando"][0]["motivo"]
    core.abandon(con, "a", "fora", now=T0)
    assert ids(core.ready_work(con, "g2", T0)) == ["b"]


def test_mescladas_do_status_nao_conta_a_dropped(con):
    phase(con, "a")
    phase(con, "b")
    phase(con, "c")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandon(con, "a", "fora", now=T0)
    s = core.status(con, T0)
    assert s["mescladas"] == "1/2"
    assert {f["id"]: f["status"] for f in s["fases"]} == {
        "a": "DROPPED", "b": "MERGED", "c": "OPEN"
    }  # fmt: skip


def test_dependencia_em_dropped_nao_segura_fase_nova(con):
    phase(con, "a")
    core.abandon(con, "a", "fora", now=T0)
    phase(con, "b", blocked_by=["a"])  # o plano ainda cita a dropada: quem depende dela anda
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    assert core.blockers(con, "b", T0) == []


def test_sync_nao_ressuscita_fase_dropped(con, repo, tmp_path):
    fichas_dir = tmp_path / "docs" / "plans" / "unidades"
    fichas_dir.mkdir(parents=True)
    plan_md = tmp_path / "plano.md"
    plan_md.write_text(f"# P\n{plan.MARKER_START}\n{plan.MARKER_END}\n")
    plano_fichas = [("pjc-1", None), ("pjc-2", "pjc-1")]
    for phase_id, dep in plano_fichas:
        extra = f'depende_de = ["{dep}"]\n' if dep else ""
        (fichas_dir / f"ut-{phase_id}.md").write_text(
            f'+++\nid = "{phase_id}"\ntitulo = "{phase_id}"\n{extra}+++\n\ncorpo\n'
        )
    units = plan.read_units(fichas_dir)
    plan.synchronize(con, repo, units, base_branch="integ", plan=str(plan_md))
    core.abandon(con, "pjc-2", "fora", now=T0)
    plan.synchronize(con, repo, units, base_branch="integ", plan=str(plan_md))
    assert core.phase_status(con, "pjc-2", T0) == "DROPPED"
    assert _dropped(con, "pjc-2")["dropped_reason"] == "fora"
    assert "🗑 dropped" in plan.table(con, units, T0)


def test_prune_nao_apaga_dropped_mas_apaga_open_fora_do_plano(con, repo, tmp_path):
    fichas_dir = tmp_path / "docs" / "plans" / "unidades"
    fichas_dir.mkdir(parents=True)
    (fichas_dir / "ut-pjc-1.md").write_text('+++\nid = "pjc-1"\ntitulo = "1"\n+++\n\ncorpo\n')
    (fichas_dir / "ut-pjc-2.md").write_text('+++\nid = "pjc-2"\ntitulo = "2"\n+++\n\ncorpo\n')
    units = plan.read_units(fichas_dir)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    core.upsert_phase(con, "pjc-velha", plan="pjc", phase="velha", slug="v", title="V",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.upsert_phase(con, "pjc-morta", plan="pjc", phase="morta", slug="m", title="M",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.abandon(con, "pjc-morta", "saiu do plano", now=T0)
    pruned = plan.prune(con, units, now=T0)
    assert pruned == ["pjc-velha"]
    ids_no_banco = {r["id"] for r in con.execute("SELECT id FROM phases")}
    assert "pjc-morta" in ids_no_banco
    assert _dropped(con, "pjc-morta")["dropped_reason"] == "saiu do plano"


def test_estado_exporta_e_importa_a_fase_dropped_com_o_motivo(con, repo, tmp_path):
    phase(con, "a")
    phase(con, "b")
    core.abandon(con, "a", "fora do plano", now=T0)
    file_path = tmp_path / "estado.jsonl"
    state_mirror.export_jsonl(con, file_path)
    nova = core.open_db(tmp_path / "outra.db")
    state_mirror.import_jsonl(nova, file_path)
    assert core.phase_status(nova, "a", T0) == "DROPPED"
    assert _dropped(nova, "a")["dropped_reason"] == "fora do plano"
    assert core.phase_status(nova, "b", T0) == "OPEN"


def test_import_de_arquivo_antigo_sem_as_colunas_novas(con, tmp_path):
    phase(con, "a")
    file_path = tmp_path / "estado.jsonl"
    state_mirror.export_jsonl(con, file_path)
    lines = []
    for line in file_path.read_text().splitlines():
        d = json.loads(line)
        d.pop("dropped_at", None)
        d.pop("dropped_reason", None)
        lines.append(json.dumps(d))
    file_path.write_text("\n".join(lines) + "\n")
    nova = core.open_db(tmp_path / "outra.db")
    assert state_mirror.import_jsonl(nova, file_path)["phase"] == 1
    assert core.phase_status(nova, "a", T0) == "OPEN"


def test_bancos_antigos_ganham_as_colunas_novas(tmp_path):
    db = tmp_path / "velho.db"
    con = core.open_db(db)
    con.execute("ALTER TABLE phases DROP COLUMN dropped_reason")
    con.execute("ALTER TABLE phases DROP COLUMN dropped_at")
    con.close()
    con = core.open_db(db)
    columns = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    assert {"dropped_at", "dropped_reason"} <= columns


def test_sem_motivo_a_cli_nem_roda(tmp_path, repo, capsys):
    db = tmp_path / "s.db"
    with pytest.raises(SystemExit) as e:
        cli.main(["--repo", str(repo), "--db", str(db), "abandon", "a"])
    assert e.value.code == 2


def test_cli_abandon_imprime_json_e_recusa_com_codigo_1(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "abandon", "a", "--reason", "fora do plano"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "fase": "a", "status": "DROPPED", "motivo": "fora do plano"
    }  # fmt: skip
    assert cli.main([*base, "abandon", "a", "--reason", "de novo"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("bifrost: ") and "DROPPED" in error
    assert cli.main([*base, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["fases"][0]["status"] == "DROPPED"


def test_request_review_de_fase_dropped_e_recusado(con, repo):
    phase(con, "a")
    wt, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested",
        findings=[{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}], now=T0,
    )  # fmt: skip
    core.abandon(con, "a", "saiu do plano", now=T0)
    reviews = con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "resumo", "make check: ok", now=T0)
    assert e.value.code == "PHASE_DROPPED"
    assert con.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == reviews
