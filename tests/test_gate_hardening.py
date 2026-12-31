"""The review gate runs once per head, under a deadline and a lock, judged by the base's policy."""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from bifrost import config, core
from bifrost.config import Config, ReviewGate
from bifrost.core import BifrostError
from tests.conftest import commit_file, git
from tests.test_gate_evidence import T0, ask, py, ready, verify

ROOT = Path(__file__).resolve().parent.parent


def script(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(body)
    return f"{sys.executable} {path}"


def holding(tmp_path: Path) -> tuple[str, Path, Path]:
    """A gate command that records each run and waits for `release`."""
    runs, release = tmp_path / "runs", tmp_path / "release"
    command = script(
        tmp_path,
        "hold.py",
        "import pathlib, time\n"
        f"open({str(runs)!r}, 'a').write('run\\n')\n"
        "end = time.monotonic() + 20\n"  # never outlives a failed test
        f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < end:\n"
        "    time.sleep(0.02)\n",
    )
    return command, runs, release


def wait_for(path: Path) -> None:
    end = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.02)


def holder_process(tmp_path: Path, wt: Path, command: str) -> subprocess.Popen[bytes]:
    code = (
        "import sys, pathlib\n"
        "from bifrost import core\n"
        "from bifrost.config import Config, ReviewGate\n"
        "con = core.open_db(sys.argv[1])\n"
        "cfg = Config(review_gate=ReviewGate(verify=(sys.argv[3],)))\n"
        f"core.request_review(con, pathlib.Path(sys.argv[2]), 'g1', 'r', 'ok', now={T0},"
        " config=cfg)\n"
    )
    db = tmp_path / "estado" / "state.db"
    return subprocess.Popen([sys.executable, "-c", code, str(db), str(wt), command], cwd=ROOT)


# ── one gate at a time ───────────────────────────────────────────────────────────────────────


def test_a_second_process_is_refused_while_the_gate_runs(con, repo, tmp_path):
    wt = ready(con, repo)
    command, runs, release = holding(tmp_path)
    holder = holder_process(tmp_path, wt, command)
    try:
        wait_for(runs)
        with pytest.raises(BifrostError) as e:
            ask(con, wt, review_gate=verify(command))
        assert e.value.code == "REVIEW_GATE_BUSY"
    finally:
        release.touch()
        assert holder.wait(30) == 0
    assert runs.read_text() == "run\n"


def test_a_killed_holder_does_not_leave_the_lock_stuck(con, repo, tmp_path):
    wt = ready(con, repo)
    command, runs, release = holding(tmp_path)
    holder = holder_process(tmp_path, wt, command)
    wait_for(runs)
    holder.kill()
    holder.wait()
    release.touch()  # also lets the orphaned command end

    assert ask(con, wt, review_gate=verify(command))["review"]


def test_two_threads_of_one_process_start_one_gate(con, repo, tmp_path):
    wt = ready(con, repo)
    command, runs, release = holding(tmp_path)

    def other() -> None:
        own = core.open_db(tmp_path / "estado" / "state.db")
        ask(own, wt, review_gate=verify(command))
        own.close()

    thread = threading.Thread(target=other)
    thread.start()
    try:
        wait_for(runs)
        with pytest.raises(BifrostError) as e:
            ask(con, wt, review_gate=verify(command))
        assert e.value.code == "REVIEW_GATE_BUSY"
    finally:
        release.touch()
        thread.join(30)
    assert runs.read_text() == "run\n"


# ── the same head ────────────────────────────────────────────────────────────────────────────


def counting(tmp_path: Path) -> tuple[ReviewGate, Path]:
    runs = tmp_path / "count"
    command = script(tmp_path, "c.py", f"open({str(runs)!r}, 'a').write('run\\n')\n")
    return verify(command), runs


def test_the_same_head_returns_the_open_review_without_running_the_gate(con, repo, tmp_path):
    wt = ready(con, repo)
    gate, runs = counting(tmp_path)
    first = ask(con, wt, review_gate=gate)

    again = core.request_review(
        con, wt, "g1", "new summary", "new tests", now=T0, config=Config(review_gate=gate)
    )

    assert again == first
    assert runs.read_text() == "run\n"
    (pending,) = core.list_pending(con, T0)
    assert pending["summary"] == "new summary" and pending["tests"] == "new tests"


