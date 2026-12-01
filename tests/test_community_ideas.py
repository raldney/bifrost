"""Features taken from other tools and from what people report works: evidence of the checks,
size limits, a reviewer of another family, slots, handover, shared paths, expiry of returned
phases, stalled phases and the conflict that goes back to its author."""

import json
import sys
import time
from pathlib import Path

import pytest

from bifrost import cli, config, core, gc, memory, plan, requests
from bifrost.config import Config, ReviewGate
from bifrost.core import BifrostError
from bifrost.merge import merge_phase
from tests import test_native_merge
from tests.conftest import commit_file, git, phase
from tests.test_cli import run
from tests.test_native_merge import BRANCH
from tests.test_native_merge import cfg as merge_cfg

T0 = 1_000_000.0
MINUTE = 60
built = test_native_merge.built  # the fixture: an APPROVED phase and an integration checkout


def started(con, repo, agent, phase_id, **kw):
    data = core.start_phase(con, repo, agent, phase_id, now=kw.pop("now", T0), **kw)
    return repo / data["worktree"].split("/projeto/")[-1], data


def py(code: str) -> str:
    return f'{sys.executable} -c "{code}"'


# ── the checks bifrost runs itself, and what it keeps of them ────────────────────────────────


def test_verify_commands_run_and_their_result_is_kept_with_the_review(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    cfg = Config(review_gate=ReviewGate(verify=(py("print('3 passed')"),)))
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=cfg)
    (check,) = r["evidence"]["checks"]
    assert check["exit_code"] == 0 and check["tail"] == "3 passed"
    (pending,) = core.list_pending(con, T0)
    assert pending["evidence"]["checks"][0]["command"] == check["command"]


def test_the_checks_bifrost_runs_get_the_environment_of_the_phase(con, repo):
    """The suite bifrost runs must use the phase's own ports and names, like the agent's runs."""
    phase(con, "a")
    wt, data = started(
        con, repo, "g1", "a", config=Config(phase_env={"APP_DB": "app_{slot}_{agent}_{phase}"})
    )
    commit_file(wt, "a.txt")
    show = py("import os; print(os.environ['APP_DB'], os.environ['BIFROST_AGENT'])")
    cfg = Config(
        review_gate=ReviewGate(verify=(show,)), phase_env={"APP_DB": "app_{slot}_{agent}_{phase}"}
    )
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=cfg)
    assert r["evidence"]["checks"][0]["tail"] == f"{data['env']['APP_DB']} g1"
    assert data["env"]["APP_DB"] == "app_1_g1_a"


def test_a_failing_verify_command_refuses_the_request(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    cfg = Config(review_gate=ReviewGate(verify=(py("import sys; print('boom'); sys.exit(3)"),)))
    with pytest.raises(BifrostError, match=r"exit 3") as e:
        core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=cfg)
    assert e.value.code == "REVIEW_GATE_FAILED" and "boom" in str(e.value)
    assert core.list_pending(con, T0) == []


def test_the_phase_own_checks_run_without_a_review_gate(con, repo):
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="A", instructions="x", base_branch="integ",
        touches=("**",), checks=[py("print('unit ok')")],
    )  # fmt: skip
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert [c["tail"] for c in r["evidence"]["checks"]] == ["unit ok"]


def test_a_deleted_test_file_is_reported_to_the_reviewer(con, repo):
    commit_file(repo, "tests/test_old.py", "def test_x(): pass\n")
    git(repo, "push", "-q", "origin", "HEAD:integ")
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    git(wt, "rm", "-q", "tests/test_old.py")
    git(wt, "commit", "-q", "-m", "drop")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert r["evidence"] == {"removed_tests": ["tests/test_old.py"]}


