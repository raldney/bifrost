"""`bifrost.policy`: the config a phase is judged by comes from its base, not from its own edits."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import commit_file, git

from bifrost import policy
from bifrost.errors import BifrostError

CONFIG = ".bifrost/config.toml"
STRICT = 'critical_paths = ["strict/"]\n'
LOOSE = 'critical_paths = ["loose/"]\n'


def write(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / CONFIG).write_text(text)


def publish(repo: Path, text: str) -> str:
    """Commits the config on `main` and pushes it. Returns the commit."""
    commit_file(repo, CONFIG, text, "config")
    git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD")


def critical(found: policy.Policy) -> tuple[str, ...]:
    return found.config.critical_paths


def test_reads_the_base_and_says_so(repo: Path) -> None:
    commit = publish(repo, STRICT)

    found = policy.read(repo, "main")

    assert critical(found) == ("strict/",)
    assert (found.source, found.ref, found.commit) == (
        "origin",
        "refs/remotes/origin/main",
        commit,
    )


def test_uncommitted_edit_in_the_main_checkout_changes_nothing(repo: Path) -> None:
    publish(repo, STRICT)
    write(repo, LOOSE)

    assert critical(policy.read(repo, "main")) == ("strict/",)


def test_commit_on_the_phase_branch_changes_nothing(repo: Path) -> None:
    publish(repo, STRICT)
    git(repo, "checkout", "-q", "-b", "feat/aud-1")
    commit_file(repo, CONFIG, LOOSE)

    assert critical(policy.read(repo, "main")) == ("strict/",)


def test_origin_wins_over_the_local_base(repo: Path) -> None:
    publish(repo, STRICT)
    commit_file(repo, CONFIG, LOOSE)

    assert critical(policy.read(repo, "main")) == ("strict/",)


def test_local_base_when_origin_does_not_have_it(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "local-only")
    commit_file(repo, CONFIG, STRICT)
    write(repo, LOOSE)

    found = policy.read(repo, "local-only")

    assert critical(found) == ("strict/",)
    assert (found.source, found.ref) == ("local", "refs/heads/local-only")


def test_base_without_the_file_falls_back_to_the_main_checkout(repo: Path) -> None:
    write(repo, LOOSE)

    found = policy.read(repo, "main")

    assert critical(found) == ("loose/",)
    assert (found.source, found.ref, found.commit) == ("checkout", None, None)


def test_local_base_is_not_consulted_when_origin_exists_without_the_file(repo: Path) -> None:
    commit_file(repo, CONFIG, STRICT)
    write(repo, LOOSE)

    found = policy.read(repo, "main")

    assert (critical(found), found.source) == (("loose/",), "checkout")


def test_unknown_base_falls_back_to_the_main_checkout(repo: Path) -> None:
    write(repo, LOOSE)

    found = policy.read(repo, "absent")

    assert (critical(found), found.source) == (("loose/",), "checkout")


def test_no_file_anywhere_gives_the_defaults(repo: Path) -> None:
    found = policy.read(repo, "main")

    assert (critical(found), found.source) == ((), "checkout")


def test_asked_from_a_worktree_the_fallback_is_still_the_main_checkout(repo: Path) -> None:
    write(repo, STRICT)
    worktree = repo.parent / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat/aud-1", str(worktree))
    write(worktree, LOOSE)

    assert critical(policy.read(worktree, "main")) == ("strict/",)


@pytest.mark.parametrize("shadow", ["branch", "tag"])
def test_a_local_name_cannot_shadow_origin(repo: Path, shadow: str) -> None:
    publish(repo, STRICT)
    git(repo, "checkout", "-q", "-b", "evil")
    commit_file(repo, CONFIG, LOOSE)
    git(repo, shadow, "origin/main", "HEAD")

    assert critical(policy.read(repo, "main")) == ("strict/",)


def test_a_replace_ref_does_not_change_the_base(repo: Path) -> None:
    strict = publish(repo, STRICT)
    git(repo, "checkout", "-q", "-b", "evil")
    commit_file(repo, CONFIG, LOOSE)
    git(repo, "replace", strict, git(repo, "rev-parse", "HEAD"))

    assert critical(policy.read(repo, "main")) == ("strict/",)


@pytest.mark.parametrize(
    ("content", "snippet"),
    [
        (b"not toml [", "invalid TOML"),
        (b"nada = 1\n", "nada"),
        (b"max_agents = 0\n", "max_agents"),
        (b'units_glob = "\xff"\n', "UTF-8"),
    ],
)
def test_invalid_file_on_the_base_is_an_error(repo: Path, content: bytes, snippet: str) -> None:
    write(repo, "")
    (repo / CONFIG).write_bytes(content)
    git(repo, "add", CONFIG)
    git(repo, "commit", "-q", "-m", "broken")
    git(repo, "push", "-q", "origin", "main")
    write(repo, LOOSE)

    with pytest.raises(BifrostError) as refused:
        policy.read(repo, "main")

    assert refused.value.code == "CONFIG_INVALID"
    assert f"refs/remotes/origin/main:{CONFIG}" in str(refused.value)
    assert snippet in str(refused.value)


def test_empty_file_on_the_base_means_the_defaults(repo: Path) -> None:
    publish(repo, "")
    write(repo, LOOSE)

    found = policy.read(repo, "main")

    assert (critical(found), found.source) == ((), "origin")


def test_old_keys_on_the_base_are_accepted(repo: Path) -> None:
    publish(repo, 'criticos = ["strict/"]\n')

    assert critical(policy.read(repo, "main")) == ("strict/",)


def test_symlink_on_the_base_is_refused(repo: Path) -> None:
    (repo / ".bifrost").mkdir()
    (repo / CONFIG).symlink_to("elsewhere.toml")
    git(repo, "add", CONFIG)
    git(repo, "commit", "-q", "-m", "link")
    git(repo, "push", "-q", "origin", "main")

    with pytest.raises(BifrostError) as refused:
        policy.read(repo, "main")

    assert refused.value.code == "CONFIG_INVALID"


def test_unreadable_base_is_an_error_not_a_fallback(repo: Path) -> None:
    publish(repo, STRICT)
    blob = git(repo, "rev-parse", f"HEAD:{CONFIG}")
    write(repo, LOOSE)
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()

    with pytest.raises(BifrostError) as refused:
        policy.read(repo, "main")

    assert refused.value.code == "GIT_FAILED"


def test_outside_a_repository_is_an_error(tmp_path: Path) -> None:
    write(tmp_path, LOOSE)

    with pytest.raises(BifrostError) as refused:
        policy.read(tmp_path, "main")

    assert refused.value.code == "GIT_FAILED"
