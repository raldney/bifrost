"""`bifrost reconcile` and the queue-versus-git check of `doctor`."""

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from bifrost import cli, connect, core
from tests.conftest import commit_file, git, phase


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "estado" / "state.db"


def merged_outside(con, repo: Path, name: str) -> None:
    """A phase whose work reached `integ` through a `bifrost merge` the queue never saw."""
    phase(con, name)
    branch = con.execute("SELECT branch FROM phases WHERE id=?", (name,)).fetchone()[0]
    git(repo, "checkout", "-q", "-b", branch, "integ")
    commit_file(repo, f"{name}.txt")
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "--no-ff", "-q", "-m", f"merge: {name} ({branch} -> integ)", branch)
    git(repo, "push", "-q", "origin", "integ")
    git(repo, "checkout", "-q", "main")


def merged_sha(db: Path, name: str) -> str | None:
    con = core.open_db(db)
    try:
        return con.execute("SELECT merged_sha FROM phases WHERE id=?", (name,)).fetchone()[0]
    finally:
        con.close()


def state(db: Path) -> tuple[list[tuple], int]:
    """What `reconcile` could change, read back through SQLite (the WAL included)."""
    con = core.open_db(db)
    try:
        phases = con.execute("SELECT id, merged_sha, claimed_by FROM phases ORDER BY id").fetchall()
        events = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return [tuple(r) for r in phases], events
    finally:
        con.close()


def run(repo: Path, db: Path, *args: str) -> int:
    return cli.main(["--repo", str(repo), "--db", str(db), "reconcile", *args])


def terminal(monkeypatch, reply: str | None) -> list[str]:
    prompts: list[str] = []
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: reply is not None)

    def ask(prompt):
        prompts.append(prompt)
        return reply

    monkeypatch.setattr("builtins.input", ask)
    return prompts


def test_the_report_lists_what_git_proves_and_why_not_the_rest(con, repo, db, capsys):
    merged_outside(con, repo, "a")
    phase(con, "b")
    assert run(repo, db) == 0
    report = json.loads(capsys.readouterr().out)
    assert [x["phase"] for x in report["recordable"]] == ["a"]
    assert [(x["phase"], x["reason"]) for x in report["refused"]] == [("b", "not_found")]
    assert report["counts"] == {"recordable": 1, "refused": 1}


def test_the_report_writes_nothing(con, repo, db, capsys):
    merged_outside(con, repo, "a")
    before = state(db)
    assert run(repo, db) == 0 and state(db) == before


def test_apply_without_a_terminal_writes_nothing(con, repo, db, capsys, monkeypatch):
    merged_outside(con, repo, "a")
    prompts = terminal(monkeypatch, None)
    before = state(db), git(repo, "rev-parse", "origin/integ")
    assert run(repo, db, "--apply") == 1
    assert "RECONCILE_NEEDS_OWNER" in capsys.readouterr().err
    assert prompts == [] and (state(db), git(repo, "rev-parse", "origin/integ")) == before


def test_apply_records_after_a_yes(con, repo, db, capsys, monkeypatch):
    merged_outside(con, repo, "a")
    prompts = terminal(monkeypatch, "y")
    assert run(repo, db, "--apply") == 0
    assert "1 phase" in prompts[0] and "a" in prompts[0]
    assert merged_sha(db, "a")
    assert '"recorded": [\n    "a"\n  ]' in capsys.readouterr().out


@pytest.mark.parametrize("reply", ["", "n"])
def test_apply_records_nothing_without_a_yes(con, repo, db, capsys, monkeypatch, reply):
    merged_outside(con, repo, "a")
    terminal(monkeypatch, reply)
    assert run(repo, db, "--apply") == 1
    assert "not confirmed" in capsys.readouterr().err and merged_sha(db, "a") is None


def test_apply_with_nothing_to_record_asks_nothing(con, repo, db, monkeypatch):
    phase(con, "b")
    prompts = terminal(monkeypatch, "y")
    assert run(repo, db, "--apply") == 0 and prompts == []


