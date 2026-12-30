"""What a branch, a clone, a stray ref or a limited run may not decide."""

import json
import subprocess
from pathlib import Path

import pytest

from bifrost import (
    cli,
    config,
    core,
    factory_config,
    factory_queue,
    factory_run,
    merge,
    pr,
    reconcile,
    state_mirror,
)
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git, phase
from tests.test_run_boundary import call, run_env
from tests.test_server import run_session


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "estado" / "state.db"


def started(con, repo, name="a", file="a.txt") -> Path:
    phase(con, name, touches=[file])
    wt = Path(core.start_phase(con, repo, "g1", name)["worktree"])
    commit_file(wt, file)
    return wt


def approve(con, repo, wt: Path) -> int:
    review = core.request_review(con, wt, "g1", "s", "t")["review"]
    core.claim_review(con, "c1", review)
    core.submit_review(con, repo, "c1", review, "approved")
    return review


# ── refs ─────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["tag", "branch"])
def test_a_ref_named_like_the_remote_base_hides_nothing(con, repo, kind):
    wt = started(con, repo)
    commit_file(wt, "secret.py")
    git(repo, kind, "origin/integ", git(wt, "rev-parse", "HEAD"))
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "s", "t")
    assert e.value.code == "SCOPE_VIOLATION"


@pytest.mark.parametrize("kind", ["tag", "branch"])
def test_a_ref_named_like_the_remote_base_proves_no_merge(con, repo, kind):
    wt = started(con, repo)
    review = approve(con, repo, wt)
    git(repo, kind, "origin/integ", git(wt, "rev-parse", "HEAD"))
    with pytest.raises(BifrostError) as e:
        core.submit_review(con, repo, "c1", review, "merged")
    assert e.value.code == "MERGE_NOT_VERIFIED" and core.phase_status(con, "a") == "APPROVED"


def test_the_merge_starts_from_the_remote_base_and_not_from_a_tag(repo, tmp_path):
    checkout = tmp_path / "integration"
    git(repo, "worktree", "add", "-q", str(checkout), "integ")
    git(repo, "checkout", "-q", "-b", "stray", "integ")
    commit_file(repo, "stray.txt")
    git(repo, "tag", "origin/integ")
    before = git(checkout, "rev-parse", "HEAD")
    assert merge._update(checkout, "integ") == before


# ── the gate's repository and environment ────────────────────────────────────────────────────


def test_a_clone_cannot_bring_its_own_gate(con, repo, db, tmp_path):
    git(repo, "checkout", "-q", "integ")
    commit_file(repo, ".bifrost/config.toml", '[review_gate]\nverify = ["false"]\n')
    git(repo, "push", "-q", "origin", "integ")
    wt = started(con, repo)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "-b", git(wt, "branch", "--show-current"), str(repo),
                    str(clone)], check=True)  # fmt: skip
    ask = {"summary": "s", "tests": "t"}
    refused, text, _ = call(repo, db, "g1", {}, "request_review", {**ask, "cwd": str(clone)})
    assert refused and "[REVIEW_WRONG_REPOSITORY]" in text
    refused, text, _ = call(repo, db, "g1", {}, "request_review", {**ask, "cwd": str(wt)})
    assert refused and "[REVIEW_GATE_FAILED]" in text  # a worktree is the same repository


def test_a_check_does_not_see_the_limits_or_the_token_of_the_run(con, repo, monkeypatch):
    for name, value in {**run_env(token="tok-9"), "BIFROST_ADMIN": "1"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BIFROST_DB", "/kept")
    wt = started(con, repo)
    con.execute("""UPDATE phases SET checks='["env"]'""")
    seen = core.request_review(con, wt, "g1", "s", "t")["evidence"]["checks"][0]["tail"]
    hidden = ("RUN_TOKEN", "ONLY_PHASE", "ROLE", "ADMIN")
    assert not [x for x in hidden if f"BIFROST_{x}=" in seen]
    assert "BIFROST_DB=/kept" in merge._check("env", repo)[1].stdout
    assert "tok-9" not in merge._check("env", repo)[1].stdout


def test_a_run_has_no_admin_tools(con, repo, db):
    async def names(s):
        return {t.name for t in (await s.list_tools()).tools}

    phase(con, "a")
    assert "upsert_phase" in run_session(repo, db, "g1", names, admin=True)
    env = run_env("a")
    assert "upsert_phase" not in run_session(repo, db, "g1", names, admin=True, extra_env=env)


def test_the_runner_does_not_hand_its_admin_rights_to_a_client(con, repo, db, monkeypatch):
    monkeypatch.setenv("BIFROST_ADMIN", "1")
    role = factory_config.Role(command=("true",), family="claude")
    factory = factory_config.Factory(role, role, role, 60, 1, 1, 1, (), ())
    runner = factory_run._Runner(con, repo, db, tmp := db.parent, factory, config.Config(), 1, 1)
    run = factory_queue.Run("a", "impl", "impl", "g1", "", str(tmp), ("true",))
    env = factory_run._environment(runner, run, "tok")
    assert "BIFROST_ADMIN" not in env and env["BIFROST_ONLY_PHASE"] == "a"


# ── the owner's commands ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", [("mark-merged",), ("pr", "mark-merged")])
def test_a_merge_is_not_recorded_without_a_terminal(con, repo, db, capsys, monkeypatch, command):
    approve(con, repo, started(con, repo))
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    sha = git(repo, "rev-parse", "origin/integ")
    args = ["--repo", str(repo), "--db", str(db), *command, "a", "--sha", sha]
    assert cli.main(args) == 1 and "[MERGE_NEEDS_OWNER]" in capsys.readouterr().err
    assert core.phase_status(con, "a") == "APPROVED"


def test_a_pull_request_is_checked_by_the_rules_of_the_base(con, repo, monkeypatch):
    git(repo, "checkout", "-q", "integ")
    commit_file(repo, ".bifrost/config.toml", '[merge]\nstrategy = "pr"\nchecks = ["false"]\n')
    git(repo, "push", "-q", "origin", "integ")
    approve(con, repo, started(con, repo))
    (repo / ".bifrost/config.toml").write_text('[merge]\nstrategy = "pr"\nchecks = ["true"]\n')
    monkeypatch.setattr(pr, "_run_gh", lambda *_a: pytest.fail("the PR went ahead"))
    with pytest.raises(BifrostError) as e:
        pr.open_pr(con, repo, config.load(repo), "a")
    assert e.value.code == "MERGE_CHECK_FAILED"


def test_reconcile_says_when_only_a_message_proves_the_merge(con, repo, db, capsys, monkeypatch):
    phase(con, "a", touches=["a.txt"])
    branch = con.execute("SELECT branch FROM phases").fetchone()[0]
    git(repo, "checkout", "-q", "-b", "other", "integ")
    commit_file(repo, "other.txt")
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "-q", "--no-ff", "-m", f"tidy ({branch} -> integ)", "other")
    git(repo, "push", "-q", "origin", "integ")
    asked: list[str] = []
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda text: asked.append(text) or "n")
    cli.main(["--repo", str(repo), "--db", str(db), "reconcile", "--apply"])
    assert '"proved_by": "subject"' in capsys.readouterr().out
    assert "only a merge message says so for a" in asked[0]