def test_a_moved_test_is_not_reported_but_one_moved_out_of_the_tests_is(con, repo):
    body = "".join(f"def test_{i}(): assert {i} == {i}\n" for i in range(8))
    commit_file(repo, "tests/test_old.py", body)
    commit_file(repo, "tests/test_gone.py", body.replace("test_", "test_gone_"))
    git(repo, "push", "-q", "origin", "HEAD:integ")
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    git(wt, "mv", "tests/test_old.py", "tests/test_new.py")
    (wt / "notes").mkdir()
    git(wt, "mv", "tests/test_gone.py", "notes/gone.txt")
    git(wt, "commit", "-q", "-m", "move")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert r["evidence"] == {"removed_tests": ["tests/test_gone.py"]}


def test_a_request_with_nothing_to_report_has_no_evidence(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert "evidence" not in r and core.list_pending(con, T0)[0]["evidence"] == {}


# ── size limits ──────────────────────────────────────────────────────────────────────────────


def test_too_many_files_or_lines_refuse_the_review(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt", "1\n2\n3\n")
    commit_file(wt, "b.txt", "1\n")
    with pytest.raises(BifrostError, match="2 changed files") as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=Config(max_changed_files=1))
    assert e.value.code == "REVIEW_TOO_LARGE"
    with pytest.raises(BifrostError, match="4 changed lines"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=Config(max_changed_lines=3))
    cfg = Config(max_changed_files=2, max_changed_lines=4)
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)["commits"] == 2


# ── a reviewer of another family ─────────────────────────────────────────────────────────────


def test_same_family_cannot_review_when_the_repository_asks_for_another(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "claude-1", "a")
    commit_file(wt, "a.txt")
    review = core.request_review(con, wt, "claude-1", "r", "ok", now=T0)["review"]
    cfg = Config(review_other_family=True)
    with pytest.raises(BifrostError, match="another agent family") as e:
        core.claim_review(con, "claude-2", review, T0, config=cfg)
    assert e.value.code == "REVIEWER_SAME_FAMILY"
    core.claim_review(con, "claude-2", review, T0)  # the default keeps allowing it
    con.execute("UPDATE reviews SET status='PENDING', claimed_by=NULL, claim_until=NULL")
    core.claim_review(con, "gemini-1", review, T0, config=cfg)
    # a name with no number is not a family: it only has to differ from the author
    con.execute("UPDATE reviews SET status='PENDING', claimed_by=NULL, claim_until=NULL")
    core.claim_review(con, "owner", review, T0, config=cfg)


# ── slots: one number per running phase ──────────────────────────────────────────────────────


def test_each_running_phase_gets_its_own_slot_for_ports_and_names(con, repo):
    phase(con, "a", touches=("a/**",))
    phase(con, "b", touches=("b/**",))
    phase(con, "c", touches=("c/**",))
    cfg = Config(phase_env={"PORT": "{slot+3000}", "DB": "app_{phase}_{slot}", "WHO": "{agent}"})
    _, a = started(con, repo, "g1", "a", config=cfg)
    _, b = started(con, repo, "g2", "b", config=cfg)
    assert a["env"] == {"BIFROST_AGENT": "g1", "PORT": "3001", "DB": "app_a_1", "WHO": "g1"}
    assert b["env"]["PORT"] == "3002" and b["env"]["DB"] == "app_b_2"
    # a merged phase frees its number; a phase taken up again keeps its own
    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
    _, c = started(con, repo, "g3", "c", config=cfg)
    assert c["env"]["PORT"] == "3001"
    _, b_again = started(con, repo, "g4", "b", config=cfg, now=T0 + 3600)
    assert b_again["env"]["PORT"] == "3002"


# ── handover: what the next agent gets from the one before ───────────────────────────────────


def test_taking_a_phase_over_brings_the_previous_agent_and_the_last_verdict(con, repo):
    phase(con, "a")
    wt, first = started(con, repo, "g1", "a")
    assert "handover" not in first
    commit_file(wt, "a.txt")
    review = core.request_review(con, wt, "g1", "o que fiz", "ok", now=T0)["review"]
    core.claim_review(con, "c1", review, T0)
    finding = {"file": "a.txt", "line": 1, "problem": "errado", "expected": "certo"}
    core.submit_review(
        con, repo, "c1", review, "changes_requested", notes="quase", findings=[finding], now=T0
    )
    cfg = Config(returned_expiry_minutes=60)
    later = T0 + core.PHASE_LEASE_S + 61 * MINUTE
    _, second = started(con, repo, "g2", "a", config=cfg, now=later)
    trail = second["handover"]
    assert trail["previous_agent"] == "g1" and trail["reviews"] == 1
    assert trail["last_review"]["verdict"] == "changes_requested"
    assert trail["last_review"]["notes"] == "quase"
    assert trail["last_review"]["findings"][0]["problem"] == "errado"


