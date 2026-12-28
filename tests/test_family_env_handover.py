"""Reviewer family, one slot per running phase, handover and stalled phases."""

import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from bifrost import cli, config, core, state_mirror
from bifrost.config import Config, ReviewGate
from bifrost.core import BifrostError
from tests.conftest import commit_file, phase
from tests.test_contract_mcp import _call, _refused

T0 = 1_000_000.0
MINUTE = 60


def py(code: str) -> str:
    return f'{sys.executable} -c "{code}"'


def start(con, repo, agent="g1", phase_id="a", now=T0, **kw) -> dict[str, Any]:
    return core.start_phase(con, repo, agent, phase_id, now=now, fetch=False, **kw)


def ask(con, repo, agent="g1", phase_id="a", **keys) -> int:
    wt = Path(start(con, repo, agent, phase_id)["worktree"])
    commit_file(wt, f"{phase_id}.txt")
    cfg = Config(**keys)
    return core.request_review(con, wt, agent, "r", "ok", now=T0, config=cfg)["review"]


def apart(con, *ids: str) -> None:
    """Phases whose scopes do not overlap, so they can run at the same time."""
    for phase_id in ids:
        phase(con, phase_id, touches=(f"{phase_id}.txt", f"{phase_id}/**"))


def write_config(repo: Path, body: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(body, encoding="utf-8")


# ── review_other_family ──────────────────────────────────────────────────────────────────────


def test_same_family_is_refused_only_when_the_repository_asks(con, repo):
    phase(con, "a")
    review = ask(con, repo, "claude-1")
    cfg = Config(review_other_family=True)
    with pytest.raises(BifrostError, match="another agent family") as e:
        core.claim_review(con, "claude-2", review, T0, config=cfg)
    assert e.value.code == "REVIEWER_SAME_FAMILY"
    core.claim_review(con, "gemini-1", review, T0, config=cfg)


def test_other_family_is_off_by_default(con, repo):
    phase(con, "a")
    core.claim_review(con, "claude-2", ask(con, repo, "claude-1"), T0)
    assert Config().review_other_family is False


def test_claimable_reviews_leaves_out_what_claim_review_would_refuse(con, repo):
    phase(con, "a")
    ask(con, repo, "claude-1")
    cfg = Config(review_other_family=True)

    def seen(agent, config=None):
        return len(core.claimable_reviews(con, agent, T0, config=config))

    assert (seen(None), seen("claude-1"), seen("claude-2")) == (1, 0, 1)
    assert (seen("claude-2", cfg), seen("gemini-1", cfg)) == (0, 1)


def test_cli_claim_follows_the_repository(con, repo, tmp_path, capsys):
    phase(con, "a")
    review = ask(con, repo, "claude-1")
    write_config(repo, "review_other_family = true\n")
    base = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db")]
    assert cli.main([*base, "claim", "--agent", "claude-2", str(review)]) == 1
    assert "review_other_family" in capsys.readouterr().err


def test_cli_wait_skips_what_the_waiting_agent_cannot_claim(con, repo, tmp_path, capsys):
    phase(con, "a")
    ask(con, repo, "claude-1")
    write_config(repo, "review_other_family = true\n")
    base = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db"), "wait"]
    quick = ["--timeout", "0.3", "--interval", "0.1"]
    for waiting in (["claude-1"], ["claude-2"]):
        assert cli.main([*base, "--reviews", *waiting, *quick]) == 2
    assert cli.main([*base, "--reviews", "--inbox", "claude-2", *quick]) == 2
    assert cli.main([*base, "--reviews", "--ready", "claude-1", *quick]) == 2
    assert "pending_reviews" not in capsys.readouterr().out
    assert cli.main([*base, "--reviews", "gemini-1", *quick]) == 0
    assert "pending_reviews" in capsys.readouterr().out
    assert cli.main([*base, "--reviews", *quick]) == 0  # no agent: any review


def test_tui_claim_follows_the_repository(con, repo, tmp_path):
    actions = pytest.importorskip("bifrost.tui.actions")
    phase(con, "a")
    review = ask(con, repo, "claude-1")
    write_config(repo, "review_other_family = true\n")
    with pytest.raises(BifrostError) as e:
        actions.claim(tmp_path / "estado" / "state.db", "claude-2", review, repo=repo)
    assert e.value.code == "REVIEWER_SAME_FAMILY"


def test_mcp_claim_and_wait_follow_the_repository(con, repo, tmp_path):
    # the server renumbers the ids it is given, so the author takes a number it will not reach
    phase(con, "a")
    review = ask(con, repo, "claude-7")
    db = tmp_path / "estado" / "state.db"
    write_config(repo, "review_other_family = true\n")
    wait = {"what": "reviews", "timeout_s": 1}
    for agent, found in (("claude-1", False), ("gemini-1", True)):
        assert _call(repo, db, agent, "wait_for", wait).structured_content["found"] is found
    refused = _call(repo, db, "claude-1", "claim_review", {"review_id": review})
    _refused(refused, "REVIEWER_SAME_FAMILY", "are both 'claude'")


def test_mcp_status_says_whether_a_phase_is_stalled(repo, tmp_path):
    db = tmp_path / "s.db"
    own = core.open_db(db)
    apart(own, "a")
    start(own, repo, now=time.time())
    own.close()
    (row_,) = _call(repo, db, "c1", "status", {}).structured_content["phases"]
    assert (row_["idle_minutes"], row_["stalled"]) == (0, False)


# ── slots ────────────────────────────────────────────────────────────────────────────────────

ENV = {"PORT": "{slot+3000}", "DB": "app_{phase}_{slot}", "WHO": "{agent}"}


def slot_of(con, phase_id: str) -> int | None:
    return con.execute("SELECT slot FROM phases WHERE id=?", (phase_id,)).fetchone()[0]


def test_each_running_phase_gets_its_own_slot(con, repo):
    apart(con, "a", "b")
    cfg = Config(phase_env=ENV)
    a = start(con, repo, "g1", "a", config=cfg)["env"]
    b = start(con, repo, "g2", "b", config=cfg)["env"]
    assert a == {"BIFROST_AGENT": "g1", "PORT": "3001", "DB": "app_a_1", "WHO": "g1"}
    assert (b["PORT"], b["DB"]) == ("3002", "app_b_2")


@pytest.mark.parametrize("column", ["merged_sha", "dropped_at"])
def test_a_finished_phase_frees_its_slot(con, repo, column):
    apart(con, "a", "b")
    start(con, repo, "g1", "a")
    con.execute(f"UPDATE phases SET {column}=1 WHERE id='a'")
    start(con, repo, "g2", "b")
    assert slot_of(con, "b") == 1


def test_a_returned_phase_keeps_its_slot(con, repo):
    apart(con, "a", "b")
    review = ask(con, repo, "g1", "a")
    core.claim_review(con, "c1", review, T0)
    finding = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
    core.submit_review(con, repo, "c1", review, "changes_requested", findings=[finding], now=T0)
    start(con, repo, "g2", "b")
    assert (slot_of(con, "a"), slot_of(con, "b")) == (1, 2)


def test_a_takeover_keeps_the_slot_even_when_a_lower_one_is_free(con, repo):
    apart(con, "a", "b")
    start(con, repo, "g1", "a")
    start(con, repo, "g2", "b")
    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
    start(con, repo, "g3", "b", now=T0 + 2 * core.PHASE_LEASE_S)
    assert slot_of(con, "b") == 2


def test_two_connections_starting_at_once_get_different_slots(con, repo, tmp_path, monkeypatch):
    """Only the claim races here: two real `git worktree add` can fail on git's own locks."""
    apart(con, "a", "b")
    db = tmp_path / "estado" / "state.db"
    monkeypatch.setattr(core, "_prepare_worktree", lambda *_: (repo, True, None))
    together = threading.Barrier(2)
    errors: list[BaseException] = []

    def run(agent: str, phase_id: str) -> None:
        own = core.open_db(db)
        try:
            together.wait(timeout=10)
            start(own, repo, agent, phase_id)
        except BaseException as e:  # reported by the assert below
            errors.append(e)
        finally:
            own.close()

    pairs = (("g1", "a"), ("g2", "b"))
    threads = [threading.Thread(target=run, args=pair) for pair in pairs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert {slot_of(con, "a"), slot_of(con, "b")} == {1, 2}


def test_a_git_failure_puts_the_slot_back(con, repo):
    apart(con, "a")
    con.execute("UPDATE phases SET branch='bad..name'")
    with pytest.raises(BifrostError):
        start(con, repo)
    assert slot_of(con, "a") is None


def test_the_checks_run_with_the_environment_of_the_phase(con, repo):
    apart(con, "a")
    show = py("import os; print(os.environ['APP_DB'], os.environ['BIFROST_AGENT'])")
    env = {"APP_DB": "app_{slot}_{agent}_{phase}"}
    data = start(con, repo, config=Config(phase_env=env))
    wt = Path(data["worktree"])
    commit_file(wt, "a.txt")
    cfg = Config(review_gate=ReviewGate(verify=(show,)), phase_env=env)
    result = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
    assert data["env"]["APP_DB"] == "app_1_g1_a"
    assert result["evidence"]["checks"][0]["tail"] == "app_1_g1_a g1"


def test_phases_without_a_slot_get_one_before_their_checks_run(con, repo):
    """A phase started before the column existed (or restored from the mirror) has none."""
    apart(con, "a", "b")
    trees = {p: Path(start(con, repo, f"g-{p}", p)["worktree"]) for p in ("a", "b")}
    con.execute("UPDATE phases SET slot=NULL")
    cfg = Config(
        review_gate=ReviewGate(verify=(py("import os; print(os.environ['S'])"),)),
        phase_env={"S": "{slot}"},
    )
    tails = []
    for p, wt in trees.items():
        commit_file(wt, f"{p}.txt")
        result = core.request_review(con, wt, f"g-{p}", "r", "ok", now=T0, config=cfg)
        tails.append(result["evidence"]["checks"][0]["tail"])
    assert tails == ["1", "2"]
    assert (slot_of(con, "a"), slot_of(con, "b")) == (1, 2)


def test_the_slot_stays_out_of_the_mirror_and_a_line_cannot_set_it(con, repo, tmp_path):
    apart(con, "a")
    start(con, repo)
    file = tmp_path / "mirror.jsonl"
    state_mirror.export_jsonl(con, file)
    assert '"slot"' not in file.read_text()
    file.write_text(file.read_text().replace('"t": "phase"', '"slot": 9, "t": "phase"'))
    other = core.open_db(tmp_path / "other.db")
    state_mirror.import_jsonl(other, file)
    assert slot_of(other, "a") is None
    other.close()


def test_an_old_database_opens_twice_with_the_same_result(con, repo, tmp_path):
    apart(con, "a")
    con.execute("ALTER TABLE phases DROP COLUMN slot")
    old = tmp_path / "old.db"
    copy = sqlite3.connect(old)
    con.backup(copy)
    copy.close()
    for _ in range(2):
        opened = core.open_db(old)
        assert slot_of(opened, "a") is None
        assert core.status(opened)["phases"][0]["status"] == "OPEN"
        opened.close()


# ── handover ─────────────────────────────────────────────────────────────────────────────────


def test_a_first_start_and_a_resume_by_the_same_agent_have_no_handover(con, repo):
    apart(con, "a")
    assert "handover" not in start(con, repo, "g1", "a")
    assert "handover" not in start(con, repo, "g1", "a", now=T0 + 2 * core.PHASE_LEASE_S)


def test_taking_a_phase_over_brings_the_previous_agent(con, repo):
    apart(con, "a")
    start(con, repo, "g1", "a")
    taken = start(con, repo, "g2", "a", now=T0 + 2 * core.PHASE_LEASE_S)
    assert taken["handover"] == {"previous_agent": "g1", "reviews": 0}


def test_the_handover_carries_the_last_verdict(con, repo):
    apart(con, "a")
    review = ask(con, repo, "g1", "a")
    core.claim_review(con, "c1", review, T0)
    finding = {"file": "a.txt", "line": 1, "problem": "wrong", "expected": "right"}
    core.submit_review(
        con, repo, "c1", review, "changes_requested", notes="close", findings=[finding], now=T0
    )
    # A returned phase is never ABANDONED by itself: only a superseded row on top of the verdict
    # (what the duplicate-review repair leaves behind) lets another agent start it again.
    con.execute(
        "INSERT INTO reviews(phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " stat, criticality, commits, status, verdict, created_at)"
        " SELECT phase_id, implemented_by, head_sha, summary, tests, changed_files, stat,"
        " criticality, commits, 'SUPERSEDED', 'superseded', created_at FROM reviews WHERE id=?",
        (review,),
    )
    taken = start(con, repo, "g2", "a", now=T0 + 2 * core.PHASE_LEASE_S)
    trail = taken["handover"]
    assert (trail["previous_agent"], trail["reviews"]) == ("g1", 1)
    last = trail["last_review"]
    assert (last["review"], last["reviewer"]) == (review, "c1")
    assert last["verdict"] == "changes_requested"
    assert (last["summary"], last["notes"]) == ("r", "close")
    assert last["findings"][0]["problem"] == "wrong"


# ── stalled ──────────────────────────────────────────────────────────────────────────────────


def row(con, repo, now, **keys) -> dict[str, Any]:
    return core.status(con, now, repo=repo, config=Config(**keys))["phases"][0]


def test_status_flags_a_phase_with_no_commit_past_the_limit(con, repo):
    apart(con, "a")
    t0 = time.time()  # commits carry real time, so the clock here is real too
    start(con, repo, now=t0)
    con.execute("UPDATE phases SET lease_until=?", (t0 + 10_000 * MINUTE,))
    below = row(con, repo, t0 + 59 * MINUTE + 1, stalled_after_minutes=60)
    assert (below["idle_minutes"], below["stalled"]) == (59, False)
    at = row(con, repo, t0 + 60 * MINUTE + 1, stalled_after_minutes=60)
    assert (at["idle_minutes"], at["stalled"]) == (60, True)
    assert "stalled" not in core.status(con, t0)["phases"][0]  # without the repo: not measured


def commit_at(monkeypatch, wt: Path, name: str, when: float) -> None:
    """A commit dated `when`: the fixture's base commit is from now."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{int(when)} +0000")
    commit_file(wt, name)


def test_a_recent_commit_clears_the_stall(con, repo, monkeypatch):
    apart(con, "a")
    t0 = time.time()
    wt = Path(start(con, repo, now=t0)["worktree"])
    con.execute("UPDATE phases SET lease_until=?", (t0 + 10_000 * MINUTE,))
    later = t0 + 120 * MINUTE
    assert row(con, repo, later, stalled_after_minutes=60)["stalled"]
    commit_at(monkeypatch, wt, "a.txt", later - 10 * MINUTE)
    moved = row(con, repo, later, stalled_after_minutes=60)
    assert (moved["idle_minutes"], moved["stalled"]) == (10, False)


def test_cli_status_shows_the_stall(con, repo, tmp_path, capsys, monkeypatch):
    apart(con, "a")
    t0 = time.time() - 30 * MINUTE
    wt = Path(start(con, repo, now=t0)["worktree"])
    commit_at(monkeypatch, wt, "a.txt", t0)
    con.execute("UPDATE phases SET lease_until=?", (time.time() + 9999,))
    write_config(repo, "stalled_after_minutes = 5\n")
    base = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db")]
    assert cli.main([*base, "status"]) == 0
    assert '"stalled": true' in capsys.readouterr().out


# ── configuration ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "body", ['review_other_family = "yes"\n', "stalled_after_minutes = 0\n"]
)
def test_bad_values_are_refused(repo, body):
    write_config(repo, body)
    with pytest.raises(BifrostError):
        config.load(repo)
    assert config.load_or_default(repo) == Config()
