# pyright: reportPrivateUsage=false
"""`bifrost gc`: removes the worktrees of phases that are over.

A phase's worktree and branch stay after the merge, and they add up: disk, stale checkouts and
confused `git worktree list` output. This removes the worktree of every MERGED or DROPPED phase,
and the local branch of a MERGED one once git confirms its head is in the remote base. A worktree
with uncommitted files is never touched, and a DROPPED phase keeps its branch: it may hold work
nobody merged.
"""

import sqlite3
from pathlib import Path
from typing import Any

from bifrost import core

_OVER = ("MERGED", "DROPPED")


def _branch_is_merged(repo: Path, branch: str, base: str, sha: str) -> bool:
    head = core._git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if head.returncode != 0 or head.stdout.strip() != sha:
        return False  # no such branch, or it moved after the merge
    inside = core._git(repo, "merge-base", "--is-ancestor", sha, f"origin/{base}", check=False)
    return inside.returncode == 0


def _remove_worktree(repo: Path, path: Path, dry_run: bool) -> str | None:
    """Removes the worktree at `path` (a folder already gone counts as removed). Returns why it
    was left alone, or None."""
    if not path.is_dir():
        return None
    if core._git(path, "status", "--porcelain", check=False).stdout.strip():
        return f"uncommitted files in {path}"
    if dry_run:
        return None
    r = core._git(repo, "worktree", "remove", str(path), check=False)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip()


def _delete_branch(repo: Path, branch: str) -> str | None:
    """Deletes the local branch. Returns git's refusal, or None when it is gone."""
    # a worktree folder removed by hand still holds its branch until git forgets it
    core._git(repo, "worktree", "prune", check=False)
    r = core._git(repo, "branch", "-D", branch, check=False)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip()


def collect(
    con: sqlite3.Connection, repo: Path, *, dry_run: bool = False, now: float | None = None
) -> dict[str, Any]:
    """Removes what is over and says what it did: `removed` (worktrees), `branches` (deleted
    local branches) and `skipped` (phase and reason). With `dry_run` nothing changes. A merged
    phase is looked at again while its branch exists, worktree or not: a branch git refused to
    delete is listed in `skipped` and tried on the next run."""
    now = core._now(now)
    removed: list[str] = []
    branches: list[str] = []
    skipped: list[dict[str, str]] = []
    for f in con.execute("SELECT * FROM phases ORDER BY id").fetchall():
        status = core.phase_status(con, f["id"], now)
        if status not in _OVER:
            continue
        if f["worktree"] is not None:
            path = Path(f["worktree"])
            refusal = _remove_worktree(repo, path, dry_run)
            if refusal is not None:
                skipped.append({"phase": f["id"], "reason": refusal})
                continue
            removed.append(str(path))
            if not dry_run:
                con.execute("UPDATE phases SET worktree=NULL WHERE id=?", (f["id"],))
        merged = status == "MERGED" and _branch_is_merged(
            repo, f["branch"], f["base_branch"], f["merged_sha"]
        )
        if not merged:
            continue
        refusal = None if dry_run else _delete_branch(repo, f["branch"])
        if refusal is None:
            branches.append(f["branch"])
        else:
            skipped.append({"phase": f["id"], "reason": f"branch {f['branch']}: {refusal}"})
    if not dry_run:
        core._git(repo, "worktree", "prune", check=False)
    return {"removed": removed, "branches": branches, "skipped": skipped, "dry_run": dry_run}