# ── a returned phase nobody comes back for ───────────────────────────────────────────────────


def test_returned_phase_expires_only_when_the_repository_sets_a_limit(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    review = core.request_review(con, wt, "g1", "r", "ok", now=T0)["review"]
    core.claim_review(con, "c1", review, T0)
    finding = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
    core.submit_review(con, repo, "c1", review, "changes_requested", findings=[finding], now=T0)
    lease_end = T0 + core.PHASE_LEASE_S
    cfg = Config(returned_expiry_minutes=30)
    assert core.phase_status(con, "a", lease_end + 29 * MINUTE, config=cfg) == "CHANGES_REQUESTED"
    assert core.phase_status(con, "a", lease_end + 31 * MINUTE, config=cfg) == "ABANDONED"
    assert core.phase_status(con, "a", lease_end + 31 * MINUTE) == "CHANGES_REQUESTED"  # default
    queue = core.ready_work(con, "g2", lease_end + 31 * MINUTE, config=cfg)["queue"]
    assert queue == [{"priority": 2, "action": "take_over", "phase": "a", "title": "Fase a"}]
    # once taken, it is the new agent's phase to fix
    started(con, repo, "g2", "a", config=cfg, now=lease_end + 31 * MINUTE)
    fix = core.ready_work(con, "g2", lease_end + 32 * MINUTE, config=cfg)["queue"]
    assert fix == [{"priority": 1, "action": "fix", "phase": "a", "findings": 1}]


# ── shared paths ─────────────────────────────────────────────────────────────────────────────


def test_shared_paths_do_not_make_two_phases_wait_for_each_other(con, repo):
    phase(con, "a", touches=("src/a/**", "package-lock.json"))
    phase(con, "b", touches=("src/b/**", "package-lock.json"))
    started(con, repo, "g1", "a")
    waiting = core.ready_work(con, "g2", T0)["waiting"]
    assert waiting == [{"phase": "b", "reason": "files contested with a"}]
    cfg = Config(shared_paths=("package-lock.json",))
    assert [x["phase"] for x in core.ready_work(con, "g2", T0, config=cfg)["queue"]] == ["b"]
    started(con, repo, "g2", "b", config=cfg)  # and it can really start


# ── stalled phases ───────────────────────────────────────────────────────────────────────────


def test_status_says_how_long_a_phase_has_gone_without_a_commit(con, repo):
    phase(con, "a")
    t0 = time.time()  # the branch's commits carry real time, so the clock here is real too
    started(con, repo, "g1", "a", now=t0)
    cfg = Config(stalled_after_minutes=60)

    def row(now):
        return core.status(con, now, repo=repo, config=cfg)["phases"][0]

    assert row(t0 + 10 * MINUTE)["idle_minutes"] == 10 and not row(t0 + 10 * MINUTE)["stalled"]
    con.execute("UPDATE phases SET lease_until=?", (t0 + 10_000 * MINUTE,))  # the heartbeat goes on
    late = row(t0 + 90 * MINUTE)
    assert late["status"] == "IN_PROGRESS" and late["idle_minutes"] == 90 and late["stalled"]
    assert "stalled" not in core.status(con, t0)["phases"][0]  # without the repo: not measured


# ── a conflict goes back to the author ───────────────────────────────────────────────────────


def test_merge_conflict_hands_the_phase_back_to_its_author(built, repo):
    con, _, wt, integration_checkout, approved = built
    commit_file(integration_checkout, "a.txt", "outra coisa\n", "conflita")
    git(integration_checkout, "push", "-q", "origin", "staging")
    with pytest.raises(BifrostError, match="went back to g1") as e:
        merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_CONFLICT"
    assert core.phase_status(con, "cancel-1.1") == "CHANGES_REQUESTED"
    verdict = core.inbox(con, "g1")[-1]
    assert verdict["verdict"] == "changes_requested" and verdict["review"] != approved
    assert verdict["findings"][0]["file"] == "a.txt"
    assert "merge conflict with staging" in verdict["findings"][0]["problem"]
    # it is not a round the author lost: the limit of returns still has all its room
    git(wt, "fetch", "-q", "origin", "staging")
    git(wt, "merge", "-q", "-X", "ours", "-m", "resolve", "origin/staging")
    again = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=Config(max_rounds=1))
    assert again["review"] > verdict["review"]


