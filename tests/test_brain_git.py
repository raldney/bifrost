"""brain-1b: vault lock, surgical git auto-commit and concurrency hardening."""

import fcntl
import multiprocessing
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from bifrost import brain
from bifrost.brain import config as brain_config
from bifrost.brain import git as brain_git
from bifrost.errors import BifrostError
from tests.conftest import git

NOW = datetime(2026, 11, 25, 20, 45, 0)


def draft(**over: object) -> brain.NoteDraft:
    base: dict[str, object] = {"kind": "decision", "title": "Use LRU cache", "body": "Because."}
    base.update(over)
    return brain.NoteDraft(**base)  # type: ignore[arg-type]


@pytest.fixture
def vault(tmp_path: Path, repo: Path) -> Path:
    path = tmp_path / "vault"
    brain.init_vault(path)
    return path


def commits(vault: Path) -> list[str]:
    return git(vault, "log", "--format=%s").splitlines()


def staged(vault: Path) -> list[str]:
    return git(vault, "diff", "--cached", "--name-only").splitlines()


def new_file(vault: Path, name: str = "projects/x/new.md") -> str:
    (vault / name).parent.mkdir(parents=True, exist_ok=True)
    (vault / name).write_text("new\n")
    return name


# ---------------------------------------------------------------- lock


