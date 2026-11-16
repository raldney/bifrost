"""`bifrost abandon`: a phase dropped from the plan for good (status DROPPED)."""

import json

import pytest

from bifrost import cli, core, plan, state_mirror
from bifrost.core import BifrostError
from tests.conftest import phase
from tests.test_core import T0, deliver, ids

FORA = T0 + core.PHASE_LEASE_S + 1  # the claim of a phase started at T0 has expired by now


def _dropped(con, phase_id):
    return con.execute(
        "SELECT dropped_at, dropped_reason FROM phases WHERE id=?", (phase_id,)
    ).fetchone()


# ── refusals ─────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("reason", ["", "   \n\t"])
def test_abandon_with_empty_or_blank_reason_is_refused(con, reason):
    phase(con, "a")
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", reason, now=T0)
    assert e.value.code == "DROP_REASON_REQUIRED"
    assert _dropped(con, "a")["dropped_at"] is None


def test_merged_phase_cannot_be_abandoned(con):
    phase(con, "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "reason", now=T0)
    assert e.value.code == "PHASE_ALREADY_MERGED"


def test_already_dropped_phase_is_refused(con):
    phase(con, "a")
    core.abandon(con, "a", "primeiro motivo", now=T0)
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "outro motivo", now=T0)
    assert e.value.code == "PHASE_ALREADY_DROPPED"
    assert _dropped(con, "a")["dropped_reason"] == "primeiro motivo"


def test_nonexistent_phase_is_refused(con):
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "nao-existe", "reason", now=T0)
    assert e.value.code == "PHASE_NOT_FOUND"


@pytest.mark.parametrize("stage", ["IN_PROGRESS", "IN_REVIEW", "APPROVED"])
def test_in_progress_in_review_or_approved_phase_is_refused(con, repo, stage):
    phase(con, "a")
    if stage == "IN_PROGRESS":
        core.start_phase(con, repo, "g1", "a", now=T0)
    else:
        _, r = deliver(con, repo, "g1", "a")  # start, commit and review request
        if stage == "APPROVED":
            core.claim_review(con, "c1", r["review"], T0)
            core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    assert core.phase_status(con, "a", T0) == stage
    with pytest.raises(BifrostError, match=stage) as e:
        core.abandon(con, "a", "reason", now=T0)
    assert e.value.code == "PHASE_IN_USE"
    assert _dropped(con, "a")["dropped_at"] is None


def test_live_dependent_blocks_and_lists_it(con):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    phase(con, "c", blocked_by=["a"])
    with pytest.raises(BifrostError) as e:
        core.abandon(con, "a", "reason", now=T0)
    assert e.value.code == "PHASE_HAS_DEPENDENTS"
    assert "b" in str(e.value) and "c" in str(e.value)
    assert _dropped(con, "a")["dropped_at"] is None