def test_a_claimed_review_of_the_same_head_is_refused_without_running_the_gate(con, repo, tmp_path):
    wt = ready(con, repo)
    gate, runs = counting(tmp_path)
    review = ask(con, wt, review_gate=gate)["review"]
    core.claim_review(con, "c2", review, T0)

    with pytest.raises(BifrostError) as e:
        ask(con, wt, review_gate=gate)

    assert e.value.code == "REVIEW_IN_PROGRESS" and runs.read_text() == "run\n"


def test_a_review_sent_back_runs_the_gate_again_on_the_same_head(con, repo, tmp_path):
    wt = ready(con, repo)
    gate, runs = counting(tmp_path)
    ask(con, wt, review_gate=gate)
    con.execute("UPDATE reviews SET verdict='changes_requested', status='DONE'")

    ask(con, wt, review_gate=gate)

    assert runs.read_text() == "run\nrun\n"


# ── deadlines and error codes ────────────────────────────────────────────────────────────────


def refused(con, wt, gate: ReviewGate) -> BifrostError:
    with pytest.raises(BifrostError) as e:
        ask(con, wt, review_gate=gate)
    assert core.list_pending(con, T0) == []
    return e.value


def test_the_total_deadline_covers_all_the_commands(con, repo):
    wt = ready(con, repo)
    nap = py("import time; time.sleep(0.7)")
    started = time.monotonic()

    error = refused(con, wt, ReviewGate(verify=(nap, nap, nap), total_timeout_s=1))

    assert error.code == "REVIEW_GATE_ERROR" and "total_timeout_s" in str(error)
    assert time.monotonic() - started < 6


@pytest.mark.parametrize("where", ["commands", "verify"])
def test_a_command_over_its_own_deadline_is_an_error(con, repo, where):
    wt = ready(con, repo)
    nap = py("import time; time.sleep(30)")
    command = nap + " {files}" if where == "commands" else nap
    gate = ReviewGate(timeout_s=1, extensions=(".txt",), **{where: (command,)})

    error = refused(con, wt, gate)

    assert error.code == "REVIEW_GATE_ERROR" and "timed out" in str(error)


def test_a_missing_command_is_an_error_and_a_failing_one_a_failure(con, repo):
    wt = ready(con, repo)
    missing, failing = "comando-que-nao-existe-xyz", py("raise SystemExit(1)")

    assert refused(con, wt, verify(missing)).code == "REVIEW_GATE_ERROR"
    assert refused(con, wt, verify(failing)).code == "REVIEW_GATE_FAILED"
    # a real failure is not hidden behind a broken command
    assert refused(con, wt, verify(missing, failing)).code == "REVIEW_GATE_FAILED"


def test_no_write_transaction_is_open_while_a_command_runs(con, repo, tmp_path):
    wt = ready(con, repo)
    db = tmp_path / "estado" / "state.db"
    probe = script(
        tmp_path,
        "w.py",
        "import sqlite3\n"
        f"c = sqlite3.connect({str(db)!r}, isolation_level=None, timeout=0)\n"
        "c.execute('BEGIN IMMEDIATE')\nc.execute('ROLLBACK')\n",
    )

    assert ask(con, wt, review_gate=ReviewGate(commands=(probe + " {files}",), verify=(probe,)))


def test_config_reads_the_total_deadline(tmp_path):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[review_gate]\nverify = ["true"]\ntotal_timeout_s = 90\n'
    )
    gate = config.load(tmp_path).review_gate
    assert gate is not None and gate.total_timeout_s == 90
    assert ReviewGate().total_timeout_s is None  # no total limit unless configured


# ── the policy of the base ───────────────────────────────────────────────────────────────────


def on_base(repo: Path, text: str) -> None:
    git(repo, "checkout", "-q", "integ")
    commit_file(repo, ".bifrost/config.toml", text, "config")
    git(repo, "push", "-q", "origin", "integ")
    git(repo, "checkout", "-q", "main")