# ── gc ───────────────────────────────────────────────────────────────────────────────────────


def test_gc_removes_the_worktree_and_branch_of_a_merged_phase(built, repo):
    con, _, wt, integration_checkout, _ = built
    merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    assert wt.is_dir()
    dry = gc.collect(con, repo, dry_run=True)
    assert dry["removed"] == [str(wt)] and wt.is_dir()
    done = gc.collect(con, repo)
    assert done["removed"] == [str(wt)] and done["branches"] == [BRANCH] and not wt.exists()
    assert con.execute("SELECT worktree FROM phases").fetchone()[0] is None
    assert BRANCH not in git(repo, "branch", "--list", BRANCH)
    assert gc.collect(con, repo) == {"removed": [], "branches": [], "skipped": [], "dry_run": False}


def test_gc_leaves_a_dirty_worktree_and_a_phase_still_running(built, repo):
    con, _, wt, integration_checkout, _ = built
    assert gc.collect(con, repo)["removed"] == []  # APPROVED: not over yet
    merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    (wt / "rascunho.txt").write_text("não commitado\n")
    result = gc.collect(con, repo)
    assert result["removed"] == [] and wt.is_dir()
    assert result["skipped"][0]["phase"] == "cancel-1.1"
    assert "uncommitted" in result["skipped"][0]["reason"]


def test_gc_deletes_the_branch_of_a_worktree_folder_removed_by_hand(built, repo):
    import shutil

    con, _, wt, integration_checkout, _ = built
    merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    shutil.rmtree(wt)  # git still thinks the branch is checked out there
    assert gc.collect(con, repo)["branches"] == [BRANCH]
    assert BRANCH not in git(repo, "branch", "--list", BRANCH)


def test_gc_says_when_git_refused_a_branch_and_tries_it_again(built, repo):
    con, _, wt, integration_checkout, _ = built
    merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    con.execute("UPDATE phases SET worktree=NULL")  # bifrost lost track; git did not
    refused = gc.collect(con, repo)
    assert refused["branches"] == [] and BRANCH in git(repo, "branch", "--list", BRANCH)
    assert refused["skipped"][0]["phase"] == "cancel-1.1"
    assert refused["skipped"][0]["reason"].startswith(f"branch {BRANCH}: ")
    git(repo, "worktree", "remove", str(wt))
    assert gc.collect(con, repo)["branches"] == [BRANCH]
    assert BRANCH not in git(repo, "branch", "--list", BRANCH)


# ── merge --queue ────────────────────────────────────────────────────────────────────────────


def approve(con, repo, phase_id, file):
    data = core.start_phase(con, repo, "g1", phase_id, now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, file, "feito\n")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)


@pytest.fixture
def two_approved(repo, tmp_path, monkeypatch):
    db = tmp_path / "q.db"
    con = core.open_db(db)
    phase(con, "a", touches=("a.txt",), priority=2)
    phase(con, "b", touches=("b.txt",), priority=1)
    approve(con, repo, "a", "a.txt")
    approve(con, repo, "b", "b.txt")
    con.close()
    # the repository is its own integration checkout here: the worktrees folder is not a change
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n")
    git(repo, "checkout", "-q", "integ")
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    return db


