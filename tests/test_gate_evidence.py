"""The review gate's own evidence: `verify`, the unit's `checks`, removed tests and size limits."""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from bifrost import config, core, plan
from bifrost.config import Config, ReviewGate
from bifrost.core import BifrostError
from tests.conftest import commit_file, git, phase

T0 = 1_000_000.0


def py(code: str) -> str:
    return f'{sys.executable} -c "{code}"'


def started(con, repo, phase_id="a", agent="g1", **kw) -> Path:
    return Path(core.start_phase(con, repo, agent, phase_id, now=T0, **kw)["worktree"])


def ready(con, repo, **kw) -> Path:
    """Phase `a`, started, with one commit: a review can be asked for."""
    phase(con, "a", **kw)
    wt = started(con, repo)
    commit_file(wt, "a.txt")
    return wt


def ask(con, wt, **config_keys):
    cfg = Config(**config_keys)
    return core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=cfg)


def verify(*commands: str) -> ReviewGate:
    return ReviewGate(verify=commands)


def upsert(con, checks) -> None:
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="A", instructions="x",
        base_branch="integ", touches=("**",), checks=checks,
    )  # fmt: skip


# ── verify and checks ────────────────────────────────────────────────────────────────────────


def test_a_passing_verify_command_leaves_its_evidence_in_list_pending(con, repo):
    wt = ready(con, repo)
    result = ask(con, wt, review_gate=verify(py("print('3 passed')")))
    (check,) = result["evidence"]["checks"]
    assert check["exit_code"] == 0 and check["tail"] == "3 passed" and check["seconds"] >= 0
    (pending,) = core.list_pending(con, T0)
    assert pending["evidence"]["checks"] == [check]


def test_a_failing_verify_command_refuses_the_request(con, repo):
    wt = ready(con, repo)
    command = py("import sys; print('boom'); sys.exit(3)")
    with pytest.raises(BifrostError, match=r"exit 3") as e:
        ask(con, wt, review_gate=verify(command))
    assert e.value.code == "REVIEW_GATE_FAILED" and "boom" in str(e.value)
    assert core.list_pending(con, T0) == []


def test_the_unit_checks_run_without_a_review_gate(con, repo):
    upsert(con, [py("print('unit ok')")])
    wt = started(con, repo)
    commit_file(wt, "a.txt")
    assert [c["tail"] for c in ask(con, wt)["evidence"]["checks"]] == ["unit ok"]


def test_a_failing_unit_check_refuses_the_request(con, repo):
    upsert(con, [py("raise SystemExit(1)")])
    wt = started(con, repo)
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError) as e:
        ask(con, wt)
    assert e.value.code == "REVIEW_GATE_FAILED" and core.list_pending(con, T0) == []


def test_verify_runs_before_the_checks_of_the_unit(con, repo):
    upsert(con, [py("print('unit')")])
    wt = started(con, repo)
    commit_file(wt, "a.txt")
    result = ask(con, wt, review_gate=verify(py("print('repo')")))
    assert [c["tail"] for c in result["evidence"]["checks"]] == ["repo", "unit"]


def test_the_checks_get_the_environment_of_the_phase(con, repo):
    wt = ready(con, repo)
    show = py("import os; print(os.environ['APP_DB'], os.environ['BIFROST_AGENT'])")
    result = ask(con, wt, review_gate=verify(show), phase_env={"APP_DB": "app_{agent}"})
    assert result["evidence"]["checks"][0]["tail"] == "app_g1 g1"


def test_a_check_does_not_read_the_callers_stdin(con, repo, monkeypatch, tmp_path):
    """The server's stdin is the MCP pipe: a check that reads it would eat the protocol."""
    wt = ready(con, repo)
    secret = tmp_path / "stdin.txt"
    secret.write_text("protocol bytes")
    saved = os.dup(0)
    with secret.open() as f:
        os.dup2(f.fileno(), 0)
        try:
            reader = py("import sys; print(repr(sys.stdin.read()))")
            result = ask(con, wt, review_gate=verify(reader))
        finally:
            os.dup2(saved, 0)
            os.close(saved)
    assert result["evidence"]["checks"][0]["tail"] == "''"


def test_output_that_is_not_utf8_does_not_fail_a_passing_check(con, repo):
    wt = ready(con, repo)
    command = py("import sys; sys.stdout.buffer.write(bytes([255, 254, 111, 107]))")
    (check,) = ask(con, wt, review_gate=verify(command))["evidence"]["checks"]
    assert check["exit_code"] == 0 and check["tail"].endswith("ok")


def test_a_command_that_does_not_exist_refuses_the_request(con, repo):
    wt = ready(con, repo)
    with pytest.raises(BifrostError, match="exit 127"):
        ask(con, wt, review_gate=verify("comando-que-nao-existe-xyz"))