def test_the_question_names_the_phases_whose_branch_is_ahead(con, repo, db, monkeypatch):
    merged_outside(con, repo, "a")
    branch = con.execute("SELECT branch FROM phases WHERE id='a'").fetchone()[0]
    git(repo, "checkout", "-q", branch)
    commit_file(repo, "later.txt")
    git(repo, "checkout", "-q", "main")
    prompts = terminal(monkeypatch, "n")
    run(repo, db, "--apply")
    assert "left out" in prompts[0]


@pytest.mark.parametrize(("flags", "seen"), [((), 1), (("--no-fetch",), 0)])
def test_reconcile_fetches_unless_told_not_to(con, repo, db, capsys, flags, seen):
    merged_outside(con, repo, "a")
    # this checkout forgets the merge: only a fetch brings it back
    before = git(repo, "rev-parse", "integ^1")
    git(repo, "update-ref", "refs/remotes/origin/integ", before)
    git(repo, "update-ref", "refs/heads/integ", before)
    assert run(repo, db, *flags) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["recordable"] == seen


# ── doctor ───────────────────────────────────────────────────────────────────────────────────


def queue_check(repo: Path, db: Path) -> connect.Check | None:
    checks = connect.diagnose(
        repo, db_path=db, lookup=lambda _c: None, runner=lambda _cmd, _cwd=None: (0, "u")
    )
    return next((x for x in checks if x.name == "queue and git"), None)


def test_doctor_warns_when_git_is_ahead_of_the_queue(con, repo, db):
    merged_outside(con, repo, "a")
    found = queue_check(repo, db)
    assert found and found.ok and found.warning
    assert "a" in found.detail and found.hint == "bifrost reconcile"


def test_doctor_says_how_old_the_last_fetch_is_and_runs_none(con, repo, db):
    phase(con, "b")
    head = repo / ".git" / "FETCH_HEAD"
    assert not head.exists()
    found = queue_check(repo, db)
    assert found and not found.warning and "no fetch recorded" in found.detail
    assert not head.exists()
    head.write_text("")
    then = time.time() - 3 * 86400
    os.utime(head, (then, then))
    found = queue_check(repo, db)
    assert found and "3 days ago" in found.detail and head.stat().st_mtime == pytest.approx(then)


def test_doctor_counts_a_fetch_made_in_a_linked_worktree(con, repo, db, tmp_path):
    phase(con, "b")
    git(repo, "worktree", "add", "-q", str(tmp_path / "integration"), "integ")
    git(tmp_path / "integration", "fetch", "-q", "origin")
    found = queue_check(repo, db)
    assert found and "0 minutes ago" in found.detail


def test_doctor_does_not_agree_about_a_base_it_cannot_read(con, repo, db):
    merged_outside(con, repo, "a")
    phase(con, "b")
    con.execute("UPDATE phases SET base_branch='gone' WHERE id='b'")
    found = queue_check(repo, db)
    assert found and found.warning and "1 phase(s) merged" in found.detail
    assert "cannot compare 1 phase(s)" in found.detail and "b" in found.detail


def test_doctor_survives_a_database_missing_a_later_column(con, repo, db):
    merged_outside(con, repo, "a")
    con.execute("ALTER TABLE phases DROP COLUMN pr_url")
    found = queue_check(repo, db)
    assert found and found.ok and found.warning and "cannot compare" in found.detail


def test_doctor_reads_a_database_it_cannot_judge_without_failing(repo, db):
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)  # an older schema: the columns the report reads are not there
    con.execute("CREATE TABLE phases (id TEXT)")
    con.execute("CREATE TABLE reviews (id, phase_id, status, verdict, created_at)")
    con.commit()
    con.close()
    found = queue_check(repo, db)
    assert found and found.ok and found.warning and "cannot compare" in found.detail
