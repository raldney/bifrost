"""A phase never has more than 1 open review + quality gate (`[review_gate]`) in the request."""

import sys
from pathlib import Path

import pytest

from bifrost import config, connect, core
from bifrost.config import Config, ReviewGate
from bifrost.errors import BifrostError
from tests.conftest import commit_file, phase
from tests.test_core import T0, deliver


def open_rows(con, phase_id):
    return [
        r["id"]
        for r in con.execute(
            "SELECT id FROM reviews WHERE phase_id=? AND verdict IS NULL ORDER BY id", (phase_id,)
        )
    ]


def _insert_open(con, phase_id, when):
    """Reproduces an old/inconsistent db: another open review in the same phase."""
    con.execute("DROP INDEX IF EXISTS idx_reviews_um_aberto")
    return con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (phase_id, "g1", "abc", "s", "t", "[]", 1, when),
    ).lastrowid


# ── A: invariant ──────────────────────────────────────────────────────────────────────────


def test_new_db_does_not_accept_two_open_reviews_in_same_phase(con, repo):
    import sqlite3

    phase(con, "a")
    deliver(con, repo, "g1", "a")
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, created_at) VALUES ('a','g1','x','s','t','[]',1,1)"
        )


def test_new_request_with_pending_review_keeps_only_one_open(con, repo):
    phase(con, "a")
    wt, _r1 = deliver(con, repo, "g1", "a")
    commit_file(wt, "b.txt")
    r2 = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert open_rows(con, "a") == [r2["review"]]


def test_new_request_marks_legacy_extra_reviews_superseded_without_deleting(con, repo):
    phase(con, "a")
    wt, _r1 = deliver(con, repo, "g1", "a")
    old = _insert_open(con, "a", T0 - 100)
    commit_file(wt, "b.txt")
    new = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert open_rows(con, "a") == [new["review"]]
    line = con.execute("SELECT status, verdict FROM reviews WHERE id=?", (old,)).fetchone()
    assert (line["status"], line["verdict"]) == ("SUPERSEDED", "superseded")
    assert con.execute("SELECT count(*) FROM reviews").fetchone()[0] == 2  # nothing deleted


def test_new_request_with_review_in_progress_is_refused(con, repo):
    phase(con, "a")
    wt, r1 = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r1["review"], T0)
    commit_file(wt, "b.txt")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert e.value.code == "REVIEW_IN_PROGRESS"
    assert open_rows(con, "a") == [r1["review"]]


@pytest.mark.parametrize("verdict", ["changes_requested", "approved"])
def test_verdict_closes_review(con, repo, verdict):
    phase(con, "a")
    _, r = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], verdict,
                       findings=findings if verdict == "changes_requested" else None, now=T0)  # fmt: skip  # noqa: E501
    assert open_rows(con, "a") == []


def test_new_request_recognizes_author_old_verdicts_in_phase(con, repo):
    """Real cause of 68+76: the changes_requested verdict was never acked and stayed in the inbox
    next to the following review. Requesting again proves the author read the previous one."""
    phase(con, "a")
    wt, r1 = deliver(con, repo, "g1", "a")
    core.claim_review(con, "c1", r1["review"], T0)
    findings = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r1["review"], "changes_requested", findings=findings, now=T0)  # fmt: skip  # noqa: E501
    assert [x["review"] for x in core.inbox(con, "g1", T0)] == [r1["review"]]
    commit_file(wt, "b.txt")
    core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert core.inbox(con, "g1", T0) == []


def test_doctor_flags_phase_with_multiple_open_reviews_and_repair_fixes(con, repo):
    phase(con, "a")
    _, r1 = deliver(con, repo, "g1", "a")
    extra = _insert_open(con, "a", T0 + 5)  # the newest wins
    assert core.phases_with_duplicate_review(con) == {"a": [r1["review"], extra]}
    assert core.repair_open_reviews(con) == {"a": [r1["review"]]}
    assert open_rows(con, "a") == [extra]
    assert core.phases_with_duplicate_review(con) == {}
    assert con.execute("SELECT status FROM reviews WHERE id=?", (r1["review"],)).fetchone()[0] == "SUPERSEDED"  # fmt: skip  # noqa: E501
    # the unique index exists again after the repair
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='idx_reviews_um_aberto'").fetchone()


def test_doctor_verification_on_open_reviews(tmp_path, con, repo):
    phase(con, "a")
    deliver(con, repo, "g1", "a")
    db = Path(con.execute("PRAGMA database_list").fetchone()["file"])
    assert connect._open_reviews(db).ok
    _insert_open(con, "a", T0 + 5)
    v = connect._open_reviews(db)
    assert not v.ok and "a" in v.detail and "doctor --reparar" in v.hint


