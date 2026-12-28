# pyright: reportPrivateUsage=false
"""Native merge of an APPROVED phase (`bifrost merge PHASE`), with no project script.

Order: the phase branch's HEAD must be the approved review's `head_sha`; `[merge].checks` run in
the phase's worktree; `git merge --no-ff` of that exact sha into the PHASE's `base_branch` (the one
in the database) in the integration checkout (`[merge].worktree`, or `repo`); push with 3 attempts;
the phase is marked MERGED only after git proves the sha is an ancestor of the remote base; then
`[merge].after` hooks run. The owner's confirmation (TTY + typing the id) is the caller's job.
"""

import os
import shlex
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from bifrost import core, env
from bifrost.config import Config
from bifrost.errors import BifrostError

PUSH_ATTEMPTS = 3
TIMEOUT_CMD_S = 1800


def _run_command(
    cmd: str, cwd: Path, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            shlex.split(cmd), cwd=cwd, capture_output=True, text=True, check=False,
            timeout=TIMEOUT_CMD_S, env=environment,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"{type(e).__name__}: {e}")


def _failure(code: str, cmd: str, r: subprocess.CompletedProcess[str], cwd: Path) -> BifrostError:
    output = "\n".join((r.stdout + r.stderr).strip().splitlines()[-40:])
    return BifrostError(f"$ {cmd}  (exit {r.returncode}, cwd {cwd})\n{output}", code=code)


def _worktree_of_branch(repo: Path, branch: str) -> Path | None:
    output = core._git(repo, "worktree", "list", "--porcelain").stdout
    current: str | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            current = line[9:]
        elif line == f"branch refs/heads/{branch}" and current:
            return Path(current)
    return None


def _branch_head(repo: Path, branch: str) -> str:
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        r = core._git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    raise BifrostError(f"branch {branch!r} of the phase does not exist", code="MERGE_NO_BRANCH")


