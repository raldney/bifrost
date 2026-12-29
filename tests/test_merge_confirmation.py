"""What reaches the base is the review and head the owner saw: one merge at a time, re-checked
before the merge and before the push, and recorded whenever the push worked."""

import fcntl
import json
import os
import sys
from contextlib import closing
from pathlib import Path

import pytest

from bifrost import cli, core, merge, owner
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_batch, merge_phase
from bifrost.tui import actions
from tests.conftest import commit_file, git, phase
from tests.test_cli import build_phase_approved
from tests.test_merge_batch import approved, integration, with_check


@pytest.fixture
def ready(repo, tmp_path):
    """Phases `a` and `b` APPROVED on `integ`, the repository as its own integration checkout."""
    db = tmp_path / "c.db"
    with closing(core.open_db(db)) as con:
        for name in "ab":
            phase(con, name, touches=(f"{name}.txt",))
            approved(con, repo, name)
    integration(repo)
    with_check(repo)
    return db


def worktree(repo, name):
    return next((repo / ".claude" / "worktrees").glob(f"*-{name}"))


def another_review(db, name, *, head=None, verdict="approved"):
    """A later review of `name`: a copy of the approved one with another head or verdict."""
    with closing(core.open_db(db)) as con:
        con.execute(
            "CREATE TEMP TABLE t AS SELECT * FROM reviews WHERE phase_id=?"
            " ORDER BY id DESC LIMIT 1",
            (name,),
        )
        con.execute("UPDATE t SET id=NULL, verdict=?", (verdict,))
        if head:
            con.execute("UPDATE t SET head_sha=?", (head,))
        con.execute("UPDATE reviews SET verdict='superseded' WHERE phase_id=?", (name,))
        con.execute("INSERT INTO reviews SELECT * FROM t")


def new_commit_approved(db, repo, name="a"):
    commit_file(worktree(repo, name), f"{name}.txt", "later\n")
    another_review(db, name, head=git(worktree(repo, name), "rev-parse", "HEAD"))


def new_commit(_db, repo, name="a"):
    commit_file(worktree(repo, name), f"{name}.txt", "later\n")


def new_request(db, _repo, name="a"):
    another_review(db, name, verdict=None)


def during_the_question(monkeypatch, change):
    def answer(_prompt):
        change()
        return "y"

    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", answer)


def command(db, repo, *args):
    return cli.main(["--db", str(db), "--repo", str(repo), "merge", *args])


def remote(repo):
    return git(repo, "ls-remote", "origin", "integ").split()[0]


def statuses(db, ids="ab"):
    with closing(core.open_db(db)) as con:
        return [core.phase_status(con, x) for x in ids]


def events(db, kind):
    with closing(core.open_db(db)) as con:
        rows = con.execute("SELECT ref, data FROM events WHERE kind=? ORDER BY id", (kind,))
        return [(r["ref"], json.loads(r["data"])) for r in rows]


# ── between the question and the merge ───────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [("a",), ("--queue",), ("--queue", "--batch")])
def test_a_review_approved_during_the_question_is_not_merged(
    ready, repo, monkeypatch, capsys, args
):
    before = remote(repo)
    during_the_question(monkeypatch, lambda: new_commit_approved(ready, repo))
    assert command(ready, repo, *args) == 1
    assert "what was confirmed changed" in capsys.readouterr().err
    assert remote(repo) == before and statuses(ready)[0] == "APPROVED"


def test_the_panel_passes_what_the_owner_saw(ready, repo, monkeypatch):
    before = remote(repo)
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)

    def ask(_question, _preview):
        new_commit_approved(ready, repo)
        return True

    with pytest.raises(BifrostError) as e:
        actions.merge(ready, repo, "a", ask=ask)
    assert e.value.code == "MERGE_CONFIRMATION_STALE" and remote(repo) == before


@pytest.mark.parametrize("change", [new_commit_approved, new_commit, new_request])
def test_the_project_script_is_not_run_on_something_else(
    repo, tmp_path, monkeypatch, capsys, change
):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    during_the_question(monkeypatch, lambda: change(db, repo))
    assert command(db, repo, "a", "--script", str(script)) == 1
    assert "what was confirmed changed" in capsys.readouterr().err
    assert not Path(trail).exists()


# ── while the merge runs ─────────────────────────────────────────────────────────────────────


def single(con, repo, cfg):
    merge_phase(con, repo, cfg, "a")


def batch(con, repo, cfg):
    merge_batch(con, repo, cfg, ["a", "b"])


both_ways = pytest.mark.parametrize("run", [single, batch])


def checking(code="pass"):
    return Config(merge=MergeCfg(checks=(f'{sys.executable} -c "{code}"',)))


def during_the_checks(monkeypatch, change):
    real = merge._combined_failure
    pending = [change]

    def checks_then_change(checkout, cfg):
        out = real(checkout, cfg)
        if pending:
            pending.pop()()
        return out

    monkeypatch.setattr(merge, "_combined_failure", checks_then_change)