def test_superseded_review_is_not_pending_nor_phase_status(con, repo):
    phase(con, "a")
    _, _r1 = deliver(con, repo, "g1", "a")
    extra = _insert_open(con, "a", T0 + 5)
    core.repair_open_reviews(con)
    assert [p["review"] for p in core.list_pending(con, T0)] == [extra]
    assert core.phase_status(con, "a", T0) == "IN_REVIEW"


# ── B: quality gate ──────────────────────────────────────────────────────────────────


def _script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body)
    return f"{sys.executable} {p}"


def _gate(tmp_path, **kw):
    # prints the received arguments and fails if any file contains 'RUIM'
    cmd = _script(
        tmp_path,
        "chk.py",
        "import sys,pathlib\n"
        "print('args:', ' '.join(sys.argv[1:]))\n"
        "bad=[a for a in sys.argv[1:] if 'RUIM' in pathlib.Path(a).read_text()]\n"
        "print('E999 problema em', bad) if bad else None\nsys.exit(1 if bad else 0)\n",
    )
    return Config(review_gate=ReviewGate(commands=(cmd + " {files}",), **kw))


def test_without_review_gate_runs_nothing(con, repo, tmp_path):
    phase(con, "a")
    deliver(con, repo, "g1", "a", "x.py")  # config=None


def test_gate_refuses_with_failing_command_and_its_output(con, repo, tmp_path):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "ruim.py", "RUIM\n")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=_gate(tmp_path))
    assert e.value.code == "REVIEW_GATE_FAILED"
    msg = str(e.value)
    assert "chk.py" in msg and "ruim.py" in msg and "E999" in msg
    assert con.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0


def test_gate_passes_when_command_passes_and_receives_only_changed_py(con, repo, tmp_path, capfd):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "bom.py", "ok\n")
    commit_file(wt, "nota.md", "RUIM\n")
    cfg = _gate(tmp_path)
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
    assert r["review"]


def test_gate_does_not_run_without_changed_py(con, repo, tmp_path):
    phase(con, "a")
    # a .md with "RUIM" never reaches the command, which would fail if it did
    deliver(con, repo, "g1", "a", "nota.md", config=_gate(tmp_path))


def test_gate_runs_in_configured_cwd_with_relative_paths(con, repo, tmp_path):
    phase(con, "a")
    cmd = _script(
        tmp_path, "cwd.py",
        "import sys,os\nprint(os.path.basename(os.getcwd()), sys.argv[1:])\nsys.exit(1)\n",
    )  # fmt: skip
    cfg = Config(review_gate=ReviewGate(commands=(cmd + " {files}",), cwd=Path("backend")))
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "backend/pkg/m.py")
    commit_file(wt, "fora/n.py")  # outside the configured cwd: not included
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
    assert "backend ['pkg/m.py']" in str(e.value)


def test_gate_missing_command_refuses_with_clear_message(con, repo):
    phase(con, "a")
    cfg = Config(review_gate=ReviewGate(commands=("comando-que-nao-existe-xyz {files}",)))
    with pytest.raises(BifrostError) as e:
        deliver(con, repo, "g1", "a", "x.py", config=cfg)
    assert e.value.code == "REVIEW_GATE_FAILED" and "comando-que-nao-existe-xyz" in str(e.value)


def test_gate_runs_all_commands_and_lists_each_failure(con, repo, tmp_path):
    phase(con, "a")
    failure = _script(tmp_path, "f.py", "print('SAIDA-%s')\nraise SystemExit(1)\n")
    ok = _script(tmp_path, "o.py", "")
    cfg = Config(review_gate=ReviewGate(commands=(ok + " {files}", failure + " {files}")))
    with pytest.raises(BifrostError) as e:
        deliver(con, repo, "g1", "a", "x.py", config=cfg)
    assert "f.py" in str(e.value) and "SAIDA-%s" in str(e.value) and "o.py" not in str(e.value)


def test_config_reads_review_gate_table(tmp_path):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[review_gate]\ncommands = ["ruff check {files}", "ruff format --check {files}"]\n'
        'cwd = "backend"\nextensions = [".py"]\ntimeout_s = 60\n'
    )
    g = config.load(tmp_path).review_gate
    assert g == ReviewGate(
        commands=("ruff check {files}", "ruff format --check {files}"),
        cwd=Path("backend"), extensions=(".py",), timeout_s=60,
    )  # fmt: skip
    assert config.load(tmp_path / "vazio").review_gate is None


@pytest.mark.parametrize(
    "text",
    [
        "[review_gate]\ncommands = []",
        '[review_gate]\ncommands = "ruff"',
        '[review_gate]\ncommands = ["ruff check"]',  # without {files}
        '[review_gate]\ncommands = ["x {files}"]\ncwd = "../fora"',
        '[review_gate]\ncommands = ["x {files}"]\nextra = 1',
        '[review_gate]\ncommands = ["x {files}"]\ntimeout_s = 0',
    ],
)
def test_config_review_gate_invalid(tmp_path, text):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(text)
    with pytest.raises(BifrostError, match="review_gate"):
        config.load(tmp_path)