def _integration(repo: Path, cfg: Config, base: str) -> Path:
    chosen = cfg.merge.worktrees.get(base, cfg.merge.worktree)  # map > single > repo
    destination = repo if chosen is None else repo / chosen
    if not destination.is_dir():
        raise BifrostError(
            f"integration checkout {destination} does not exist", code="MERGE_NO_WORKTREE"
        )
    current = core._git(destination, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if current != base:
        raise BifrostError(
            f"integration checkout {destination} is on '{current}', the phase's base is '{base}': "
            "point `[merge].worktree` to a checkout of that base",
            code="MERGE_WRONG_BASE",
        )
    if core._git(destination, "status", "--porcelain").stdout.strip():
        raise BifrostError(
            f"integration checkout {destination} has uncommitted changes", code="MERGE_DIRTY"
        )
    return destination


def check_parent(
    con: sqlite3.Connection, f: sqlite3.Row, r: sqlite3.Row, *, for_pr: bool = False
) -> None:
    """A stacked branch carries its parent's commits: it is not merged while the parent's work is
    not in the base. A PR may be opened while the parent has its own PR open, which it targets.
    A dropped parent's commits may go in with the child, but only under a review made after the
    drop: an earlier one compared against the parent's branch and never saw them."""
    parent_id = f["stacked_on"]
    if not parent_id:
        return
    parent = con.execute("SELECT * FROM phases WHERE id=?", (parent_id,)).fetchone()
    if parent is None or parent["merged_sha"]:
        return
    if parent["dropped_at"] is not None:
        if r["created_at"] > parent["dropped_at"]:
            return
        reason = f"was dropped after review {r['id']}: ask for a new review"
    elif for_pr and core.phase_status(con, parent_id) == "PR_OPEN":
        return
    else:
        reason = f"is not merged yet: merge {parent_id} first"
    raise BifrostError(
        f"phase {f['id']} stacks on {parent_id}, which {reason}", code="MERGE_PARENT_PENDING"
    )


def prepare(con: sqlite3.Connection, repo: Path, phase_id: str) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Pre-flight (before asking the owner): returns (phase, approved review); refuses if the
    branch's HEAD is not the approved sha, or the phase it stacks on holds it back. It serves
    both the merge and the PR, so it applies the PR's rule: `merge_phase` adds the stricter one."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    r = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict='approved' ORDER BY id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    check_parent(con, f, r, for_pr=True)
    head = _branch_head(repo, f["branch"])
    if head != r["head_sha"]:
        raise BifrostError(
            f"HEAD of {f['branch']} is {head[:8]} but the approved review {r['id']} is "
            f"{r['head_sha'][:8]}: new commits after the approval; ask for a new review",
            code="MERGE_HEAD_DIVERGED",
        )
    return f, r


def _checks(repo: Path, cfg: Config, branch: str) -> None:
    if not cfg.merge.checks:
        return
    wt = _worktree_of_branch(repo, branch)
    if wt is None:
        raise BifrostError(
            f"no worktree has {branch} checked out to run the checks", code="MERGE_NO_WORKTREE"
        )
    for cmd in cfg.merge.checks:
        res = _run_command(cmd, wt / cfg.merge.cwd)
        if res.returncode != 0:
            raise _failure("MERGE_CHECK_FAILED", cmd, res, wt / cfg.merge.cwd)


def merge_phase(
    con: sqlite3.Connection, repo: Path, cfg: Config, phase_id: str, *, message: str = ""
) -> dict[str, Any]:
    f, r = prepare(con, repo, phase_id)
    check_parent(con, f, r)
    base, sha, branch = f["base_branch"], r["head_sha"], f["branch"]
    _checks(repo, cfg, branch)
    integration_checkout = _integration(repo, cfg, base)
    git = core._git
    msg = message or f"merge: {f['phase']} {f['title']} ({branch} -> {base})"
    git(integration_checkout, "fetch", "-q", "origin", base, check=False)
    git(integration_checkout, "merge", "--ff-only", "-q", f"origin/{base}", check=False)
    m = git(integration_checkout, "merge", "--no-ff", "-q", "-m", msg, sha, check=False)
    if m.returncode != 0:
        git(integration_checkout, "merge", "--abort", check=False)
        raise BifrostError(
            f"merge of {sha[:8]} into {base} failed (conflict?); the merge was aborted:\n"
            + (m.stdout + m.stderr).strip(),
            code="MERGE_CONFLICT",
        )
    error = ""
    for _ in range(PUSH_ATTEMPTS):
        p = git(integration_checkout, "push", "-q", "origin", base, check=False)
        if p.returncode == 0:
            error = ""
            break
        error = (p.stderr or p.stdout).strip()
        git(integration_checkout, "fetch", "-q", "origin", base, check=False)
        git(integration_checkout, "merge", "--no-edit", "-q", f"origin/{base}", check=False)
    if error:
        raise BifrostError(
            f"push of {base} failed {PUSH_ATTEMPTS} times: {error}\nthe merge commit is local in "
            f"{integration_checkout}; push it by hand and run `bifrost merge` again",
            code="MERGE_PUSH_FAILED",
        )
    core._verify_merge(integration_checkout, base, sha, fetch=True)
    with core.transaction(con):
        con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, phase_id))
        con.execute("UPDATE reviews SET verdict='merged', acked=0 WHERE id=?", (r["id"],))
        core._event(
            con,
            "review_decided",
            "owner",
            phase_id,
            core._now(None),
            review=r["id"],
            verdict="merged",
        )
    # both spellings of the phase variable, so hooks written for the old name keep working
    hook_env = {**os.environ, **env.both("BIFROST_PHASE", phase_id), "BIFROST_BRANCH": branch,
                "BIFROST_BASE_BRANCH": base, "BIFROST_REVIEW": str(r["id"])}  # fmt: skip
    for cmd in cfg.merge.after:
        res = _run_command(cmd, integration_checkout, hook_env)
        if res.returncode != 0:
            raise _failure(
                "MERGE_HOOK_FAILED", cmd, res, integration_checkout
            )  # the phase is already MERGED
    return {"phase": phase_id, "review": r["id"], "merge": "ok", "sha": sha}