@both_ways
@pytest.mark.parametrize("change", [new_commit, new_request])
def test_nothing_is_pushed_when_the_phase_moves_during_the_checks(
    ready, repo, monkeypatch, run, change
):
    before, head = remote(repo), git(repo, "rev-parse", "HEAD")
    during_the_checks(monkeypatch, lambda: change(ready, repo))
    with closing(core.open_db(ready)) as con, pytest.raises(BifrostError) as e:
        run(con, repo, checking())
    assert e.value.code == "MERGE_CONFIRMATION_STALE"
    assert remote(repo) == before and git(repo, "rev-parse", "HEAD") == head


@both_ways
def test_a_phase_that_moved_before_the_merge_is_not_even_merged(
    ready, repo, tmp_path, monkeypatch, run
):
    real = merge._integration

    def integration_then_request(*args):
        out = real(*args)
        monkeypatch.setattr(merge, "_integration", real)
        new_request(ready, repo)
        return out

    monkeypatch.setattr(merge, "_integration", integration_then_request)
    ran = tmp_path / "ran"
    with closing(core.open_db(ready)) as con, pytest.raises(BifrostError) as e:
        run(con, repo, checking(f"open('{ran}','w')"))
    assert e.value.code == "MERGE_CONFIRMATION_STALE" and not ran.exists()


@both_ways
def test_a_moved_phase_is_not_returned_to_its_author(ready, repo, monkeypatch, run):
    fails_merged = "import os,sys; sys.exit(os.path.exists('a.txt'))"
    during_the_checks(monkeypatch, lambda: new_request(ready, repo))
    with closing(core.open_db(ready)) as con, pytest.raises(BifrostError) as e:
        run(con, repo, checking(fails_merged))
    assert e.value.code == "MERGE_CONFIRMATION_STALE"
    with closing(core.open_db(ready)) as con:
        verdicts = con.execute("SELECT verdict FROM reviews WHERE phase_id='a' ORDER BY id")
        assert [r[0] for r in verdicts] == ["superseded", None]


@both_ways
def test_a_conflicting_phase_that_moved_is_not_returned(ready, repo, monkeypatch, run):
    commit_file(repo, "a.txt", "theirs\n")
    git(repo, "push", "-q", "origin", "integ")
    real = core._git

    def git_then_request(where, *args, **kw):
        out = real(where, *args, **kw)
        if args[:2] == ("merge", "--no-ff"):
            monkeypatch.setattr(core, "_git", real)
            new_request(ready, repo)
        return out

    monkeypatch.setattr(core, "_git", git_then_request)
    with closing(core.open_db(ready)) as con, pytest.raises(BifrostError) as e:
        run(con, repo, checking())
    assert e.value.code == "MERGE_CONFIRMATION_STALE"
    assert statuses(ready)[0] != "CHANGES_REQUESTED"