def test_the_review_keeps_the_head_the_checks_ran_on(con, repo):
    """A commit made while the checks run is not covered by their evidence."""
    wt = ready(con, repo)
    before = git(wt, "rev-parse", "HEAD")
    moving = "git commit -q --allow-empty -m late"
    assert ask(con, wt, review_gate=verify(moving))["head_sha"] == before
    assert core.list_pending(con, T0)[0]["head_sha"] == before


def test_asking_again_replaces_the_old_evidence(con, repo):
    wt = ready(con, repo)
    ask(con, wt, review_gate=verify(py("print('old')")))
    commit_file(wt, "a.txt", "y\n")  # the same head would keep what its gate saw
    assert "evidence" not in ask(con, wt)
    assert core.list_pending(con, T0)[0]["evidence"] == {}


@pytest.mark.parametrize("checks", ["true", [""], ["   "], [1], ["ruff {files}"], ['x "open']])
def test_bad_checks_are_refused_on_upsert_and_seed(con, repo, checks):
    with pytest.raises(BifrostError) as e:
        upsert(con, checks)
    assert e.value.code == "INVALID_CHECKS"
    data = {
        "id": "b", "plan": "t", "phase": "b", "slug": "b", "title": "B", "instructions": "x",
        "base_branch": "integ", "checks": checks,
    }  # fmt: skip
    with pytest.raises(BifrostError) as e:
        core.seed(con, repo, [data], fetch=False)
    assert e.value.code == "INVALID_CHECKS"


# ── the unit's `checks` ──────────────────────────────────────────────────────────────────────


def unit_file(tmp_path: Path, checks: str) -> Path:
    path = tmp_path / "ut-1.md"
    path.write_text(f'+++\nid = "p-1"\ntitle = "Um"\ntouches = ["a.txt"]\nchecks = {checks}\n+++\n')
    return path


@pytest.mark.parametrize("checks", ['"pytest -q"', '[""]', '["ruff {files}"]', "[1]"])
def test_a_unit_with_bad_checks_is_refused_by_name(tmp_path, checks):
    with pytest.raises(BifrostError, match=r"ut-1\.md.*checks") as e:
        plan.read_unit(unit_file(tmp_path, checks))
    assert e.value.code == "INVALID_CHECKS"


def test_the_checks_of_a_unit_reach_the_phase(con, repo, tmp_path):
    unit = plan.read_unit(unit_file(tmp_path, '["pytest tests/a"]'))
    assert unit is not None
    plan.synchronize(con, repo, [unit], base_branch="integ", plan="p")
    assert con.execute("SELECT checks FROM phases").fetchone()[0] == '["pytest tests/a"]'
    changed = plan.read_unit(unit_file(tmp_path, '["pytest tests/b"]'))
    assert changed is not None
    result = plan.synchronize(con, repo, [changed], base_branch="integ", plan="p")
    assert result["updated"] == ["p-1"]


# ── removed tests ────────────────────────────────────────────────────────────────────────────


def with_tests_on_base(repo, *names: str) -> None:
    for i, name in enumerate(names):
        body = "".join(f"def test_{i}_{j}(): assert {j} == {j}\n" for j in range(8))
        commit_file(repo, name, body)
    git(repo, "push", "-q", "origin", "HEAD:integ")


def test_a_deleted_test_file_is_reported(con, repo):
    with_tests_on_base(repo, "tests/test_old.py")
    phase(con, "a")
    wt = started(con, repo)
    git(wt, "rm", "-q", "tests/test_old.py")
    git(wt, "commit", "-q", "-m", "drop")
    assert ask(con, wt)["evidence"] == {"removed_tests": ["tests/test_old.py"]}


def test_a_moved_test_is_not_reported_but_one_moved_out_of_the_tests_is(con, repo):
    with_tests_on_base(repo, "tests/test_old.py", "tests/test_gone.py")
    phase(con, "a")
    wt = started(con, repo)
    git(wt, "mv", "tests/test_old.py", "tests/test_new.py")
    (wt / "notes").mkdir()
    git(wt, "mv", "tests/test_gone.py", "notes/gone.txt")
    git(wt, "commit", "-q", "-m", "move")
    assert ask(con, wt)["evidence"] == {"removed_tests": ["tests/test_gone.py"]}


def test_tests_glob_says_what_a_test_is(con, repo):
    with_tests_on_base(repo, "spec/a.py", "tests/test_b.py")
    phase(con, "a")
    wt = started(con, repo)
    git(wt, "rm", "-q", "spec/a.py", "tests/test_b.py")
    git(wt, "commit", "-q", "-m", "drop")
    result = ask(con, wt, review_gate=ReviewGate(tests_glob=("spec/**",)))
    assert result["evidence"] == {"removed_tests": ["spec/a.py"]}


