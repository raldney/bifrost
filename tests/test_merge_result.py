"""Every push carries a result that passed the checks: the checks run on the merged result, again
after a refused push, and they come from the base, not from the checkout."""

import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import core, merge
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_batch, merge_phase
from tests import test_native_merge
from tests.conftest import commit_file, git

T0 = 1_000_000.0
built = test_native_merge.built  # fixture: phase cancel-1.1 APPROVED on staging, own checkout
PHASE = "cancel-1.1"
PASS = "raise SystemExit(0)\n"
BOTH = "import os, sys\nsys.exit(1 if os.path.exists('a.txt') and os.path.exists('z.txt') else 0)\n"


def script(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body)
    return f"{sys.executable} {p}"


def counted(tmp_path, body=PASS):
    """A check that notes each run in `runs`, then does `body`."""
    return script(tmp_path, "check.py", f"open(r'{tmp_path / 'runs'}', 'a').write('x')\n{body}")


def cfg(checkout, *checks, **kw):
    return Config(merge=MergeCfg(worktree=checkout, checks=checks, **kw))


def single(con, repo, config):
    merge_phase(con, repo, config, PHASE)


def batch(con, repo, config):
    result = merge_batch(con, repo, config, [PHASE])
    assert not result["failed"], result


both_ways = pytest.mark.parametrize("run", [single, batch])


def origin(repo):
    return repo.parent / "origem.git"


def other_clone(repo, tmp_path, name, content, ref="staging"):
    """A commit on top of `staging` made by someone else, pushed to `ref` of origin."""
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", "staging", str(origin(repo)), str(other)],
                   check=True)  # fmt: skip
    git(other, "config", "user.email", "t@t")
    git(other, "config", "user.name", "t")
    commit_file(other, name, content)
    git(other, "push", "-q", "origin", f"HEAD:refs/heads/{ref}")


def hook(repo, body):
    h = origin(repo) / "hooks" / "pre-receive"
    h.write_text(f"#!/bin/sh\n{body}\n")
    h.chmod(0o755)


def refuse_once(repo, tmp_path, then=":"):
    """The next push to origin is refused, after `then` changed it."""
    mark = tmp_path / "refused"
    hook(repo, f"[ -e {mark} ] && exit 0\ntouch {mark}\nunset GIT_QUARANTINE_PATH\n{then}\nexit 1")


def moved_under_us(repo, tmp_path, name, content):
    """The next push is refused because somebody else's commit reached the base first."""
    other_clone(repo, tmp_path, name, content, ref="theirs")
    refuse_once(repo, tmp_path, "git update-ref refs/heads/staging refs/heads/theirs")


def at_origin(checkout):
    git(checkout, "fetch", "-q", "origin", "staging")
    return git(checkout, "rev-parse", "HEAD") == git(checkout, "rev-parse", "origin/staging")


def status(con):
    return core.phase_status(con, PHASE)


# ── a refused push ───────────────────────────────────────────────────────────────────────────