# ── files that would decide what runs ────────────────────────────────────────────────────────


@pytest.mark.parametrize("through", ["file", "folder", "chain"])
def test_a_program_reached_through_a_link_in_the_repository_is_refused(repo, tmp_path, through):
    (repo / "tools").mkdir()
    (repo / "tools" / "client").symlink_to("/usr/bin/true")
    (repo / "bin").symlink_to("/usr/bin")
    (tmp_path / "client").symlink_to(repo / "tools" / "client")
    program = {"file": repo / "tools" / "client", "folder": repo / "bin" / "true",
               "chain": tmp_path / "client"}[through]  # fmt: skip
    with pytest.raises(BifrostError, match="inside the repository"):
        factory_config._program("[impl]", str(program), repo)
    factory_config._program("[impl]", "/usr/bin/true", repo)


def test_an_imported_phase_brings_no_worktree(con, tmp_path):
    phase(con, "a")
    file = tmp_path / "state.jsonl"
    state_mirror.export_jsonl(con, file)
    rows = [json.loads(x) for x in file.read_text().splitlines()]
    file.write_text("\n".join(json.dumps({**r, "worktree": "/elsewhere"}) for r in rows))
    other = core.open_db(tmp_path / "other.db")
    state_mirror.import_jsonl(other, file)
    assert other.execute("SELECT worktree FROM phases").fetchone()[0] is None
    other.close()


# ── claims and reviews ───────────────────────────────────────────────────────────────────────


@pytest.fixture
def taken_over(con, repo):
    """A server older than `claimed_session` gave `g1`'s phase to `g2` and left the session."""
    with subprocess.Popen(["sleep", "60"]) as p:
        session = core.agent_connect(con, "g1", pid=p.pid)
        phase(con, "a")
        core.start_phase(con, repo, "g1", "a", fetch=False, session=session)
        con.execute("UPDATE phases SET claimed_by='g2'")
        yield p, session
        p.kill()


@pytest.mark.parametrize("silent", [False, True])
def test_the_end_of_the_old_holders_session_frees_nothing(con, taken_over, silent):
    p, session = taken_over
    if silent:
        con.execute("UPDATE agents SET ended_at=last_seen WHERE session=?", (session,))
    p.kill()
    p.wait()
    core.reap_dead(con)
    core.agent_disconnect(con, session)
    assert core.phase_status(con, "a") == "IN_PROGRESS"


def test_the_old_holders_session_does_not_renew_or_carry_the_claim(con, taken_over):
    p, session = taken_over
    lease = con.execute("SELECT lease_until FROM phases").fetchone()[0]
    core.agent_heartbeat(con, session, now=lease - 1)
    assert con.execute("SELECT lease_until FROM phases").fetchone()[0] == lease
    con.execute("UPDATE agents SET ended_at=last_seen WHERE session=?", (session,))
    core.agent_wake(con, "g1", session, pid=p.pid)
    assert con.execute("SELECT claimed_by FROM phases").fetchone()[0] == "g2"


def test_reconcile_looks_for_the_holder_not_for_the_old_session(con, taken_over):
    p, _ = taken_over
    row = con.execute("SELECT * FROM phases").fetchone()
    assert not reconcile._session_alive(con, row)
    core.agent_connect(con, "g2", pid=p.pid)
    assert reconcile._session_alive(con, row)


def test_a_merged_phase_keeps_no_open_review(con, repo):
    wt = started(con, repo)
    first = approve(con, repo, wt)
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "-q", "--no-ff", "-m", "m", git(wt, "rev-parse", "HEAD"))
    git(repo, "push", "-q", "origin", "integ")
    commit_file(wt, "a.txt", "more\n")
    second = core.request_review(con, wt, "g1", "s", "t")["review"]
    core.submit_review(con, repo, "c1", first, "merged")
    row = con.execute("SELECT status, verdict FROM reviews WHERE id=?", (second,)).fetchone()
    assert tuple(row) == ("SUPERSEDED", "superseded")