# ── size limits ──────────────────────────────────────────────────────────────────────────────


def test_size_limits_are_off_by_default():
    assert (Config().max_changed_files, Config().max_changed_lines) == (0, 0)


def test_too_many_files_or_lines_refuse_the_review(con, repo):
    phase(con, "a")
    wt = started(con, repo)
    commit_file(wt, "a.txt", "1\n2\n3\n")
    commit_file(wt, "b.txt", "1\n")
    with pytest.raises(BifrostError, match="2 changed files") as e:
        ask(con, wt, max_changed_files=1)
    assert e.value.code == "REVIEW_TOO_LARGE"
    with pytest.raises(BifrostError, match="4 changed lines") as e:
        ask(con, wt, max_changed_lines=3)
    assert e.value.code == "REVIEW_TOO_LARGE"
    assert ask(con, wt, max_changed_files=2, max_changed_lines=4)["commits"] == 2


def test_a_moved_file_adds_no_changed_lines_whatever_the_git_config(con, repo):
    with_tests_on_base(repo, "tests/test_old.py")
    phase(con, "a")
    wt = started(con, repo)
    git(wt, "config", "diff.renames", "false")
    git(wt, "mv", "tests/test_old.py", "tests/test_new.py")
    git(wt, "commit", "-q", "-m", "move")
    assert ask(con, wt, max_changed_lines=1)["commits"] == 1


# ── config ───────────────────────────────────────────────────────────────────────────────────


def write_config(tmp_path: Path, body: str) -> Path:
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(body)
    return tmp_path


def test_the_new_keys_are_read(tmp_path):
    body = (
        "max_changed_files = 40\nmax_changed_lines = 800\n"
        '[review_gate]\nverify = ["pytest -q"]\ntests_glob = ["spec/**"]\n'
    )
    c = config.load(write_config(tmp_path, body))
    assert (c.max_changed_files, c.max_changed_lines) == (40, 800)
    assert c.review_gate is not None
    assert c.review_gate.commands == () and c.review_gate.verify == ("pytest -q",)
    assert c.review_gate.tests_glob == ("spec/**",)


@pytest.mark.parametrize(
    "body",
    [
        "max_changed_files = -1",
        "max_changed_lines = true",
        '[review_gate]\ncwd = "."',
        '[review_gate]\nverify = "pytest"',
        '[review_gate]\nverify = [""]',
        '[review_gate]\nverify = ["pytest {files}"]',
    ],
)
def test_bad_values_of_the_new_keys_are_refused(tmp_path, body):
    with pytest.raises(BifrostError):
        config.load(write_config(tmp_path, body))


# ── a database created before these columns ──────────────────────────────────────────────────


def old_database(tmp_path: Path, repo: Path) -> Path:
    """A database as `main` wrote it (no `checks`, no `evidence`), with a phase and a review."""
    path = tmp_path / "old" / "state.db"
    con = core.open_db(path)
    wt = ready(con, repo)
    ask(con, wt)
    con.execute("ALTER TABLE phases DROP COLUMN checks")
    con.execute("ALTER TABLE reviews DROP COLUMN evidence")
    con.close()
    return path


def test_an_old_database_opens_twice_and_keeps_its_phases_and_reviews(tmp_path, repo):
    path = old_database(tmp_path, repo)
    for _ in range(2):
        con = core.open_db(path)
        assert [r["id"] for r in con.execute("SELECT id FROM phases")] == ["a"]
        (pending,) = core.list_pending(con, T0)
        assert pending["phase"] == "a" and pending["evidence"] == {}
        assert json.loads(con.execute("SELECT checks FROM phases").fetchone()[0]) == []
        con.close()


def test_list_pending_reads_a_database_nothing_migrated(tmp_path, repo):
    con = sqlite3.connect(f"file:{old_database(tmp_path, repo)}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    assert [r["evidence"] for r in core.list_pending(con, T0)] == [{}]
    con.close()


def test_a_commit_made_by_a_check_changes_nothing_the_review_says(con, repo):
    """Files, stat and removed tests describe the commit the review records."""
    with_tests_on_base(repo, "tests/test_old.py")
    phase(con, "a")
    wt = started(con, repo)
    git(wt, "rm", "-q", "tests/test_old.py")
    git(wt, "commit", "-q", "-m", "drop")
    before = git(wt, "rev-parse", "HEAD")
    restore = "git revert --no-edit HEAD"
    result = ask(con, wt, review_gate=verify(restore))
    assert git(wt, "rev-parse", "HEAD") != before
    assert result["head_sha"] == before
    assert result["evidence"]["removed_tests"] == ["tests/test_old.py"]
    assert "8 deletions" in core.list_pending(con, T0)[0]["stat"]