def test_merge_queue_merges_every_approved_phase_after_one_answer(two_approved, repo, monkeypatch):
    asked: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    assert run(repo, two_approved, "merge", "--queue") == 0
    assert len(asked) == 1 and "in this order: b, a" in asked[0]  # priority first
    con = core.open_db(two_approved)
    assert [core.phase_status(con, p) for p in ("a", "b")] == ["MERGED", "MERGED"]
    kinds = [r[0] for r in con.execute("SELECT kind FROM events WHERE kind='merge_confirmed'")]
    assert len(kinds) == 2  # one confirmation recorded per phase
    con.close()


def test_merge_queue_stops_at_the_first_failure_and_keeps_what_merged(
    two_approved, repo, monkeypatch, capsys
):
    commit_file(repo, "a.txt", "outra coisa\n", "conflita")  # phase a will conflict
    git(repo, "push", "-q", "origin", "integ")
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert run(repo, two_approved, "merge", "--queue") == 1
    assert "the queue stopped at a" in capsys.readouterr().err
    con = core.open_db(two_approved)
    assert core.phase_status(con, "b") == "MERGED"
    assert core.phase_status(con, "a") == "CHANGES_REQUESTED"
    con.close()


def test_merge_queue_goes_on_when_a_hook_after_the_merge_fails(
    two_approved, repo, monkeypatch, capsys
):
    """The phase is merged and pushed by the time its `after` hook runs: not a reason to stop."""
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n.bifrost/\n")
    (repo / ".bifrost").mkdir(exist_ok=True)
    hook = f'{sys.executable} -c \'import os, sys; sys.exit(os.environ["BIFROST_PHASE"] == "b")\''
    (repo / ".bifrost" / "config.toml").write_text(f"[merge]\nafter = [{json.dumps(hook)}]\n")
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    capsys.readouterr()
    assert run(repo, two_approved, "merge", "--queue") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["merged"] == ["b", "a"]
    assert [(f["phase"], f["code"]) for f in result["failed"]] == [("b", "MERGE_HOOK_FAILED")]
    con = core.open_db(two_approved)
    assert [core.phase_status(con, p) for p in ("a", "b")] == ["MERGED", "MERGED"]
    con.close()


def test_merge_queue_asks_nothing_and_merges_nothing_on_a_no(two_approved, repo, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert run(repo, two_approved, "merge", "--queue") == 1
    con = core.open_db(two_approved)
    assert [core.phase_status(con, p) for p in ("a", "b")] == ["APPROVED", "APPROVED"]
    con.close()


def test_merge_without_a_phase_or_queue_is_refused(two_approved, repo, capsys):
    assert run(repo, two_approved, "merge") == 1
    assert "--queue" in capsys.readouterr().err


# ── config and units ─────────────────────────────────────────────────────────────────────────


def test_the_new_keys_are_read_from_the_config(tmp_path):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        "max_changed_files = 40\nmax_changed_lines = 800\nreview_other_family = true\n"
        'shared_paths = ["uv.lock"]\nstalled_after_minutes = 45\nreturned_expiry_minutes = 90\n'
        '[review_gate]\nverify = ["pytest -q"]\ntests_glob = ["spec/**"]\n'
    )
    c = config.load(tmp_path)
    assert (c.max_changed_files, c.max_changed_lines, c.review_other_family) == (40, 800, True)
    assert (c.shared_paths, c.stalled_after_minutes, c.returned_expiry_minutes) == (
        ("uv.lock",), 45, 90,
    )  # fmt: skip
    assert c.review_gate is not None and c.review_gate.commands == ()
    assert c.review_gate.verify == ("pytest -q",) and c.review_gate.tests_glob == ("spec/**",)


@pytest.mark.parametrize(
    "body",
    ["max_changed_files = -1", 'review_other_family = "yes"', '[review_gate]\ncwd = "."'],
)
def test_bad_values_of_the_new_keys_are_refused(tmp_path, body):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(body + "\n")
    with pytest.raises(BifrostError):
        config.load(tmp_path)


