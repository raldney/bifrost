"""Whether, and by which merge commit, a branch is already on its base.

A pure reader of git: one `git log` of the base, then every question is answered in memory, so
hundreds of phases cost one read. No database and no writes. Branch names are only compared as
text; the base ref, the one value that reaches git, is first resolved to a commit id.

Proofs, in order: (1) the approved head is the second parent of a merge reachable from the base;
(2) the subject of a merge ends with ` (<branch> -> <base>)`, what `bifrost merge` writes. A head
that is merely an ancestor of the base proves nothing: a branch just created is one.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import BifrostError

_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{40})\b")
_FORMAT = "%H%x00%P%x00%ct%x00%s%x00%B"
_FIELDS = 5


@dataclass(frozen=True)
class Proven:
    sha: str  # the merge commit
    merged_at: float  # its committer date, epoch seconds
    method: Literal["head", "subject"]


@dataclass(frozen=True)
class NotProven:
    reason: Literal["reverted", "duplicate_subject", "no_second_parent", "not_found"]
    detail: str


@dataclass(frozen=True)
class _Commit:
    sha: str
    parents: tuple[str, ...]
    date: float
    subject: str


@dataclass(frozen=True)
class History:
    """Everything reachable from the base, not only its first-parent line."""

    commits: tuple[_Commit, ...]
    reverted: frozenset[str]

    def prove(self, branch: str, base: str, approved_head: str | None) -> Proven | NotProven:
        """`base` is the branch name written in merge subjects, not necessarily the ref read."""
        by_head = [c for c in self.commits if c.parents[1:2] == (approved_head,)]
        if by_head:
            # the same head merged again after a revert: the merge still standing is the proof
            live = [c for c in by_head if c.sha not in self.reverted]
            return _proof(min(live or by_head, key=lambda c: (c.date, c.sha)), "head", self)
        suffix = f" ({branch} -> {base})"
        named = [c for c in self.commits if c.subject.endswith(suffix)]
        merges = [c for c in named if len(c.parents) > 1]
        if len(merges) > 1:
            return NotProven(
                "duplicate_subject", f"several merges end with{suffix}: {_ids(merges)}"
            )
        if merges:
            return _proof(merges[0], "subject", self)
        if named:
            return NotProven(
                "no_second_parent",
                f"{_ids(named)} ends with{suffix} but is not a merge (squash or rebase)",
            )
        return NotProven(
            "not_found",
            f"no merge of {branch} into {base} found; a squash, a rebase or a custom message "
            "leaves no proof without an approved review",
        )


def _proof(
    commit: _Commit, method: Literal["head", "subject"], history: History
) -> Proven | NotProven:
    if commit.sha in history.reverted:
        return NotProven("reverted", f"the merge {commit.sha[:12]} was reverted on the base")
    return Proven(commit.sha, commit.date, method)


def _ids(commits: Sequence[_Commit]) -> str:
    return ", ".join(c.sha[:12] for c in commits)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)


def _commit_id(repo: Path, ref: str) -> str:
    if "\0" not in ref:
        r = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")
        if r.returncode == 0:
            return r.stdout.decode().strip()
    raise BifrostError(f"base '{ref}' is not a commit of this repository", code="BASE_NOT_FOUND")


def read_history(repo: Path, base_ref: str) -> History:
    """Reads the history of `base_ref` once. Refuses with `BASE_NOT_FOUND` or `GIT_FAILED`."""
    tip = _commit_id(repo, base_ref)
    r = _git(
        repo, "log", "-z", "--no-show-signature", "--encoding=UTF-8", f"--format={_FORMAT}", tip
    )
    if r.returncode != 0:
        error = r.stderr.decode(errors="replace").strip()
        raise BifrostError(f"git log of '{base_ref}' failed: {error}", code="GIT_FAILED")
    # -z ends every record with NUL and a message cannot hold one, so the fields never shift
    fields = r.stdout.decode("utf-8", errors="replace").split("\0")[:-1]
    commits: list[_Commit] = []
    reverted: set[str] = set()
    for i in range(0, len(fields), _FIELDS):
        sha, parents, date, subject, body = fields[i : i + _FIELDS]
        commits.append(_Commit(sha, tuple(parents.split()), float(date), subject))
        reverted.update(_REVERTS.findall(body))
    return History(tuple(commits), frozenset(reverted))