def _hold_lock(vault: str, ready: Any, release: Any) -> None:
    fd = os.open(Path(vault) / ".brain" / "vault.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    ready.set()
    release.wait(10)


def test_lock_timeout_when_another_process_holds_it(vault: Path) -> None:
    ctx = multiprocessing.get_context("fork")
    ready, release = ctx.Event(), ctx.Event()
    proc = ctx.Process(target=_hold_lock, args=(str(vault), ready, release))
    proc.start()
    try:
        assert ready.wait(5)
        start = time.monotonic()
        with pytest.raises(BifrostError) as exc, brain_git.vault_lock(vault, timeout_s=0.4):
            pass
        assert exc.value.code == "BRAIN_LOCK_TIMEOUT"
        assert 0.35 <= time.monotonic() - start < 2
        with brain_git.try_lock(vault) as got:
            assert got is False
    finally:
        release.set()
        proc.join(5)


def test_lock_is_reacquirable_after_release(vault: Path) -> None:
    with brain_git.vault_lock(vault):
        pass
    with brain_git.vault_lock(vault, timeout_s=0.2):
        pass
    with brain_git.try_lock(vault) as got:
        assert got is True


# ---------------------------------------------------------------- concurrency


def _writer(i: int, repo: str, out: Any) -> None:
    res = brain.journal_note(Path(repo), draft(title=f"parallel note {i}"), now=NOW)
    out.put((res.committed, res.commit_warning))


def test_four_processes_write_four_notes_and_four_clean_commits(repo: Path, vault: Path) -> None:
    ctx = multiprocessing.get_context("fork")
    out = ctx.Queue()
    procs = [ctx.Process(target=_writer, args=(i, str(repo), out)) for i in range(4)]
    for p in procs:
        p.start()
    results = [out.get(timeout=30) for _ in procs]
    for p in procs:
        p.join(10)
        assert p.exitcode == 0
    assert results == [(True, "")] * 4
    assert len(list((vault / "projects" / "projeto").glob("2026-*.md"))) == 4
    assert len([c for c in commits(vault) if c.startswith("journal(projeto): decision")]) == 4
    assert git(vault, "status", "--porcelain") == ""
    assert not (vault / ".git" / "index.lock").exists()


# ---------------------------------------------------------------- surgical commit


def test_first_write_commits_only_note_and_folder_note(repo: Path, vault: Path) -> None:
    (vault / "human.md").write_text("v1\n")
    git(vault, "add", "human.md")
    git(vault, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-q", "-m", "human")
    (vault / "human.md").write_text("v2 unstaged edit\n")
    new_file(vault, "staged-unrelated.md")
    git(vault, "add", "staged-unrelated.md")
    res = brain.journal_note(repo, draft(), now=NOW)
    assert (res.committed, res.commit_warning) == (True, "")
    stat = git(vault, "log", "-1", "--name-only", "--format=%s")
    assert stat.splitlines()[0] == "journal(projeto): decision - Use LRU cache"
    assert sorted(stat.splitlines()[2:]) == sorted(
        [res.path.as_posix(), "projects/projeto/projeto.md"]
    )
    assert staged(vault) == ["staged-unrelated.md"]
    assert (vault / "human.md").read_text() == "v2 unstaged edit\n"
    assert git(vault, "diff", "--name-only") == "human.md"


def test_second_write_commits_only_the_note(repo: Path, vault: Path) -> None:
    brain.journal_note(repo, draft(title="first"), now=NOW)
    res = brain.journal_note(repo, draft(title="second"), now=NOW)
    assert res.committed
    assert git(vault, "log", "-1", "--name-only", "--format=").split() == [res.path.as_posix()]


def test_auto_commit_false_leaves_files_uncommitted(repo: Path, vault: Path) -> None:
    cfg = brain_config.user_config_path()
    cfg.write_text(f'[brain]\nvault_path = "{vault}"\nauto_commit = false\n')
    before = commits(vault)
    res = brain.journal_note(repo, draft(), now=NOW)
    assert (vault / res.path).exists()
    assert (res.committed, res.commit_warning) == (False, "")
    assert commits(vault) == before


def test_prestaged_target_is_refused_and_left_alone(vault: Path) -> None:
    target = new_file(vault)
    git(vault, "add", target)
    ok, warning = brain_git.commit_targets(vault, "p", "note", "t", [target])
    assert ok is False and "staged" in warning
    assert staged(vault) == [target]
    assert commits(vault) == ["init vault"]


def test_unborn_head_commits_when_index_is_empty(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", "-b", "main", str(fresh)], check=True)
    target = new_file(fresh)
    assert brain_git.commit_targets(fresh, "p", "note", "t", [target]) == (True, "")
    assert git(fresh, "log", "--name-only", "--format=%s").split() == [
        "journal(p):",
        "note",
        "-",
        "t",
        target,
    ]


def test_unborn_head_with_staged_files_is_refused(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    subprocess.run(["git", "init", "-q", "-b", "main", str(fresh)], check=True)
    other = new_file(fresh, "other.md")
    git(fresh, "add", other)
    target = new_file(fresh)
    ok, warning = brain_git.commit_targets(fresh, "p", "note", "t", [target])
    assert ok is False and warning
    assert staged(fresh) == [other]

    assert (
        subprocess.run(
            ["git", "-C", str(fresh), "rev-parse", "-q", "--verify", "HEAD"], capture_output=True
        ).returncode
        != 0
    )


def test_not_a_git_repo_warns_without_raising(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.md").write_text("x")
    ok, warning = brain_git.commit_targets(plain, "p", "note", "t", ["a.md"])
    assert ok is False and "git" in warning.lower()


# ---------------------------------------------------------------- unsafe repo states


def _conflict(vault: Path, how: str) -> None:
    def commit(msg: str) -> None:
        git(vault, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-qam", msg)

    (vault / "c.md").write_text("base\n")
    git(vault, "add", "c.md")
    commit("base")
    git(vault, "checkout", "-q", "-b", "side")
    (vault / "c.md").write_text("side\n")
    commit("side")
    git(vault, "checkout", "-q", "main")
    (vault / "c.md").write_text("main\n")
    commit("main")
    if how == "rebase":
        git(vault, "checkout", "-q", "side")
        cmd = ["rebase", "main"]
    else:
        cmd = ["merge", "side"]
    subprocess.run(
        ["git", "-C", str(vault), "-c", "user.name=h", "-c", "user.email=h@h", *cmd],
        capture_output=True, check=False,
    )  # fmt: skip


@pytest.mark.parametrize(("how", "word"), [("rebase", "rebase"), ("merge", "merge")])
def test_mid_conflict_keeps_note_and_warns(repo: Path, vault: Path, how: str, word: str) -> None:
    _conflict(vault, how)
    before = git(vault, "rev-parse", "HEAD")
    res = brain.journal_note(repo, draft(), now=NOW)
    assert (vault / res.path).is_file()
    assert res.committed is False
    assert word in res.commit_warning.lower()
    assert git(vault, "rev-parse", "HEAD") == before


def test_unmerged_files_block_the_commit(vault: Path) -> None:
    _conflict(vault, "merge")
    (vault / ".git" / "MERGE_HEAD").unlink()
    target = new_file(vault)
    ok, warning = brain_git.commit_targets(vault, "p", "note", "t", [target])
    assert ok is False and "unmerged" in warning


def test_detached_head_keeps_note_and_warns(repo: Path, vault: Path) -> None:
    git(vault, "checkout", "-q", "--detach")
    before = git(vault, "rev-parse", "HEAD")
    res = brain.journal_note(repo, draft(), now=NOW)
    assert (vault / res.path).is_file()
    assert res.committed is False and "detached" in res.commit_warning.lower()
    assert git(vault, "rev-parse", "HEAD") == before


# ---------------------------------------------------------------- hostile git config


def _global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    cfg = tmp_path / "gitconfig"
    cfg.write_text(text)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))


def _timed_save(repo: Path) -> brain.NoteResult:
    start = time.monotonic()
    res = brain.journal_note(repo, draft(), now=NOW)
    assert time.monotonic() - start < 5
    return res


def test_gpgsign_true_does_not_block(
    repo: Path, vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _global_config(
        tmp_path, monkeypatch,
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = /bin/false\n"
        "[user]\n\tname = u\n\temail = u@u\n",
    )  # fmt: skip
    assert _timed_save(repo).committed is True


def test_failing_global_hook_does_not_block(
    repo: Path, vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("pre-commit", "commit-msg", "post-commit"):
        (hooks / name).write_text("#!/bin/sh\nexit 1\n")
        (hooks / name).chmod(0o755)
    _global_config(
        tmp_path, monkeypatch,
        f"[core]\n\thooksPath = {hooks}\n[user]\n\tname = u\n\temail = u@u\n",
    )  # fmt: skip
    assert _timed_save(repo).committed is True


def test_unset_identity_uses_fallback(
    repo: Path, vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _global_config(tmp_path, monkeypatch, "[user]\n\tuseConfigOnly = true\n")
    res = _timed_save(repo)
    assert res.committed is True
    assert git(vault, "log", "-1", "--format=%an <%ae>") == "bifrost <bifrost@local>"


def test_configured_identity_is_kept(
    repo: Path, vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _global_config(tmp_path, monkeypatch, "[user]\n\tname = Real\n\temail = real@x\n")
    assert _timed_save(repo).committed is True
    assert git(vault, "log", "-1", "--format=%an <%ae>") == "Real <real@x>"


# ---------------------------------------------------------------- failure injection


def _inject(monkeypatch: pytest.MonkeyPatch, mode: str) -> list[list[str]]:
    real = subprocess.run
    seen: list[list[str]] = []

    def fake(cmd: list[str], *a: Any, **kw: Any) -> Any:
        seen.append(cmd)
        if "commit" in cmd:
            if mode == "timeout":
                raise subprocess.TimeoutExpired(cmd, 5)
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(brain_git.subprocess, "run", fake)
    return seen


@pytest.mark.parametrize("mode", ["fail", "timeout"])
def test_commit_failure_resets_intent_to_add_and_keeps_human_stage(
    vault: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    other = new_file(vault, "human-draft.md")
    git(vault, "add", other)
    target = new_file(vault)
    seen = _inject(monkeypatch, mode)
    ok, warning = brain_git.commit_targets(vault, "p", "note", "t", [target])
    assert ok is False and warning
    assert any("add" in c and "-N" in c for c in seen)
    assert any("reset" in c for c in seen)
    assert git(vault, "ls-files").splitlines().count(target) == 0
    assert staged(vault) == [other]
    assert (vault / target).read_text() == "new\n"


def test_every_git_call_is_hardened(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = subprocess.run
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def spy(cmd: list[str], *a: Any, **kw: Any) -> Any:
        calls.append((cmd, kw))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(brain_git.subprocess, "run", spy)
    assert brain_git.commit_targets(vault, "p", "note", "t", [new_file(vault)])[0] is True
    assert calls
    for cmd, kw in calls:
        assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == 5
        assert kw["env"]["GIT_TERMINAL_PROMPT"] == "0" and kw["env"]["GCM_INTERACTIVE"] == "never"
        for flag in ("commit.gpgsign=false", "tag.gpgsign=false", "core.hooksPath=/dev/null"):
            assert flag in cmd
    commit_cmd = next(c for c, _ in calls if "commit" in c)
    assert "--only" in commit_cmd and "--no-verify" in commit_cmd


# ---------------------------------------------------------------- rename-aware commit (brain-7)


OLD = "inbox/2026-11-25-ideia-aaaa1111.md"
NEW = "projects/x/2026-11-25-ideia-aaaa1111.md"


def _tracked_inbox(vault: Path) -> None:
    (vault / OLD).parent.mkdir(parents=True, exist_ok=True)
    (vault / OLD).write_text("inbox\n")
    git(vault, "add", OLD)
    git(vault, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-q", "-m", "inbox note")


def _notes(vault: Path) -> list[str]:
    return [f for f in git(vault, "ls-files").splitlines() if f != ".gitignore"]


def _move(vault: Path) -> None:
    (vault / NEW).parent.mkdir(parents=True, exist_ok=True)
    (vault / NEW).write_text("moved\n")
    (vault / OLD).unlink()


def test_rename_commit_records_the_move_in_one_commit(vault: Path) -> None:
    _tracked_inbox(vault)
    _move(vault)
    assert brain_git.commit_rename(vault, "journal(x): triage decision - t", OLD, NEW) is True
    assert commits(vault)[0] == "journal(x): triage decision - t"
    changed = git(vault, "show", "--name-status", "--format=", "HEAD").split()
    assert sorted(changed) == sorted(["D", OLD, "A", NEW])
    assert _notes(vault) == [NEW]
    assert staged(vault) == []


def test_rename_commit_leaves_unrelated_staged_work_alone(vault: Path) -> None:
    _tracked_inbox(vault)
    _move(vault)
    other = new_file(vault, "human-draft.md")
    git(vault, "add", other)
    assert brain_git.commit_rename(vault, "journal(x): triage note - t", OLD, NEW) is True
    assert staged(vault) == [other]


def test_rename_refused_when_target_is_already_staged(vault: Path) -> None:
    _tracked_inbox(vault)
    _move(vault)
    git(vault, "add", NEW)
    before = commits(vault)
    assert brain_git.commit_rename(vault, "journal(x): triage note - t", OLD, NEW) is False
    assert commits(vault) == before
    assert staged(vault) == [NEW]


def test_rename_commit_failure_unstages_both_paths_and_commits_nothing(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tracked_inbox(vault)
    _move(vault)
    before = commits(vault)
    seen = _inject(monkeypatch, "fail")
    assert brain_git.commit_rename(vault, "journal(x): triage note - t", OLD, NEW) is False
    assert any("reset" in c for c in seen)
    assert commits(vault) == before
    assert _notes(vault) == [OLD]
    assert staged(vault) == []


def test_rename_of_an_untracked_inbox_note_commits_only_the_new_file(vault: Path) -> None:
    (vault / OLD).parent.mkdir(parents=True, exist_ok=True)
    (vault / OLD).write_text("never committed\n")
    _move(vault)
    assert brain_git.commit_rename(vault, "journal(x): triage note - t", OLD, NEW) is True
    assert git(vault, "show", "--name-status", "--format=", "HEAD").split() == ["A", NEW]
    assert _notes(vault) == [NEW]


# -------------------------------------------- brain-8: upstream state (read-only)


def _commit_dated(cwd: Path, name: str, when: str) -> None:
    (cwd / name).write_text("x\n")
    git(cwd, "add", name)
    subprocess.run(
        ["git", "-C", str(cwd), "commit", "-q", "-m", name],
        check=True,
        env={**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when},
    )


def test_upstream_state_without_remote_reports_no_remote(tmp_path: Path) -> None:
    local = tmp_path / "solo"
    local.mkdir()
    git(local, "init", "-q", "-b", "main")
    git(local, "config", "user.email", "t@t")
    git(local, "config", "user.name", "t")
    _commit_dated(local, "a.md", "2020-01-01T00:00:00+0000")
    state = brain_git.upstream_state(local)
    assert (state.remote, state.tracking, state.unpushed, state.oldest_ts) == (
        False,
        False,
        0,
        None,
    )


def test_upstream_state_remote_without_upstream_is_not_tracking(repo: Path) -> None:
    git(repo, "branch", "--unset-upstream")
    state = brain_git.upstream_state(repo)
    assert state.remote is True and state.tracking is False


def test_upstream_state_counts_unpushed_commits_and_oldest_timestamp(repo: Path) -> None:
    git(repo, "push", "-q", "-u", "origin", "main")
    _commit_dated(repo, "old.md", "2020-01-01T00:00:00+0000")
    _commit_dated(repo, "b.md", "2026-12-01T00:00:00+0000")
    _commit_dated(repo, "c.md", "2026-12-02T00:00:00+0000")
    state = brain_git.upstream_state(repo)
    expected = datetime.fromisoformat("2020-01-01T00:00:00+00:00").timestamp()
    assert (state.remote, state.tracking, state.unpushed) == (True, True, 3)
    assert state.oldest_ts == expected


def test_upstream_state_after_push_has_nothing_unpushed(repo: Path) -> None:
    git(repo, "push", "-q", "-u", "origin", "main")
    state = brain_git.upstream_state(repo)
    assert (state.tracking, state.unpushed, state.oldest_ts) == (True, 0, None)