def test_a_phase_that_edits_the_config_is_judged_by_the_base(con, repo):
    on_base(repo, f"[review_gate]\nverify = [{json.dumps(py('raise SystemExit(1)'))}]\n")
    wt = ready(con, repo)
    commit_file(wt, ".bifrost/config.toml", '[review_gate]\nverify = ["true"]\n')

    with pytest.raises(BifrostError) as e:
        ask(con, wt, review_gate=verify("true"))

    assert e.value.code == "REVIEW_GATE_FAILED"


def test_the_review_records_where_the_policy_came_from(con, repo):
    on_base(repo, 'critical_paths = ["a.txt"]\n')
    wt = ready(con, repo)

    result = ask(con, wt)

    commit = git(repo, "rev-parse", "refs/remotes/origin/integ")
    assert result["criticality"] == "critical"
    assert result["evidence"]["policy"] == {
        "source": "origin",
        "ref": "refs/remotes/origin/integ",
        "commit": commit,
    }


def test_empty_touches_comes_from_the_base(con, repo):
    on_base(repo, 'empty_touches = "allow"\n')
    wt = ready(con, repo, touches=())

    assert ask(con, wt)["review"]


def test_an_uncommitted_config_is_recorded_as_the_checkout_one(con, repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text('[review_gate]\nverify = ["true"]\n')
    wt = ready(con, repo)

    result = ask(con, wt, review_gate=verify("true"))

    assert result["evidence"]["policy"] == {"source": "checkout"}


def test_the_review_stores_what_the_diff_scan_found(con, repo):
    wt = ready(con, repo)
    commit_file(wt, "tests/test_x.py", "import pytest\n\n@pytest.mark.skip\ndef test_x(): ...\n")

    (skip,) = ask(con, wt)["evidence"]["added_skips"]

    assert skip["file"] == "tests/test_x.py"


# ── changed lines ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("language", ["C", "pt_BR.UTF-8"])
def test_the_review_stores_the_changed_lines_in_any_locale(con, repo, monkeypatch, language):
    monkeypatch.setenv("LANG", language)
    monkeypatch.setenv("LC_ALL", language)
    wt = ready(con, repo)  # a.txt: one line
    commit_file(wt, "README.md", "um\ndois\n")  # one line out, two in

    ask(con, wt)

    assert con.execute("SELECT changed_lines FROM reviews").fetchone()[0] == 4


def test_an_older_database_gets_the_column_and_opening_twice_is_harmless(con, repo, tmp_path):
    path = tmp_path / "old.db"
    old = core.open_db(path)
    old.execute("ALTER TABLE reviews DROP COLUMN changed_lines")
    old.close()

    core.open_db(path).close()
    again = core.open_db(path)

    assert "changed_lines" in {r["name"] for r in again.execute("PRAGMA table_info(reviews)")}


# ── the claim before the lock, and commands that cannot be read ─────────────────────────────


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE phases SET claimed_by='g2', claimed_session='other'",
        "UPDATE phases SET dropped_at=1",
    ],
)
def test_a_claim_that_changes_before_the_lock_writes_no_review(con, repo, monkeypatch, change):
    wt = ready(con, repo)
    policy_of = core._review_policy  # pyright: ignore[reportPrivateUsage]

    def meanwhile(*args: Any) -> Any:
        con.execute(change)
        return policy_of(*args)

    monkeypatch.setattr(core, "_review_policy", meanwhile)

    with pytest.raises(BifrostError) as e:
        ask(con, wt)

    assert e.value.code in ("PHASE_RESERVED_BY_OTHER_AGENT", "PHASE_DROPPED")
    assert con.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0


def test_a_command_that_cannot_be_read_is_a_gate_error(con, repo):
    wt = ready(con, repo)
    gate = ReviewGate(commands=('ruff "open {files}',), extensions=(".txt",))

    assert refused(con, wt, gate).code == "REVIEW_GATE_ERROR"


def test_the_stat_is_asked_in_the_c_locale(con, repo, monkeypatch):
    wt = ready(con, repo)
    run = core._git  # pyright: ignore[reportPrivateUsage]
    seen: list[dict[str, str] | None] = []

    def spy(cwd: Path, *args: str, **kw: Any) -> Any:
        if "--shortstat" in args:
            seen.append(kw.get("env"))
        return run(cwd, *args, **kw)

    monkeypatch.setattr(core, "_git", spy)
    ask(con, wt)

    assert seen == [{"LC_ALL": "C"}]
