"""English public surface: new names on every output; the old names still work as input."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core, docscheck, env, log, memory, plan, server, specs, state_mirror
from bifrost.errors import BifrostError
from tests.conftest import phase

# ── front matter ────────────────────────────────────────────────────────────────────────────


def unit_file(tmp_path: Path, extra: str) -> Path:
    file = tmp_path / "ut-1.md"
    file.write_text(f'+++\nid = "x-1"\ntitle = "T"\n{extra}\n+++\n\nbody\n')
    return file


def test_critical_and_plan_file_are_the_front_matter_keys(tmp_path):
    u = plan.read_unit(unit_file(tmp_path, 'critical = true\nplan_file = "docs/p.md"'))
    assert u is not None and u.critical is True and u.plan == "docs/p.md"


def test_critica_and_plano_are_still_read(tmp_path):
    u = plan.read_unit(unit_file(tmp_path, 'critica = true\nplano = "docs/p.md"'))
    assert u is not None and u.critical is True and u.plan == "docs/p.md"


def test_writing_critica_and_critical_together_is_an_error(tmp_path):
    with pytest.raises(BifrostError, match="duplicate field: critical and critica"):
        plan.read_unit(unit_file(tmp_path, "critica = true\ncritical = true"))


def test_docs_check_warns_about_critica_and_plano_with_the_new_name(repo):
    (repo / "docs/plans").mkdir(parents=True)
    (repo / "docs/plans/p.md").write_text(
        '+++\nid = "p"\nkind = "plan"\nstatus = "active"\nowner = "o"\nupdated_at = 2026-01-01\n'
        'critica = true\nplano = "x"\n+++\n'
    )
    rel = docscheck.verify(repo, [])
    deprecated = {f.message for f in rel.findings if f.rule == "deprecated-alias"}
    assert '"critica" is deprecated, use "critical"' in deprecated
    assert '"plano" is deprecated, use "plan_file"' in deprecated


def test_specs_check_names_the_field_the_author_wrote(repo):
    folder = repo / "docs/plans/unidades"
    folder.mkdir(parents=True)
    (folder / "ut-1.md").write_text('+++\nid = "a-1"\ntitle = "T"\ncritica = "yes"\n+++\n')
    rel = specs.verify(repo, folder, [])
    (problem,) = [p for p in rel.problems if p.level == "error"]
    assert problem.field_name == "critica" and "must be true or false" in problem.message
    (folder / "ut-1.md").write_text('+++\nid = "a-1"\ntitle = "T"\ncritical = "yes"\n+++\n')
    (problem,) = specs.verify(repo, folder, []).problems
    assert problem.field_name == "critical"


# ── seed ────────────────────────────────────────────────────────────────────────────────────


def test_seed_document_takes_phases_or_the_old_fases():
    assert core.seed_phases({"phases": [{"id": "a"}]}) == [{"id": "a"}]
    assert core.seed_phases({"fases": [{"id": "a"}]}) == [{"id": "a"}]
    with pytest.raises(BifrostError, match="both"):
        core.seed_phases({"phases": [], "fases": []})
    with pytest.raises(BifrostError, match="no 'phases'"):
        core.seed_phases({})


@pytest.mark.parametrize("key", ["phases", "fases"])
def test_cli_seed_reads_either_key_and_prints_english_keys(repo, tmp_path, capsys, key):
    file = tmp_path / "seed.json"
    file.write_text(json.dumps({key: [{
        "id": "a", "plan": "t", "phase": "a", "slug": "a", "title": "a", "instructions": "x",
        "base_branch": "integ", "touches": ["**"],
    }]}))  # fmt: skip
    assert cli.main(["--repo", str(repo), "--db", str(tmp_path / "s.db"), "seed", str(file)]) == 0
    assert json.loads(capsys.readouterr().out) == {"phases": 1, "merged_verified": []}


# ── severities and criticality ──────────────────────────────────────────────────────────────


def finding(**extra):
    return {"file": "a.py", "line": 1, "problem": "p", "expected": "e", **extra}


@pytest.mark.parametrize(
    ("written", "stored"),
    [("BLOQUEANTE", "BLOCKER"), ("IMPORTANTE", "MAJOR"), ("MENOR", "MINOR"),
     ("BLOCKER", "BLOCKER"), ("MAJOR", "MAJOR"), ("MINOR", "MINOR")],
)  # fmt: skip
def test_severity_is_normalized_on_input(written, stored):
    (checked,) = core._check_findings([finding(severity=written)])  # pyright: ignore
    assert checked["severity"] == stored


def test_invalid_severity_lists_the_english_ones():
    with pytest.raises(BifrostError, match="BLOCKER") as e:
        core._check_findings([finding(severity="HUGE")])  # pyright: ignore
    assert e.value.code == "SEVERITY_INVALID"


@pytest.mark.parametrize("prefix", ["BLOQUEANTE", "BLOCKER", "blocker"])
def test_problem_prefix_in_either_language_is_a_blocker(prefix):
    assert core.finding_severity(finding(problem=f"{prefix}: broken")) == "BLOCKER"
    assert core.finding_severity(finding(problem="MENOR: nit")) == "MINOR"
    assert core.finding_severity(finding(problem="no prefix")) == "MAJOR"


@pytest.mark.parametrize("severity", ["BLOQUEANTE", "IMPORTANTE", "BLOCKER", "MAJOR"])
def test_approved_with_a_severe_finding_is_refused_in_both_languages(repo, severity):
    with pytest.raises(BifrostError, match="BLOCKER/MAJOR") as e:
        core._check_verdict(  # pyright: ignore
            {}, {}, repo, "approved", "", [finding(severity=severity)], False, False
        )  # fmt: skip
    assert e.value.code == "APPROVED_WITH_SEVERE_FINDING"
    core._check_verdict({}, {}, repo, "approved", "", [finding(severity="MENOR")], False, False)  # pyright: ignore


def _stored_review(con, findings: list[dict], criticality: str = "normal") -> int:
    phase(con, "a")
    return con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, criticality, status, verdict, findings, created_at)"
        " VALUES ('a','g1','sha','s','t','[]',1,?,'DONE','changes_requested',?,1.0)",
        (criticality, json.dumps(findings)),
    ).lastrowid


def test_findings_stored_with_old_severities_are_read_as_the_new_ones(con):
    _stored_review(con, [finding(severity="BLOQUEANTE"), finding(severity="MENOR")])
    (message,) = core.inbox(con, "g1")
    assert [f["severity"] for f in message["findings"]] == ["BLOCKER", "MINOR"]
    stats = core.stats(con)["g1"]["findings"]
    assert stats == {"BLOCKER": 1, "MAJOR": 0, "MINOR": 1}


def test_review_stored_as_critica_is_read_as_critical(con):
    review = _stored_review(con, [], criticality="critica")
    con.execute("UPDATE reviews SET status='PENDING', verdict=NULL WHERE id=?", (review,))
    (pending,) = core.list_pending(con)
    assert pending["criticality"] == "critical"
    assert core.export_jsonl(con)[0]["reviews"][0]["criticality"] == "critical"
    with pytest.raises(BifrostError) as e:
        core._check_verdict(  # pyright: ignore
            {"criticality": "critica"}, {}, Path("."), "merged", "", None, False, False
        )  # fmt: skip
    assert e.value.code == "CRITICAL_PHASE_WITHOUT_USER_OK"


# ── environment variables ───────────────────────────────────────────────────────────────────


def test_env_read_prefers_the_new_name_and_falls_back_to_the_old(monkeypatch):
    for name in ("BIFROST_NEW_X", "BIFROST_OLD_X"):
        monkeypatch.delenv(name, raising=False)
    assert env.read("BIFROST_NEW_X", "BIFROST_OLD_X") is None
    assert env.read("BIFROST_NEW_X", "BIFROST_OLD_X", "d") == "d"
    monkeypatch.setenv("BIFROST_OLD_X", "old")
    assert env.read("BIFROST_NEW_X", "BIFROST_OLD_X", "d") == "old"
    monkeypatch.setenv("BIFROST_NEW_X", "new")
    assert env.read("BIFROST_NEW_X", "BIFROST_OLD_X", "d") == "new"


@pytest.mark.parametrize("name", ["BIFROST_QUIET", "BIFROST_SILENCIO"])
def test_log_is_silenced_by_either_variable(monkeypatch, capsys, name):
    monkeypatch.delenv("BIFROST_QUIET")
    log.log("hello")
    assert "hello" in capsys.readouterr().err
    monkeypatch.setenv(name, "1")
    log.log("hello")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("name", ["BIFROST_LOG_FILE", "BIFROST_LOG_ARQUIVO"])
def test_log_file_comes_from_either_variable(monkeypatch, tmp_path, name):
    monkeypatch.delenv("BIFROST_QUIET")
    target = tmp_path / "x.log"
    monkeypatch.setenv(name, str(target))
    log.log("written")
    assert "written" in target.read_text()


def test_the_server_log_file_is_called_server_log(tmp_path):
    assert server.default_log_file(tmp_path).name == "server.log"


# ── files: write the new name, read the old one when the new does not exist ─────────────────


def test_memory_and_state_files_have_english_names():
    assert Path(".bifrost/memory.jsonl") == memory.FILE
    assert Path(".bifrost/memoria.jsonl") == memory.LEGACY_FILE
    assert Path(".bifrost/state.jsonl") == state_mirror.FILE
    assert Path(".bifrost/estado.jsonl") == state_mirror.LEGACY_FILE


def test_memory_reads_the_legacy_file_and_writes_only_the_new_one(con, tmp_path):
    other = core.open_db(tmp_path / "o.db")
    memory.remember(other, "old fact", now=1.0)
    legacy = tmp_path / memory.LEGACY_FILE
    memory.export_jsonl(other, legacy)
    memory.synchronize(con, tmp_path)
    assert [f["text"] for f in memory.facts(con)] == ["old fact"]
    assert (tmp_path / memory.FILE).is_file()
    assert legacy.read_text() == (tmp_path / memory.FILE).read_text()


def test_memory_new_file_wins_when_both_exist(con, tmp_path):
    other = core.open_db(tmp_path / "o.db")
    memory.remember(other, "from legacy", now=1.0)
    memory.export_jsonl(other, tmp_path / memory.LEGACY_FILE)
    memory.remember(con, "from new", now=2.0)
    memory.export_jsonl(con, tmp_path / memory.FILE)
    fresh = core.open_db(tmp_path / "f.db")
    memory.synchronize(fresh, tmp_path)
    assert [f["text"] for f in memory.facts(fresh)] == ["from new"]


def test_state_mirror_read_path_falls_back_to_the_legacy_file(tmp_path):
    assert state_mirror.read_path(tmp_path) == tmp_path / state_mirror.FILE
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / state_mirror.LEGACY_FILE).write_text("")
    assert state_mirror.read_path(tmp_path) == tmp_path / state_mirror.LEGACY_FILE
    (tmp_path / state_mirror.FILE).write_text("")
    assert state_mirror.read_path(tmp_path) == tmp_path / state_mirror.FILE


def test_cli_state_export_writes_the_new_file_and_import_reads_the_old(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    args = ["--repo", str(repo), "--db", str(db), "state"]
    assert cli.main([*args, "export"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "rows": 1,
        "file": str(repo / ".bifrost/state.jsonl"),
    }
    (repo / ".bifrost/state.jsonl").rename(repo / ".bifrost/estado.jsonl")
    other = tmp_path / "o.db"
    assert cli.main(["--repo", str(repo), "--db", str(other), "state", "import"]) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == 1


def test_plan_markers_are_queue_start_and_end():
    assert plan.MARKER_START == "<!-- bifrost:queue:start -->"
    assert plan.MARKER_END == "<!-- bifrost:queue:end -->"


@pytest.mark.parametrize("prefix", ["bifrost:fila", "ponte:fila"])
def test_plan_table_goes_between_old_markers_and_rewrites_them_as_new(tmp_path, prefix):
    md = tmp_path / "p.md"
    md.write_text(f"# P\n<!-- {prefix}:inicio -->\nold\n<!-- {prefix}:fim -->\nafter\n")
    assert plan.write_table(md, "NEW") is True
    assert md.read_text() == (
        "# P\n<!-- bifrost:queue:start -->\nNEW\n<!-- bifrost:queue:end -->\nafter\n"
    )
    assert plan.write_table(md, "NEW") is False


def test_plan_table_header_says_unit(con):
    assert plan.table(con, []).splitlines()[0] == (
        "| State | UT | Title | Lane | Depends on | Unit |"
    )


# ── command line: English flags, Portuguese flags as aliases ────────────────────────────────

ALIASES = [
    (["sync", "push", "--forcar"], ["sync", "push", "--force"], "force", True),
    (["seed", "f", "--sem-fetch"], ["seed", "f", "--no-fetch"], "no_fetch", True),
    (["submit", "1", "--agent", "a", "--verdict", "v", "--sem-fetch"],
     ["submit", "1", "--agent", "a", "--verdict", "v", "--no-fetch"], "no_fetch", True),
    (["merge", "p", "--mensagem", "m"], ["merge", "p", "--message", "m"], "message", "m"),
    (["wait", "--reviews", "--intervalo", "3"], ["wait", "--reviews", "--interval", "3"],
     "interval", 3.0),
    (["watch", "--intervalo", "3"], ["watch", "--interval", "3"], "interval", 3.0),
    (["watch", "--desde", "4"], ["watch", "--since", "4"], "since", 4),
    (["watch", "--uma-vez"], ["watch", "--once"], "once", True),
    (["state", "export", "--arquivo", "f"], ["state", "export", "--file", "f"], "file", "f"),
    (["doctor", "--reparar"], ["doctor", "--repair"], "repair", True),
    (["doctor", "--sondar"], ["doctor", "--probe"], "probe", True),
]  # fmt: skip


@pytest.mark.parametrize(("old", "new", "attr", "value"), ALIASES)
def test_old_flags_are_aliases_of_the_english_ones(old, new, attr, value):
    parser = cli.build_parser()
    assert getattr(parser.parse_args(old), attr) == value
    assert getattr(parser.parse_args(new), attr) == value


def test_grant_round_has_liberar_rodada_as_an_alias():
    parser = cli.build_parser()
    new = parser.parse_args(["grant-round", "a", "--n", "2"])
    old = parser.parse_args(["liberar-rodada", "a", "--n", "2"])
    assert (new.phase, new.n) == (old.phase, old.n) == ("a", 2)


@pytest.mark.parametrize("name", ["grant-round", "liberar-rodada"])
def test_cli_grant_round_prints_english_keys(repo, tmp_path, capsys, name):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    con.close()
    assert cli.main(["--repo", str(repo), "--db", str(db), name, "a"]) == 0
    assert json.loads(capsys.readouterr().out) == {"phase": "a", "cap": 4}


def test_help_texts_have_no_portuguese_words(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["plan", "--help"])
    out = capsys.readouterr().out
    assert "ficha" not in out and "fichas_glob" not in out and "units_glob" in out


def test_submit_review_stores_the_english_severity_for_an_old_one(con, repo):
    from tests.test_core import deliver

    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"])
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested", findings=[finding(severity="BLOQUEANTE")]
    )
    stored = json.loads(con.execute("SELECT findings FROM reviews").fetchone()[0])
    assert [f["severity"] for f in stored] == ["BLOCKER"]
    assert core.stats(con)["g1"]["findings"]["BLOCKER"] == 1


# ── MCP: `wait_for(what="fila")` is still the queue ─────────────────────────────────────────


@pytest.mark.parametrize("what", ["queue", "fila"])
def test_wait_for_accepts_queue_and_the_old_fila(repo, tmp_path, what):
    from tests.test_server import data, run_session
    from tests.test_server import phase as seed_phase

    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [seed_phase("a")])
    con.close()

    async def script(s):
        return data(await s.call_tool("wait_for", {"what": what, "timeout_s": 1}))

    out = run_session(repo, db, "g1", script)
    assert out["found"] is True
    assert [item["phase"] for item in out["data"]] == ["a"]
    assert out["data"][0]["action"] == "start"
