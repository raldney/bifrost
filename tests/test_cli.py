import json

import pytest

from bifrost import cli, core
from bifrost.config import Config
from tests.conftest import commit_file, git, merge_

T0 = 1_000_000.0


def run(repo, db, *args):
    return cli.main(["--repo", str(repo), "--db", str(db), *args])


def seed_json(tmp_path, phases):
    file_path = tmp_path / "seed.json"
    file_path.write_text(json.dumps({"phases": phases}))
    return str(file_path)


def phase(phase_id, **kw):
    return {"id": phase_id, "plan": "t", "phase": phase_id, "slug": phase_id, "title": phase_id,
            "instructions": "x", "base_branch": "integ", "touches": ["**"], **kw}  # fmt: skip


def test_seed_status_and_export(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    sha = git(repo, "rev-parse", "origin/integ")
    file_path = seed_json(tmp_path, [phase("a", merged_sha=sha), phase("b", blocked_by=["a"])])
    assert run(repo, db, "seed", file_path) == 0
    assert json.loads(capsys.readouterr().out)["merged_verified"] == ["a"]
    assert run(repo, db, "status") == 0
    assert json.loads(capsys.readouterr().out)["merged"] == "1/2"
    output = tmp_path / "grafo.jsonl"
    assert run(repo, db, "export", "--out", str(output)) == 0
    assert [json.loads(x)["id"] for x in output.read_text().splitlines()] == ["a", "b"]


def test_error_exits_1_with_message_in_stderr(repo, tmp_path, capsys):
    file_path = seed_json(tmp_path, [phase("a", blocked_by=["z"])])
    assert run(repo, tmp_path / "s.db", "seed", file_path) == 1
    assert "depends on 'z'" in capsys.readouterr().err


def test_only_cli_user_ok_allows_critical_merge(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a")])
    d = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "Dockerfile")
    r = core.request_review(
        con, wt, "g1", "r", "ok", now=T0, config=Config(critical_paths=("Dockerfile",))
    )
    assert d["phase"] == "a" and r["criticality"] == "critical"
    merge_(repo, "feat/t-a")
    con.close()
    assert run(repo, db, "claim", str(r["review"]), "--agent", "c1") == 0
    capsys.readouterr()
    sub = ["submit", str(r["review"]), "--agent", "c1", "--verdict", "merged"]
    assert run(repo, db, *sub) == 1 and "user_ok" in capsys.readouterr().err
    assert run(repo, db, *sub, "--user-ok") == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "merged"


def test_parser_requires_repo(monkeypatch, tmp_path):
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    monkeypatch.chdir(tmp_path)  # outside any git repository
    assert cli.main(["--db", str(tmp_path / "s.db"), "status"]) == 1


@pytest.mark.parametrize("command", ["status", "pending"])
def test_read_commands_on_empty_db(repo, tmp_path, command, capsys):
    assert run(repo, tmp_path / "s.db", command) == 0
    assert capsys.readouterr().out.strip() in ("[]", '{\n  "merged": "0/0",\n  "phases": []\n}')


def build_review_critical(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a")])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "Dockerfile")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    merge_(repo, "feat/t-a")
    core.claim_review(con, "c1", r["review"], T0)
    con.execute("UPDATE reviews SET claim_until=? WHERE id=?", (9e12, r["review"]))
    con.close()
    return db, r["review"]


def test_user_ok_without_interactive_terminal_is_refused(repo, tmp_path, capsys, monkeypatch):
    db, review = build_review_critical(repo, tmp_path)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    args = ["submit", str(review), "--agent", "c1", "--verdict", "merged", "--user-ok"]
    assert run(repo, db, *args) == 1
    assert "interactive terminal" in capsys.readouterr().err
    con = core.open_db(db)
    assert core.phase_status(con, "a", 9e11) != "MERGED"


def test_user_ok_with_wrong_confirmation_writes_nothing(repo, tmp_path, capsys, monkeypatch):
    db, review = build_review_critical(repo, tmp_path)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    args = ["submit", str(review), "--agent", "c1", "--verdict", "merged", "--user-ok"]
    assert run(repo, db, *args) == 1
    assert "not confirmed" in capsys.readouterr().err


def build_phase_approved(repo, tmp_path, *, critical):
    """APPROVED phase already merged, with a fake integrar.sh that leaves a trail."""
    db = tmp_path / "m.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("a")])
    core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commit_file(wt, "Dockerfile" if critical else "a.txt")
    cfg = Config(critical_paths=("Dockerfile",))
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    con.close()
    trail = tmp_path / "rastro"
    script = tmp_path / "integrar.sh"
    script.write_text(f'#!/bin/sh\necho "$1 $2" > {trail}\n')
    script.chmod(0o755)
    return db, script, trail


def _merge(repo, db, script, *extra):
    return run(repo, db, "merge", "a", "--script", str(script), *extra)


def test_critical_merge_without_terminal_is_refused(repo, tmp_path, capsys, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    assert _merge(repo, db, script, "--user-ok") == 1
    assert "interactive terminal" in capsys.readouterr().err
    assert not trail.exists()


def test_critical_merge_with_wrong_id_is_refused(repo, tmp_path, capsys, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert _merge(repo, db, script, "--user-ok") == 1
    assert "not confirmed" in capsys.readouterr().err
    assert not trail.exists()


def test_critical_merge_with_terminal_and_right_id_runs_script(repo, tmp_path, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert _merge(repo, db, script, "--user-ok") == 0
    assert trail.exists()


def test_critical_merge_without_user_ok_is_refused(repo, tmp_path, capsys, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    assert _merge(repo, db, script) == 1
    assert "--user-ok" in capsys.readouterr().err
    assert not trail.exists()


def test_non_critical_merge_without_terminal_is_refused_with_own_code(
    repo, tmp_path, capsys, monkeypatch
):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    assert _merge(repo, db, script) == 1
    assert "MERGE_NEEDS_OWNER" in capsys.readouterr().err
    assert not trail.exists()
    assert _events_merge(db) == []


def test_non_critical_merge_with_wrong_id_is_refused(repo, tmp_path, capsys, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert _merge(repo, db, script) == 1
    assert "not confirmed" in capsys.readouterr().err
    assert not trail.exists()
    assert _events_merge(db) == []


def test_non_critical_merge_with_right_id_runs_script_with_env(repo, tmp_path, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    monkeypatch.delenv("BIFROST_MERGE_CONFIRMADO", raising=False)
    script.write_text(f'#!/bin/sh\necho "$BIFROST_MERGE_CONFIRMADO" > {trail}\n')
    assert _merge(repo, db, script) == 0
    con = core.open_db(db)
    review = con.execute("SELECT id FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.close()
    assert trail.read_text().strip() == f"a:{review}"


def test_merge_script_gets_new_and_old_variable_names(repo, tmp_path, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    for name in ("BIFROST_MERGE_CONFIRMED", "BIFROST_MERGE_CONFIRMADO", "BIFROST_PHASE"):
        monkeypatch.delenv(name, raising=False)
    names = ("BIFROST_MERGE_CONFIRMED", "BIFROST_MERGE_CONFIRMADO", "BIFROST_PHASE", "BIFROST_FASE")
    script.write_text("#!/bin/sh\necho " + " ".join(f'"${n}"' for n in names) + f" > {trail}\n")
    assert _merge(repo, db, script) == 0
    con = core.open_db(db)
    review = con.execute("SELECT id FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.close()
    assert trail.read_text().split() == [f"a:{review}", f"a:{review}", "a", "a"]


def test_critical_merge_still_requires_user_ok_with_terminal(repo, tmp_path, capsys, monkeypatch):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert _merge(repo, db, script) == 1
    assert "--user-ok" in capsys.readouterr().err
    assert not trail.exists()


def _events_merge(db):
    con = core.open_db(db)
    try:
        return con.execute(
            "SELECT agent, ref, data FROM events WHERE kind='merge_confirmed'"
        ).fetchall()
    finally:
        con.close()


def test_merge_writes_confirmed_event_only_when_right(repo, tmp_path, monkeypatch):
    db, script, _ = build_phase_approved(repo, tmp_path, critical=False)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    monkeypatch.setattr(cli, "_system_user", lambda: "dono")
    assert _merge(repo, db, script) == 0
    [(agent, ref, data)] = _events_merge(db)
    d = json.loads(data)
    assert (agent, ref, d["tty"]) == ("dono", "a", True)
    assert isinstance(d["review"], int)


def test_refusal_without_terminal_uses_stable_code_merge_needs_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    con = core.open_db(tmp_path / "s.db")
    with pytest.raises(core.BifrostError) as e:
        cli._confirm_human_ok(con, 1, code="MERGE_NEEDS_OWNER")  # pyright: ignore[reportPrivateUsage]
    assert e.value.code == "MERGE_NEEDS_OWNER"


def test_merge_passes_phase_branch_and_base_to_script_via_env(repo, tmp_path, monkeypatch):
    """Branch the script cannot deduce from the suffix: it reads BIFROST_* and does not guess."""
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    script.write_text(
        f'#!/bin/sh\necho "$1|$2|$BIFROST_FASE|$BIFROST_BRANCH|$BIFROST_BASE_BRANCH" > {trail}\n'
    )
    con = core.open_db(db)
    con.execute("UPDATE phases SET branch='feat/cancel-1-1-perfect' WHERE id='a'")
    con.commit()
    base = con.execute("SELECT base_branch FROM phases").fetchone()[0]
    con.close()
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert run(repo, db, "merge", "a", "--script", str(script)) == 0
    suffix, review, phase_id, branch, base_env = trail.read_text().strip().split("|")
    assert (suffix, phase_id, branch, base_env) == (
        "1-1-perfect", "a", "feat/cancel-1-1-perfect", base
    )  # fmt: skip
    assert review.isdigit()


def test_mark_merged_records_work_done_outside_the_flow(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    db = tmp_path / "s.db"
    assert (
        run(repo, db, "seed", seed_json(tmp_path, [phase("a"), phase("b", blocked_by=["a"])])) == 0
    )
    sha = git(repo, "rev-parse", "origin/integ")
    capsys.readouterr()
    assert run(repo, db, "mark-merged", "a", "--sha", sha, "--no-fetch") == 0
    assert json.loads(capsys.readouterr().out) == {"phase": "a", "merged_sha": sha}
    con = core.open_db(db)
    assert core.phase_status(con, "a", T0) == "MERGED"
    assert core.phase_status(con, "b", T0) == "OPEN"  # unblocked


def test_mark_merged_refuses_sha_outside_the_base(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    db = tmp_path / "s.db"
    assert run(repo, db, "seed", seed_json(tmp_path, [phase("a")])) == 0
    git(repo, "checkout", "-q", "-b", "loose")
    commit_file(repo, "loose.txt", "x", "outside the base")
    outside = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    assert run(repo, db, "mark-merged", "a", "--sha", outside, "--no-fetch") == 1
    assert "is not an ancestor" in capsys.readouterr().err
    assert core.phase_status(core.open_db(db), "a", T0) == "OPEN"


def test_mark_merged_refuses_a_dropped_or_merged_phase(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    db = tmp_path / "s.db"
    assert run(repo, db, "seed", seed_json(tmp_path, [phase("a"), phase("b")])) == 0
    sha = git(repo, "rev-parse", "origin/integ")
    assert run(repo, db, "abandon", "b", "--reason", "out of scope") == 0
    assert run(repo, db, "mark-merged", "b", "--sha", sha, "--no-fetch") == 1
    assert "is DROPPED" in capsys.readouterr().err
    assert run(repo, db, "mark-merged", "a", "--sha", sha, "--no-fetch") == 0
    assert run(repo, db, "mark-merged", "a", "--sha", sha, "--no-fetch") == 1
    assert "already merged" in capsys.readouterr().err