@pytest.mark.parametrize("dependent_exits", ["dropped", "merged"])
def test_dependent_that_left_or_was_merged_does_not_block(con, dependent_exits):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    if dependent_exits == "dropped":
        core.abandon(con, "b", "fora do plano", now=T0)
    else:
        con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandon(con, "a", "reason", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


# ── allowed statuses ─────────────────────────────────────────────────────────────────────────


def test_open_phase_can_be_abandoned(con):
    phase(con, "a")
    assert core.abandon(con, "a", "fora", now=T0)["status"] == "DROPPED"


def test_phase_with_expired_lease_can_be_abandoned(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=T0)
    assert core.phase_status(con, "a", FORA) == "ABANDONED"
    core.abandon(con, "a", "reserva venceu", now=FORA)
    assert core.phase_status(con, "a", FORA) == "DROPPED"


def test_changes_requested_phase_can_be_abandoned(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    core.abandon(con, "a", "não vale mais a pena", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


def test_blocked_phase_can_be_abandoned(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "blocked", notes="sem acesso", now=T0)
    core.abandon(con, "a", "fora do plano", now=T0)
    assert core.phase_status(con, "a", T0) == "DROPPED"


# ── effects ──────────────────────────────────────────────────────────────────────────────────


def test_dropped_phase_leaves_ready_work_and_cannot_start(con, repo):
    phase(con, "a")
    phase(con, "b")
    core.abandon(con, "a", "fora", now=T0)
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    with pytest.raises(BifrostError, match="DROPPED") as e:
        core.start_phase(con, repo, "g1", "a", now=T0)
    assert e.value.code == "PHASE_STATUS_INVALID"


def test_dropped_phase_in_fix_leaves_implementer_queue(con, repo):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    assert core.ready_work(con, "g1", T0)["queue"][0]["action"] == "fix"
    core.abandon(con, "a", "fora", now=T0)
    assert core.ready_work(con, "g1", T0)["queue"] == []


def test_dropped_phase_does_not_occupy_lane_or_files(con, repo):
    phase(con, "a", lane="A", touches=("a.txt",))
    phase(con, "b", lane="A", touches=("a.txt",))
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], "changes_requested", findings=findings,
                       now=T0)  # fmt: skip
    assert "lane A occupied by a" in core.ready_work(con, "g2", T0)["waiting"][0]["reason"]
    core.abandon(con, "a", "fora", now=T0)
    assert ids(core.ready_work(con, "g2", T0)) == ["b"]


def test_merged_status_does_not_count_dropped(con):
    phase(con, "a")
    phase(con, "b")
    phase(con, "c")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='b'")
    core.abandon(con, "a", "fora", now=T0)
    s = core.status(con, T0)
    assert s["merged"] == "1/2"
    assert {f["id"]: f["status"] for f in s["phases"]} == {
        "a": "DROPPED", "b": "MERGED", "c": "OPEN"
    }  # fmt: skip


def test_dependency_on_dropped_phase_is_not_safe_for_new_phase(con):
    phase(con, "a")
    core.abandon(con, "a", "fora", now=T0)
    phase(
        con, "b", blocked_by=["a"]
    )  # the plan still cites the dropped one: whoever depends on it moves on
    assert ids(core.ready_work(con, "g1", T0)) == ["b"]
    assert core.blockers(con, "b", T0) == []


def test_sync_does_not_resurrect_dropped_phase(con, repo, tmp_path):
    cards_dir = tmp_path / "docs" / "plans" / "unidades"
    cards_dir.mkdir(parents=True)
    plan_md = tmp_path / "plano.md"
    plan_md.write_text(f"# P\n{plan.MARKER_START}\n{plan.MARKER_END}\n")
    plan_cards = [("pjc-1", None), ("pjc-2", "pjc-1")]
    for phase_id, dep in plan_cards:
        extra = f'depende_de = ["{dep}"]\n' if dep else ""
        (cards_dir / f"ut-{phase_id}.md").write_text(
            f'+++\nid = "{phase_id}"\ntitulo = "{phase_id}"\n{extra}+++\n\ncorpo\n'
        )
    units = plan.read_units(cards_dir)
    plan.synchronize(con, repo, units, base_branch="integ", plan=str(plan_md))
    core.abandon(con, "pjc-2", "fora", now=T0)
    plan.synchronize(con, repo, units, base_branch="integ", plan=str(plan_md))
    assert core.phase_status(con, "pjc-2", T0) == "DROPPED"
    assert _dropped(con, "pjc-2")["dropped_reason"] == "fora"
    assert "🗑 dropped" in plan.table(con, units, T0)


def test_prune_keeps_dropped_but_deletes_open_phases_outside_plan(con, repo, tmp_path):
    cards_dir = tmp_path / "docs" / "plans" / "unidades"
    cards_dir.mkdir(parents=True)
    (cards_dir / "ut-pjc-1.md").write_text('+++\nid = "pjc-1"\ntitulo = "1"\n+++\n\ncorpo\n')
    (cards_dir / "ut-pjc-2.md").write_text('+++\nid = "pjc-2"\ntitulo = "2"\n+++\n\ncorpo\n')
    units = plan.read_units(cards_dir)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    core.upsert_phase(con, "pjc-velha", plan="pjc", phase="velha", slug="v", title="V",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.upsert_phase(con, "pjc-morta", plan="pjc", phase="morta", slug="m", title="M",
                      instructions="i", base_branch="integ")  # fmt: skip
    core.abandon(con, "pjc-morta", "saiu do plano", now=T0)
    pruned = plan.prune(con, units, now=T0)
    assert pruned == ["pjc-velha"]
    ids_in_db = {r["id"] for r in con.execute("SELECT id FROM phases")}
    assert "pjc-morta" in ids_in_db
    assert _dropped(con, "pjc-morta")["dropped_reason"] == "saiu do plano"


def test_state_export_and_import_keep_dropped_phase_with_reason(con, repo, tmp_path):
    phase(con, "a")
    phase(con, "b")
    core.abandon(con, "a", "fora do plano", now=T0)
    file_path = tmp_path / "estado.jsonl"
    state_mirror.export_jsonl(con, file_path)
    new = core.open_db(tmp_path / "outra.db")
    state_mirror.import_jsonl(new, file_path)
    assert core.phase_status(new, "a", T0) == "DROPPED"
    assert _dropped(new, "a")["dropped_reason"] == "fora do plano"
    assert core.phase_status(new, "b", T0) == "OPEN"


def test_import_of_old_file_without_new_columns(con, tmp_path):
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
    new = core.open_db(tmp_path / "outra.db")
    assert state_mirror.import_jsonl(new, file_path)["phase"] == 1
    assert core.phase_status(new, "a", T0) == "OPEN"


def test_old_dbs_gain_new_columns(tmp_path):
    db = tmp_path / "velho.db"
    con = core.open_db(db)
    con.execute("ALTER TABLE phases DROP COLUMN dropped_reason")
    con.execute("ALTER TABLE phases DROP COLUMN dropped_at")
    con.close()
    con = core.open_db(db)
    columns = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    assert {"dropped_at", "dropped_reason"} <= columns


def test_cli_without_reason_does_not_run(tmp_path, repo, capsys):
    db = tmp_path / "s.db"
    with pytest.raises(SystemExit) as e:
        cli.main(["--repo", str(repo), "--db", str(db), "abandon", "a"])
    assert e.value.code == 2


def test_cli_abandon_prints_json_and_refuses_with_code_1(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    base = ["--repo", str(repo), "--db", str(db)]
    assert cli.main([*base, "abandon", "a", "--reason", "fora do plano"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "phase": "a", "status": "DROPPED", "reason": "fora do plano"
    }  # fmt: skip
    assert cli.main([*base, "abandon", "a", "--reason", "de novo"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("bifrost: ") and "DROPPED" in error
    assert cli.main([*base, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["phases"][0]["status"] == "DROPPED"


def test_request_review_on_dropped_phase_is_refused(con, repo):
    phase(con, "a")
    wt, r = deliver(con, repo, "g1", "a")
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
