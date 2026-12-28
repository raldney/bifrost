"""`bifrost.gitproof`: whether, and by which commit, a branch was merged into a base."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import commit_file, git

from bifrost import gitproof
from bifrost.errors import BifrostError


def head(repo: Path, ref: str = "HEAD") -> str:
    return git(repo, "rev-parse", ref)


def work(repo: Path, branch: str, base: str = "main") -> str:
    """A branch with one commit of its own; returns its head and leaves `base` checked out."""
    git(repo, "checkout", "-q", "-b", branch, base)
    commit_file(repo, f"{abs(hash(branch))}.txt", msg=f"work of {branch}")
    sha = head(repo)
    git(repo, "checkout", "-q", base)
    return sha


def merge(repo: Path, ref: str, message: str) -> str:
    git(repo, "merge", "--no-ff", "-q", "-m", message, ref)
    return head(repo)


def delivered(repo: Path, branch: str, base: str = "main") -> tuple[str, str]:
    """Merged the way `bifrost merge` does it. Returns (reviewed head, merge commit)."""
    reviewed = work(repo, branch, base)
    return reviewed, merge(repo, reviewed, f"merge: x Title ({branch} -> {base})")


def prove(
    repo: Path, branch: str, approved: str | None = None, base: str = "main"
) -> gitproof.Proven | gitproof.NotProven:
    return gitproof.read_history(repo, base).prove(branch, base, approved)


def reason(proof: gitproof.Proven | gitproof.NotProven) -> str:
    assert isinstance(proof, gitproof.NotProven), proof
    assert proof.detail
    return proof.reason


def test_proven_by_subject_with_sha_and_date(repo: Path) -> None:
    _, merged = delivered(repo, "feat/aud-1")

    proof = prove(repo, "feat/aud-1")

    assert isinstance(proof, gitproof.Proven)
    assert (proof.sha, proof.method) == (merged, "subject")
    assert proof.merged_at == float(git(repo, "show", "-s", "--format=%ct", merged))


def test_proven_by_approved_head_whatever_the_subject(repo: Path) -> None:
    reviewed = work(repo, "feat/aud-1")
    merged = merge(repo, reviewed, "Merge pull request #7")

    proof = prove(repo, "feat/aud-1", reviewed)

    assert isinstance(proof, gitproof.Proven)
    assert (proof.sha, proof.method) == (merged, "head")


@pytest.mark.parametrize(("merged", "asked"), [("aud-10", "aud-1"), ("aud-1", "aud-10")])
def test_a_branch_does_not_match_its_namesake(repo: Path, merged: str, asked: str) -> None:
    delivered(repo, f"feat/{merged}")

    assert reason(prove(repo, f"feat/{asked}")) == "not_found"


def test_the_base_name_is_part_of_the_subject_proof(repo: Path) -> None:
    delivered(repo, "feat/aud-1")

    history = gitproof.read_history(repo, "main")

    assert reason(history.prove("feat/aud-1", "integ", None)) == "not_found"
    assert reason(history.prove("aud-1", "main", None)) == "not_found"


@pytest.mark.parametrize("by_head", [True, False], ids=["head", "subject"])
def test_merge_outside_the_first_parent_line_is_found(repo: Path, by_head: bool) -> None:
    git(repo, "checkout", "-q", "-b", "side", "main")
    reviewed, merged = delivered(repo, "feat/aud-1", base="side")
    git(repo, "checkout", "-q", "main")
    merge(repo, "side", "bring side in")

    history = gitproof.read_history(repo, "main")
    proof = history.prove("feat/aud-1", "side", reviewed if by_head else None)

    assert isinstance(proof, gitproof.Proven)
    assert proof.sha == merged


@pytest.mark.parametrize("approved", [True, False])
def test_branch_just_created_is_not_proven(repo: Path, approved: bool) -> None:
    delivered(repo, "feat/aud-1")
    git(repo, "branch", "feat/aud-2", "main")

    proof = prove(repo, "feat/aud-2", head(repo, "feat/aud-2") if approved else None)

    assert reason(proof) == "not_found"


@pytest.mark.parametrize("by_head", [True, False], ids=["head", "subject"])
def test_reverted_merge_is_not_proven(repo: Path, by_head: bool) -> None:
    reviewed, merged = delivered(repo, "feat/aud-1")
    git(repo, "revert", "-m", "1", "--no-edit", merged)

    proof = prove(repo, "feat/aud-1", reviewed if by_head else None)

    assert reason(proof) == "reverted"
    assert isinstance(proof, gitproof.NotProven)
    assert merged[:12] in proof.detail


def test_head_merged_again_after_a_revert_is_proven_by_the_live_merge(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed, first = delivered(repo, "feat/aud-1")
    git(repo, "revert", "-m", "1", "--no-edit", first)
    git(repo, "checkout", "-q", "-b", "again", f"{first}^1")
    # later than the first one, so only the revert can rule the first one out
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2090-01-01T00:00:00Z")
    second = merge(repo, reviewed, "second try")
    git(repo, "checkout", "-q", "main")
    merge(repo, "again", "bring the second try in")

    proof = prove(repo, "feat/aud-1", reviewed)

    assert isinstance(proof, gitproof.Proven)
    assert proof.sha == second


@pytest.mark.parametrize(
    ("subject", "expected"),
    [("squash (feat/aud-1 -> main)", "no_second_parent"), ("Title (#7)", "not_found")],
)
def test_squash_is_not_proven(repo: Path, subject: str, expected: str) -> None:
    reviewed = work(repo, "feat/aud-1")
    git(repo, "merge", "--squash", "-q", reviewed)
    git(repo, "commit", "-q", "-m", subject)

    proof = prove(repo, "feat/aud-1", reviewed)

    assert reason(proof) == expected
    assert isinstance(proof, gitproof.NotProven)
    assert "squash" in proof.detail


def test_duplicated_subject_is_not_proven_unless_the_head_settles_it(repo: Path) -> None:
    reviewed, merged = delivered(repo, "feat/aud-1")
    git(repo, "branch", "-q", "-D", "feat/aud-1")
    git(repo, "checkout", "-q", "-b", "feat/aud-1", "main")
    commit_file(repo, "more.txt")
    git(repo, "checkout", "-q", "main")
    merge(repo, "feat/aud-1", "merge: x again (feat/aud-1 -> main)")

    assert reason(prove(repo, "feat/aud-1")) == "duplicate_subject"
    proof = prove(repo, "feat/aud-1", reviewed)
    assert isinstance(proof, gitproof.Proven)
    assert proof.sha == merged


@pytest.mark.parametrize("branch", ["-x", "--all", "$(touch${IFS}pwned)", "a;b"])
def test_hostile_branch_names_stay_text(repo: Path, branch: str) -> None:
    reviewed = work(repo, "feat/safe")
    merged = merge(repo, reviewed, f"merge: x ({branch} -> main)")

    proof = prove(repo, branch)

    assert isinstance(proof, gitproof.Proven)
    assert proof.sha == merged
    assert not (repo / "pwned").exists()


@pytest.mark.parametrize("ref", ["--output=written", "-n1", "absent", "a\0b"])
def test_base_ref_that_is_not_a_commit_is_refused(repo: Path, ref: str) -> None:
    with pytest.raises(BifrostError) as refused:
        gitproof.read_history(repo, ref)

    assert refused.value.code == "BASE_NOT_FOUND"
    assert not (repo / "written").exists()


def test_message_that_is_not_utf8_and_has_many_lines(repo: Path) -> None:
    reviewed = work(repo, "feat/aud-1")
    message = repo.parent / "message"
    message.write_bytes(b"merge: caf\xe9 (feat/aud-1 -> main)\n\nbody\n\nmore body\n")
    git(repo, "config", "i18n.commitEncoding", "x-unknown")
    git(repo, "merge", "--no-ff", "-q", "-F", str(message), reviewed)

    assert isinstance(prove(repo, "feat/aud-1"), gitproof.Proven)


def test_history_is_read_once_for_many_phases(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    delivered(repo, "feat/aud-1")
    delivered(repo, "feat/aud-2")
    history = gitproof.read_history(repo, "main")

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("prove() must not run git")

    monkeypatch.setattr(subprocess, "run", forbidden)

    for branch in ("feat/aud-1", "feat/aud-2"):
        assert isinstance(history.prove(branch, "main", None), gitproof.Proven)


def test_reading_writes_nothing(repo: Path) -> None:
    delivered(repo, "feat/aud-1")

    def state() -> list[tuple[str, int]]:
        return sorted((str(p), p.stat().st_mtime_ns) for p in (repo / ".git").rglob("*"))

    before = state()
    prove(repo, "feat/aud-1")

    assert state() == before