# ── one merge at a time ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("args", [("a",), ("--queue",)])
def test_a_second_merge_is_refused_before_the_question(ready, repo, monkeypatch, capsys, args):
    before, head = remote(repo), git(repo, "rev-parse", "HEAD")
    asked: list[str] = []
    during_the_question(monkeypatch, lambda: asked.append("?"))
    fd = os.open(repo / ".git" / "bifrost-merge.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert command(ready, repo, *args) == 1
    finally:
        os.close(fd)
    assert "another merge is running" in capsys.readouterr().err
    assert not asked and not events(ready, "merge_confirmed")
    assert remote(repo) == before and git(repo, "rev-parse", "HEAD") == head


def test_the_project_script_waits_its_turn_too(repo, tmp_path, monkeypatch, capsys):
    db, script, trail = build_phase_approved(repo, tmp_path, critical=False)
    during_the_question(monkeypatch, lambda: None)
    fd = os.open(repo / ".git" / "bifrost-merge.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert command(db, repo, "a", "--script", str(script)) == 1
    finally:
        os.close(fd)
    assert "another merge is running" in capsys.readouterr().err
    assert not Path(trail).exists() and not events(db, "merge_confirmed")


@both_ways
def test_a_merge_started_while_one_runs_is_refused(ready, repo, monkeypatch, run):
    refused: list[str] = []

    def second():
        with closing(core.open_db(ready)) as con:
            try:
                merge_phase(con, repo, checking(), "b")
            except BifrostError as e:
                refused.append(e.code)

    during_the_checks(monkeypatch, second)
    with closing(core.open_db(ready)) as con:
        run(con, repo, checking())
    assert refused == ["MERGE_IN_PROGRESS"]


# ── after the push ───────────────────────────────────────────────────────────────────────────


def after_push(monkeypatch, change):
    real = merge._push

    def push_then(checkout, base):
        out = real(checkout, base)
        change()
        return out

    monkeypatch.setattr(merge, "_push", push_then)


@both_ways
def test_a_push_that_cannot_be_verified_is_still_recorded(ready, repo, monkeypatch, run):
    real = core._verify_merge

    def offline(*args, **kw):
        raise BifrostError("could not fetch", code="MERGE_NOT_VERIFIED")

    monkeypatch.setattr(core, "_verify_merge", offline)
    with closing(core.open_db(ready)) as con:
        run(con, repo, checking())
    monkeypatch.setattr(core, "_verify_merge", real)
    assert statuses(ready)[0] == "MERGED"
    decided = dict(events(ready, "review_decided")[-2:])
    assert "could not fetch" in decided["a"]["warning"]


def test_a_phase_that_moved_during_the_push_is_recorded_with_a_warning(ready, repo, monkeypatch):
    after_push(monkeypatch, lambda: new_request(ready, repo))
    with closing(core.open_db(ready)) as con:
        result = merge_phase(con, repo, checking(), "a")
    assert statuses(ready)[0] == "MERGED" and "IN_REVIEW" in result["warning"]
    assert "IN_REVIEW" in events(ready, "review_decided")[-1][1]["warning"]


def test_an_ordinary_merge_records_no_warning(ready, repo):
    with closing(core.open_db(ready)) as con:
        result = merge_phase(con, repo, checking(), "a")
    assert "warning" not in result and "warning" not in events(ready, "review_decided")[-1][1]


def test_a_push_that_origin_took_counts_even_if_git_said_it_failed(ready, repo, monkeypatch):
    real = merge._push

    def lied_to(checkout, base):
        real(checkout, base)
        new_request(ready, repo)
        return "connection reset"

    monkeypatch.setattr(merge, "_push", lied_to)
    with closing(core.open_db(ready)) as con:
        merge_phase(con, repo, checking(), "a")
    assert statuses(ready)[0] == "MERGED"


def test_an_interrupt_in_a_batch_hook_leaves_every_phase_recorded(ready, repo, monkeypatch):
    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "_after_hooks", interrupted)
    with closing(core.open_db(ready)) as con, pytest.raises(KeyboardInterrupt):
        batch(con, repo, checking())
    assert statuses(ready) == ["MERGED", "MERGED"]


# ── critical phases and a local base ahead ───────────────────────────────────────────────────


@pytest.mark.parametrize("args", [("--queue",), ("--queue", "--batch")])
def test_the_queue_never_merges_a_critical_phase(ready, repo, monkeypatch, capsys, args):
    with closing(core.open_db(ready)) as con:
        con.execute("UPDATE phases SET critical=1 WHERE id='a'")
    during_the_question(monkeypatch, lambda: None)
    capsys.readouterr()
    assert command(ready, repo, *args, "--user-ok") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["merged"] == ["b"] and statuses(ready) == ["APPROVED", "MERGED"]
    (skipped,) = result["skipped"]
    assert skipped["phase"] == "a" and "bifrost merge a --user-ok" in skipped["reason"]


@both_ways
def test_a_local_base_ahead_of_origin_is_refused_at_the_start(ready, repo, run):
    before = remote(repo)
    commit_file(repo, "mine.txt", "local\n", "left by a killed run")
    head = git(repo, "rev-parse", "HEAD")
    with closing(core.open_db(ready)) as con, pytest.raises(BifrostError, match="left by") as e:
        run(con, repo, checking())
    assert e.value.code == "MERGE_LOCAL_AHEAD"
    assert git(repo, "rev-parse", "HEAD") == head and remote(repo) == before


# ── interrupted after a refused push, warnings, and the panel's lock ─────────────────────────


@both_ways
def test_an_interrupt_while_checking_a_refused_push_undoes_the_merge(
    ready, repo, monkeypatch, run
):
    head = git(repo, "rev-parse", "HEAD")

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "_push", lambda *_args: "refused")
    monkeypatch.setattr(merge, "_took", interrupted)
    with closing(core.open_db(ready)) as con, pytest.raises(KeyboardInterrupt):
        run(con, repo, checking())
    assert git(repo, "rev-parse", "HEAD") == head and statuses(ready) == ["APPROVED", "APPROVED"]


@pytest.mark.parametrize("args", [("--queue",), ("--queue", "--batch")])
def test_the_queue_reports_a_merge_recorded_with_a_warning(
    ready, repo, monkeypatch, capsys, args
):
    def offline(*_args, **_kw):
        raise BifrostError("could not fetch", code="MERGE_NOT_VERIFIED")

    monkeypatch.setattr(core, "_verify_merge", offline)
    during_the_question(monkeypatch, lambda: None)
    capsys.readouterr()
    assert command(ready, repo, *args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["merged"] == ["a", "b"]
    assert [(x["phase"], x["code"]) for x in result["failed"]] == [
        ("a", "MERGE_WARNING"), ("b", "MERGE_WARNING"),
    ]  # fmt: skip
    assert "could not fetch" in result["failed"][0]["reason"]


def test_the_panel_takes_the_lock_before_asking(ready, repo, monkeypatch):
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)
    asked: list[str] = []
    fd = os.open(repo / ".git" / "bifrost-merge.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BifrostError) as e:
            actions.merge(ready, repo, "a", ask=lambda q, _p: asked.append(q) or True)
    finally:
        os.close(fd)
    assert e.value.code == "MERGE_IN_PROGRESS"
    assert not asked and not events(ready, "merge_confirmed")