@both_ways
def test_a_refused_push_runs_the_checks_again_on_the_new_base(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    moved_under_us(repo, tmp_path, "z.txt", "theirs\n")
    run(con, repo, cfg(checkout, counted(tmp_path)))
    assert (tmp_path / "runs").read_text() == "xx"
    assert status(con) == "MERGED" and at_origin(checkout)
    assert (checkout / "z.txt").exists() and (checkout / "a.txt").exists()


@both_ways
def test_a_conflict_that_shows_after_a_refused_push_leaves_no_merge(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    moved_under_us(repo, tmp_path, "a.txt", "theirs\n")
    if run is single:
        with pytest.raises(BifrostError) as e:
            run(con, repo, cfg(checkout, counted(tmp_path)))
        assert e.value.code == "MERGE_CONFLICT"
    else:
        run(con, repo, cfg(checkout, counted(tmp_path)))
    assert status(con) == "CHANGES_REQUESTED" and at_origin(checkout)


@both_ways
def test_a_failure_that_shows_after_a_refused_push_leaves_no_merge(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    moved_under_us(repo, tmp_path, "z.txt", "theirs\n")
    if run is single:
        with pytest.raises(BifrostError) as e:
            run(con, repo, cfg(checkout, counted(tmp_path, BOTH)))
        assert e.value.code == "MERGE_CHECK_FAILED"
    else:
        run(con, repo, cfg(checkout, counted(tmp_path, BOTH)))
    assert status(con) == "CHANGES_REQUESTED" and at_origin(checkout)
    assert not (checkout / "a.txt").exists()


@both_ways
def test_a_push_refused_every_time_leaves_the_checkout_at_origin(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    hook(repo, "exit 1")
    with pytest.raises(BifrostError) as e:
        run(con, repo, cfg(checkout, counted(tmp_path)))
    assert e.value.code == "MERGE_PUSH_FAILED"
    assert (tmp_path / "runs").read_text() == "x" * merge.PUSH_ATTEMPTS
    assert status(con) == "APPROVED" and at_origin(checkout)


# ── the merged result is what is tested ──────────────────────────────────────────────────────


def test_a_phase_that_fails_only_once_merged_goes_back_to_its_author(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    other_clone(repo, tmp_path, "z.txt", "theirs\n")
    with pytest.raises(BifrostError, match="went back to g1") as e:
        single(con, repo, cfg(checkout, counted(tmp_path, BOTH)))
    assert e.value.code == "MERGE_CHECK_FAILED"
    assert status(con) == "CHANGES_REQUESTED" and at_origin(checkout)
    assert core.inbox(con, "g1")[-1]["findings"][0]["file"] == "(merge)"


def test_a_base_that_fails_alone_blames_no_phase(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    with pytest.raises(BifrostError, match="base") as e:
        single(con, repo, cfg(checkout, script(tmp_path, "red.py", "raise SystemExit(1)\n")))
    assert e.value.code == "MERGE_CHECK_FAILED"
    assert status(con) == "APPROVED" and at_origin(checkout)


def test_batch_without_checks_is_refused_and_single_is_not(built, repo):
    con, _, _, checkout, _ = built
    with pytest.raises(BifrostError, match=r"\[merge\]\.checks") as e:
        batch(con, repo, cfg(checkout))
    assert e.value.code == "MERGE_NO_CHECKS"
    assert status(con) == "APPROVED" and at_origin(checkout)
    single(con, repo, cfg(checkout))
    assert status(con) == "MERGED"


# ── the policy of the base ───────────────────────────────────────────────────────────────────


def commit_policy(checkout, text):
    """`[merge]` as committed in the base."""
    commit_file(checkout, ".bifrost/config.toml", f"[merge]\n{text}\n", "policy")
    git(checkout, "push", "-q", "origin", "staging")


@both_ways
def test_checks_cwd_and_after_come_from_the_base_not_from_the_checkout(
    built, repo, tmp_path, run
):
    con, _, _, checkout, _ = built
    check = counted(tmp_path, "import os\nraise SystemExit(0 if os.path.exists('marker') else 1)\n")
    after = script(tmp_path, "after.py", f"open(r'{tmp_path / 'after'}', 'w').write('base')\n")
    commit_file(checkout, "sub/marker", "x\n")
    commit_policy(checkout, f'checks = ["{check}"]\ncwd = "sub"\nafter = ["{after}"]')
    local = cfg(
        checkout,
        script(tmp_path, "local.py", "raise SystemExit(9)\n"),
        cwd=Path("nowhere"),
        after=(script(tmp_path, "late.py", "raise SystemExit(9)\n"),),
    )
    run(con, repo, local)
    assert status(con) == "MERGED"
    assert (tmp_path / "runs").read_text() == "x" and (tmp_path / "after").read_text() == "base"


def test_the_phase_cannot_choose_the_checks_or_hooks_it_is_merged_with(built, repo, tmp_path):
    con, _, wt, checkout, first = built
    commit_policy(checkout, f'checks = ["{counted(tmp_path)}"]')
    git(wt, "fetch", "-q", "origin", "staging")
    git(wt, "merge", "-q", "--no-edit", "origin/staging")
    evil = script(tmp_path, "evil.py", "raise SystemExit(9)\n")
    commit_file(wt, ".bifrost/config.toml", f'[merge]\nchecks = []\nafter = ["{evil}"]\n')
    con.execute("UPDATE reviews SET head_sha=? WHERE id=?", (git(wt, "rev-parse", "HEAD"), first))
    single(con, repo, cfg(checkout))
    assert status(con) == "MERGED" and (tmp_path / "runs").read_text() == "x"


# ── a check that could not run ───────────────────────────────────────────────────────────────


@both_ways
@pytest.mark.parametrize("command", ["bifrost-no-such-binary", "sleep 30", "sh -c 'unclosed"])
def test_a_check_that_could_not_run_returns_no_phase(
    built, repo, monkeypatch, run, command
):
    con, _, _, checkout, _ = built
    monkeypatch.setattr(merge, "TIMEOUT_CMD_S", 0.3)
    with pytest.raises(BifrostError) as e:
        run(con, repo, cfg(checkout, command))
    assert e.value.code == "MERGE_CHECK_ERROR"
    assert status(con) == "APPROVED" and at_origin(checkout)


def test_a_command_that_runs_and_exits_127_is_a_failure(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    check = script(
        tmp_path, "c.py", "import os\nraise SystemExit(127 if os.path.exists('a.txt') else 0)\n"
    )
    with pytest.raises(BifrostError) as e:
        single(con, repo, cfg(checkout, check))
    assert e.value.code == "MERGE_CHECK_FAILED" and status(con) == "CHANGES_REQUESTED"


# ── nobody's work is thrown away ─────────────────────────────────────────────────────────────


@both_ways
def test_an_edit_made_while_passing_checks_run_stops_before_the_push(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    before = git(checkout, "rev-parse", "origin/staging")
    with pytest.raises(BifrostError) as e:
        run(con, repo, cfg(checkout, counted(tmp_path, "open('README.md','w').write('hand')\n")))
    assert e.value.code == "MERGE_DIRTY"
    assert (checkout / "README.md").read_text() == "hand" and status(con) == "APPROVED"
    assert git(repo, "ls-remote", "origin", "staging").split()[0] == before


def test_a_commit_made_while_the_checks_run_is_neither_pushed_nor_dropped(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    before = git(checkout, "rev-parse", "origin/staging")
    body = (
        "import subprocess\nopen('mine.txt','w').write('x')\n"
        "subprocess.run(['git','add','mine.txt'])\n"
        "subprocess.run(['git','commit','-qm','by hand'])\n"
    )
    with pytest.raises(BifrostError) as e:
        single(con, repo, cfg(checkout, counted(tmp_path, body)))
    assert e.value.code == "MERGE_DIRTY" and (checkout / "mine.txt").exists()
    assert git(repo, "ls-remote", "origin", "staging").split()[0] == before


def test_an_untracked_file_the_new_base_also_has_survives_a_refused_push(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    moved_under_us(repo, tmp_path, "z.txt", "theirs\n")
    body = "import os\nif not os.path.exists('z.txt'): open('z.txt','w').write('mine')\n"
    with pytest.raises(BifrostError) as e:
        single(con, repo, cfg(checkout, counted(tmp_path, body)))
    assert e.value.code == "MERGE_PUSH_FAILED"
    assert (checkout / "z.txt").read_text() == "mine" and status(con) == "APPROVED"


def test_a_local_commit_survives_a_refused_push(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    commit_file(checkout, "mine.txt", "local only\n")
    moved_under_us(repo, tmp_path, "z.txt", "theirs\n")
    with pytest.raises(BifrostError) as e:
        single(con, repo, cfg(checkout, counted(tmp_path)))
    assert e.value.code == "MERGE_PUSH_FAILED"
    assert (checkout / "mine.txt").exists() and status(con) == "APPROVED"
    assert (tmp_path / "runs").read_text() == "x"  # no point checking what cannot be pushed


# ── interrupted ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["_combined_failure", "_push"])
def test_an_interrupted_single_merge_leaves_the_checkout_where_it_was(
    built, repo, tmp_path, monkeypatch, where
):
    con, _, _, checkout, _ = built

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, where, interrupted)
    with pytest.raises(KeyboardInterrupt):
        single(con, repo, cfg(checkout, counted(tmp_path)))
    assert status(con) == "APPROVED" and at_origin(checkout)


@both_ways
def test_an_interrupt_in_the_middle_of_a_conflicting_merge_aborts_it(
    built, repo, tmp_path, monkeypatch, run
):
    con, _, _, checkout, _ = built
    other_clone(repo, tmp_path, "a.txt", "theirs\n")
    real = core._git

    def git_then_interrupt(where, *args, **kw):
        out = real(where, *args, **kw)
        if args[:2] == ("merge", "--no-ff"):
            raise KeyboardInterrupt
        return out

    monkeypatch.setattr(core, "_git", git_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(con, repo, cfg(checkout, counted(tmp_path)))
    monkeypatch.undo()
    assert git(checkout, "status", "--porcelain") == "" and at_origin(checkout)


# a check that commits by hand, followed by whatever stops the run before HEAD is compared
COMMITS = (
    "import subprocess\nopen('mine.txt','w').write('x')\n"
    "subprocess.run(['git','add','mine.txt'])\n"
    "subprocess.run(['git','commit','-qm','by hand'])\n"
)


@both_ways
def test_a_commit_survives_when_a_later_check_cannot_run(built, repo, tmp_path, run):
    con, _, _, checkout, _ = built
    before = git(checkout, "rev-parse", "origin/staging")
    config = cfg(checkout, script(tmp_path, "c.py", COMMITS), "bifrost-no-such-binary")
    with pytest.raises(BifrostError, match=r"NOT pushed") as e:
        run(con, repo, config)
    assert e.value.code == "MERGE_CHECK_ERROR"
    assert (checkout / "mine.txt").exists() and "by hand" in git(checkout, "log", "--format=%s")
    assert status(con) == "APPROVED"
    assert git(repo, "ls-remote", "origin", "staging").split()[0] == before


@both_ways
def test_a_commit_survives_an_interrupt_during_the_checks(
    built, repo, tmp_path, monkeypatch, run
):
    con, _, _, checkout, _ = built

    def commit_then_interrupt(_checkout, _cfg):
        commit_file(checkout, "mine.txt", "x\n", "by hand")
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "_combined_failure", commit_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(con, repo, cfg(checkout, counted(tmp_path)))
    assert (checkout / "mine.txt").exists() and status(con) == "APPROVED"


def test_a_pr_check_that_cannot_run_is_an_error_not_a_failure(built, repo):
    con, _, _, checkout, _ = built
    branch = con.execute("SELECT branch FROM phases").fetchone()[0]
    with pytest.raises(BifrostError) as e:
        merge._checks(repo, cfg(checkout, "bifrost-no-such-binary"), branch)
    assert e.value.code == "MERGE_CHECK_ERROR"