def test_a_unit_checks_reach_the_phase(con, repo, tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    (units / "ut-1.md").write_text(
        '+++\nid = "p-1"\ntitle = "Um"\ntouches = ["a.txt"]\nchecks = ["pytest tests/a"]\n+++\n'
    )
    plan.synchronize(con, repo, plan.read_units(units), base_branch="integ", plan="p")
    assert con.execute("SELECT checks FROM phases").fetchone()[0] == '["pytest tests/a"]'


# ── memory is a hint, not proof ──────────────────────────────────────────────────────────────


def test_prime_calls_the_facts_hints_and_marks_one_that_cites_a_missing_file(con, repo):
    commit_file(repo, "src/app/main.py", "x = 1\n")
    memory.remember(con, "the entry point is src/app/main.py", tag="map")
    memory.remember(con, "retries live in src/app/retry.py and docs/retry.md", tag="map")
    memory.remember(con, "see github.com/org/repo/x.git and/or ask", tag="map")
    text = memory.prime(con, repo)
    assert memory.HINT_NOTICE in text
    lines = {line.split(" (`")[0]: line for line in text.splitlines() if line.startswith("- ")}
    assert "[stale?" not in lines["- the entry point is src/app/main.py"]
    stale = lines["- retries live in src/app/retry.py and docs/retry.md"]
    assert stale.endswith("[stale? not in the repository: src/app/retry.py, docs/retry.md]")
    assert "[stale?" not in lines["- see github.com/org/repo/x.git and/or ask"]


def test_prime_without_facts_has_no_hint_notice(con, repo):
    assert memory.HINT_NOTICE not in memory.prime(con, repo)


# ── requests to the owner: proposed phases and wider scopes ──────────────────────────────────


def test_a_granted_scope_request_widens_the_phase_and_the_review_accepts_the_file(con, repo):
    phase(con, "a", touches=("a.txt",))
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    commit_file(wt, "shared/util.py", "x = 1\n")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert e.value.code == "SCOPE_VIOLATION"
    asked = requests.request_scope(con, "g1", "a", ["shared/util.py"], "the helper lives there")
    assert requests.listing(con, agent="g1")[0]["status"] == "open"
    done = requests.decide(con, asked["request"], grant=True, answer="ok, only that file")
    assert done["touches"] == ["a.txt", "shared/util.py"]
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0)["commits"] == 2
    mine = requests.listing(con, agent="g1")[0]
    assert (mine["status"], mine["answer"]) == ("granted", "ok, only that file")


def test_scope_request_is_only_for_the_agent_holding_the_phase(con, repo):
    phase(con, "a", touches=("a.txt",))
    started(con, repo, "g1", "a")
    with pytest.raises(BifrostError) as e:
        requests.request_scope(con, "g2", "a", ["b.txt"], "quero")
    assert e.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    with pytest.raises(BifrostError) as e:
        requests.request_scope(con, "g1", "a", [" "], "quero")
    assert e.value.code == "REQUEST_DATA_REQUIRED"


def test_a_proposed_phase_waits_for_the_owner_and_comes_back_as_a_unit_skeleton(con, repo):
    phase(con, "a")
    asked = requests.propose_phase(
        con, "g1", "Fix the retry loop", "it never backs off", touches=["src/retry.py"],
        found_in="a",
    )  # fmt: skip
    (waiting,) = requests.listing(con, only_open=True)
    assert (waiting["kind"], waiting["phase"], waiting["title"]) == (
        "phase",
        "a",
        "Fix the retry loop",
    )
    done = requests.decide(con, asked["request"], grant=True)
    assert 'title = "Fix the retry loop"' in done["unit"]
    assert 'touches = ["src/retry.py"]' in done["unit"]
    assert requests.listing(con, only_open=True) == []
    assert con.execute("SELECT COUNT(*) FROM phases").fetchone()[0] == 1  # the plan is the source
    with pytest.raises(BifrostError) as e:
        requests.decide(con, asked["request"], grant=False)
    assert e.value.code == "REQUEST_DECIDED"


def test_declined_request_changes_nothing(con, repo):
    phase(con, "a", touches=("a.txt",))
    started(con, repo, "g1", "a")
    asked = requests.request_scope(con, "g1", "a", ["b.txt"], "quero")
    done = requests.decide(con, asked["request"], grant=False, answer="split it instead")
    assert done["status"] == "declined" and "touches" not in done
    assert con.execute("SELECT touches FROM phases").fetchone()[0] == '["a.txt"]'


def test_cli_lists_and_grants_requests(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    db = tmp_path / "r.db"
    con = core.open_db(db)
    phase(con, "a", touches=("a.txt",))
    core.start_phase(con, repo, "g1", "a", now=T0)
    asked = requests.request_scope(con, "g1", "a", ["b.txt"], "quero")["request"]
    con.close()
    assert run(repo, db, "requests") == 0
    assert '"kind": "scope"' in capsys.readouterr().out
    assert run(repo, db, "requests", "grant", str(asked), "--answer", "vai") == 0
    assert '"b.txt"' in capsys.readouterr().out
    assert run(repo, db, "requests") == 0
    assert capsys.readouterr().out.strip() == "[]"
    assert run(repo, db, "requests", "grant") == 1


def test_the_author_gets_the_whole_limit_after_a_late_verdict(con, repo):
    """The claim had run out long before the verdict: the limit counts from the verdict."""
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    review = core.request_review(con, wt, "g1", "r", "ok", now=T0)["review"]
    late = T0 + 3 * 86400
    core.claim_review(con, "c1", review, late)
    finding = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
    core.submit_review(con, repo, "c1", review, "changes_requested", findings=[finding], now=late)
    cfg = Config(returned_expiry_minutes=30)
    assert core.phase_status(con, "a", late + 29 * MINUTE, config=cfg) == "CHANGES_REQUESTED"
    assert core.phase_status(con, "a", late + 31 * MINUTE, config=cfg) == "ABANDONED"
    approved = core.request_review(con, wt, "g1", "r", "ok", now=late)["review"]
    core.claim_review(con, "c1", approved, late)
    core.submit_review(con, repo, "c1", approved, "approved", now=late)
    much_later = late + 3 * 86400  # the merge that failed came days after the approval
    core.return_to_author(con, "a", approved, [finding], "conflito", reason="x", now=much_later)
    assert core.phase_status(con, "a", much_later + 29 * MINUTE, config=cfg) == "CHANGES_REQUESTED"
    assert core.phase_status(con, "a", much_later + 31 * MINUTE, config=cfg) == "ABANDONED"


def test_every_view_agrees_on_a_returned_phase_that_expired(con, repo):
    """`returned_expiry_minutes` reaches the card, the TUI queue, the plan table and the export:
    they said CHANGES_REQUESTED while `status` and the queue already said ABANDONED."""
    from bifrost import config as config_module
    from bifrost import overview
    from bifrost import plan as plan_module

    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text("returned_expiry_minutes = 60\n")
    cfg = config_module.load(repo)
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    finding = {"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
    core.submit_review(
        con, repo, "c1", r["review"], "changes_requested", findings=[finding], now=T0
    )
    later = T0 + 30 * 86400
    assert core.phase_status(con, "a", later, config=cfg) == "ABANDONED"
    assert core.phase_card(con, "a", later, config=cfg)["status"] == "ABANDONED"
    (row,) = core.export_jsonl(con, later, config=cfg)
    assert row["status"] == "ABANDONED"
    db = con.execute("PRAGMA database_list").fetchone()["file"]
    project = overview.Project(id="p", name="p", db=Path(db), has_db=True, repo=repo)
    assert [q.status for q in overview.queue(project, later)] == ["ABANDONED"]
    assert overview.phase_detail(project, "a", later).status == "ABANDONED"
    unit = plan_module.Unit(
        file=repo / "a.md", id="a", title="A", lane=None, priority=2, depends_on=(),
        touches=("**",), branch=None, critical=False, plan="t",
    )  # fmt: skip
    table = plan_module.table(con, [unit], later, config=cfg)
    assert plan_module._SEAL["ABANDONED"] in table
