# pyright: reportPrivateUsage=false
"""Native merge of an APPROVED phase (`bifrost merge PHASE`), with no project script.

Order: the phase branch's HEAD must be the approved review's `head_sha`; `[merge].checks` run in
the phase's worktree; `git merge --no-ff` of that exact sha into the PHASE's `base_branch` (the one
in the database) in the integration checkout (`[merge].worktree`, or `repo`); push with 3 attempts;
the phase is marked MERGED only after git proves the sha is an ancestor of the remote base; then
`[merge].after` hooks run. The owner's confirmation (TTY + typing the id) is the caller's job.

`merge_batch` (`bifrost merge --queue --batch`) merges several approved phases locally, runs
`[merge].checks` ONCE on the combined result, in the integration checkout, and pushes once. Phases
that pass alone can break each other; this is where that shows. When the combined result fails,
the first phase whose arrival breaks it is found by bisection, left out and handed back to its
author, and the rest is tried again.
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
from bifrost.log import log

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
    con: sqlite3.Connection,
    f: sqlite3.Row,
    r: sqlite3.Row,
    *,
    for_pr: bool = False,
    together: frozenset[str] = frozenset(),
) -> None:
    """A stacked branch carries its parent's commits: it is not merged while the parent's work is
    not in the base. A PR may be opened while the parent has its own PR open, which it targets.
    A dropped parent's commits may go in with the child, but only under a review made after the
    drop: an earlier one compared against the parent's branch and never saw them. `together` are
    the phases merged in the same run, before this one: a parent among them holds nothing back."""
    parent_id = f["stacked_on"]
    if not parent_id or parent_id in together:
        return
    parent = con.execute("SELECT * FROM phases WHERE id=?", (parent_id,)).fetchone()
    if parent is None or parent["merged_sha"]:
        return
    if parent["dropped_at"] is not None:
        if r["created_at"] > parent["dropped_at"]:
            return
        reason = (
            f"was dropped after review {r['id']}: rebase the branch onto {f['base_branch']} "
            f"without the commits of {parent_id}, then ask for a new review"
        )
    elif for_pr and core.phase_status(con, parent_id) == "PR_OPEN":
        return
    else:
        reason = f"is not merged yet: merge {parent_id} first"
    raise BifrostError(
        f"phase {f['id']} stacks on {parent_id}, which {reason}", code="MERGE_PARENT_PENDING"
    )


def prepare(
    con: sqlite3.Connection, repo: Path, phase_id: str, *, together: frozenset[str] = frozenset()
) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Pre-flight (before asking the owner): returns (phase, approved review); refuses if the
    branch's HEAD is not the approved sha, or the phase it stacks on holds it back. It serves
    both the merge and the PR, so it applies the PR's rule: `merge_phase` adds the stricter one."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    r = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict='approved' ORDER BY id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    check_parent(con, f, r, for_pr=True, together=together)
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
        unmerged = git(
            integration_checkout, "diff", "--name-only", "--diff-filter=U", "-z", check=False
        ).stdout
        conflicting = [a for a in unmerged.split("\0") if a]
        git(integration_checkout, "merge", "--abort", check=False)
        returned = ""
        if conflicting:  # a real conflict, not another failure: the author can fix it
            review = core.return_for_conflict(con, phase_id, r["id"], conflicting)
            returned = (
                f"\nthe phase went back to {r['implemented_by']} as review {review} "
                "(changes_requested)"
            )
        raise BifrostError(
            f"merge of {sha[:8]} into {base} failed (conflict?); the merge was aborted:\n"
            + (m.stdout + m.stderr).strip()
            + returned,
            code="MERGE_CONFLICT",
        )
    _push(integration_checkout, base)
    _mark_merged(con, integration_checkout, f, r)
    _after_hooks(cfg, integration_checkout, f, r)
    return {"phase": phase_id, "review": r["id"], "merge": "ok", "sha": sha}


def _push(integration_checkout: Path, base: str) -> None:
    git = core._git
    error = ""
    for _ in range(PUSH_ATTEMPTS):
        p = git(integration_checkout, "push", "-q", "origin", base, check=False)
        if p.returncode == 0:
            return
        error = (p.stderr or p.stdout).strip()
        git(integration_checkout, "fetch", "-q", "origin", base, check=False)
        git(integration_checkout, "merge", "--no-edit", "-q", f"origin/{base}", check=False)
    raise BifrostError(
        f"push of {base} failed {PUSH_ATTEMPTS} times: {error}\nthe merge commit is local in "
        f"{integration_checkout}; push it by hand and run `bifrost merge` again",
        code="MERGE_PUSH_FAILED",
    )


def _mark_merged(
    con: sqlite3.Connection, integration_checkout: Path, f: sqlite3.Row, r: sqlite3.Row
) -> None:
    """After the push: git proves the sha is in the remote base and the phase becomes MERGED."""
    phase_id, base, sha = f["id"], f["base_branch"], r["head_sha"]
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


def _after_hooks(cfg: Config, integration_checkout: Path, f: sqlite3.Row, r: sqlite3.Row) -> None:
    """The `[merge].after` hooks of a phase that is already MERGED."""
    phase_id, base, branch = f["id"], f["base_branch"], f["branch"]
    # both spellings of the phase variable, so hooks written for the old name keep working
    hook_env = {**os.environ, **env.both("BIFROST_PHASE", phase_id), "BIFROST_BRANCH": branch,
                "BIFROST_BASE_BRANCH": base, "BIFROST_REVIEW": str(r["id"])}  # fmt: skip
    for cmd in cfg.merge.after:
        res = _run_command(cmd, integration_checkout, hook_env)
        if res.returncode != 0:
            raise _failure("MERGE_HOOK_FAILED", cmd, res, integration_checkout)


# ── batch ────────────────────────────────────────────────────────────────────────────────────

Item = tuple[sqlite3.Row, sqlite3.Row]  # (phase, approved review)


def _message(f: sqlite3.Row) -> str:
    return f"merge: {f['phase']} {f['title']} ({f['branch']} -> {f['base_branch']})"


def _changed(checkout: Path) -> list[str]:
    """Tracked files with uncommitted changes in the checkout."""
    out = core._git(checkout, "status", "--porcelain", "--untracked-files=no", check=False).stdout
    return [line[3:] for line in out.splitlines() if line.strip()]


def _back_to(checkout: Path, start: str) -> None:
    """Undoes this run's merges: the checkout goes back to `start`. The checkout was clean when
    the batch began, so a tracked file changed since is somebody's edit (without
    `[merge].worktree` this is the owner's own repository) or something a check wrote: it is
    not thrown away. The batch stops, with the merges undone around those changes."""
    changed = _changed(checkout)
    if not changed:
        core._git(checkout, "reset", "-q", "--hard", start)
        return
    # --keep moves the branch and keeps local changes; it refuses when one of them is in a
    # file the undone merges touched, and then the checkout is left exactly as it is
    kept = core._git(checkout, "reset", "-q", "--keep", start, check=False).returncode == 0
    state = (
        f"the batch's local merges were undone and the changes kept (HEAD is back at {start[:8]})"
        if kept
        else f"nothing was touched: the batch's merges are still local and NOT pushed; undo "
        f"them with `git reset --keep {start[:8]}` once the changes are saved"
    )
    raise BifrostError(
        f"the integration checkout {checkout} got uncommitted changes while the batch ran "
        f"({', '.join(changed[:5])}{', ...' if len(changed) > 5 else ''}); {state}. Commit or "
        "stash them (or give the merge its own checkout with `[merge].worktree`) and run again",
        code="MERGE_DIRTY",
    )


def _pile(checkout: Path, start: str, items: list[Item]) -> list[tuple[Item, list[str]]]:
    """Puts the checkout back at `start` and merges each item in order. Returns the items that
    did not merge, each with its conflicting files; their merges are aborted, the others stay.
    A merge that fails with no conflicting file (no git identity, a hook that refuses) is not
    the phase's fault: the checkout goes back to `start` and the error is raised."""
    git = core._git
    _back_to(checkout, start)
    failed: list[tuple[Item, list[str]]] = []
    for f, r in items:
        m = git(checkout, "merge", "--no-ff", "-q", "-m", _message(f), r["head_sha"], check=False)
        if m.returncode == 0:
            continue
        unmerged = git(checkout, "diff", "--name-only", "--diff-filter=U", "-z", check=False).stdout
        git(checkout, "merge", "--abort", check=False)
        files = [a for a in unmerged.split("\0") if a]
        if not files:
            _back_to(checkout, start)
            raise BifrostError(
                f"merge of {f['id']} ({r['head_sha'][:8]}) failed, and not because of a conflict; "
                "nothing was merged and no phase was returned:\n" + (m.stdout + m.stderr).strip(),
                code="MERGE_FAILED",
            )
        failed.append(((f, r), files))
    return failed


def _combined_failure(
    checkout: Path, cfg: Config
) -> tuple[str, subprocess.CompletedProcess[str]] | None:
    """The first `[merge].checks` command that fails on what the checkout holds now, or None."""
    for cmd in cfg.merge.checks:
        res = _run_command(cmd, checkout / cfg.merge.cwd)
        if res.returncode != 0:
            return cmd, res
    return None


def _culprit(checkout: Path, cfg: Config, start: str, items: list[Item]) -> Item:
    """All of `items` together fail the checks and the base alone passes: the first item whose
    arrival breaks the result, found by halving (about log2(n) runs of the checks)."""
    low, high = 1, len(items)  # the shortest failing prefix has `low`..`high` items
    while low < high:
        middle = (low + high) // 2
        _pile(checkout, start, items[:middle])
        if _combined_failure(checkout, cfg) is None:
            low = middle + 1
        else:
            high = middle
    return items[low - 1]


def _without(items: list[Item], gone: str, skipped: list[dict[str, str]]) -> list[Item]:
    """`items` minus the phase `gone` and every phase stacked on it (their branches carry its
    commits); those are listed in `skipped` and stay APPROVED."""
    out = {gone}
    for f, _ in items:  # parents come first, so one pass reaches the whole stack
        if f["stacked_on"] in out and f["id"] not in out:
            out.add(f["id"])
            skipped.append(
                {"phase": f["id"], "reason": f"stacked on {f['stacked_on']}, left out"}
            )
    return [(f, r) for f, r in items if f["id"] not in out]


def _batch_base(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    base: str,
    items: list[Item],
    result: dict[str, list[Any]],
) -> None:
    """The batch of one base branch. What happens is added to `result` as it happens, so an
    error raised halfway leaves there what was already returned to an author."""
    checkout = _integration(repo, cfg, base)
    git = core._git
    git(checkout, "fetch", "-q", "origin", base, check=False)
    git(checkout, "merge", "--ff-only", "-q", f"origin/{base}", check=False)
    start = git(checkout, "rev-parse", "HEAD").stdout.strip()
    try:
        items = _settle(con, cfg, checkout, start, items, result["returned"], result["skipped"])
    except BaseException as stopped:
        # interrupted (Ctrl-C during the checks) or failed: the merges piled so far are local
        # and unchecked, and the next merge would push them along with its own
        git(checkout, "merge", "--abort", check=False)
        if isinstance(stopped, BifrostError) and stopped.code == "MERGE_DIRTY":
            raise  # `_back_to` already did what it could, and its message says what is left
        try:
            _back_to(checkout, start)
        except BifrostError as left:
            # the checkout could not simply be reset (it has changes): what `left` says about
            # merges still local must reach the owner along with what stopped the batch
            log(f"merge --batch: {left}")
            if isinstance(stopped, BifrostError):
                raise BifrostError(f"{stopped}\n\n{left}", code=stopped.code) from stopped
        raise
    if not items:
        _back_to(checkout, start)
        return
    _push(checkout, base)
    # everything is in the remote base now: one phase's failure must not leave the others
    # APPROVED, so each is settled on its own and what went wrong is reported, not raised
    for f, r in items:
        try:
            _mark_merged(con, checkout, f, r)
            result["merged"].append(f["id"])
            _after_hooks(cfg, checkout, f, r)
        except BifrostError as e:
            result["failed"].append({"phase": f["id"], "code": e.code, "reason": str(e)})


def _settle(
    con: sqlite3.Connection,
    cfg: Config,
    checkout: Path,
    start: str,
    items: list[Item],
    returned: list[dict[str, Any]],
    skipped: list[dict[str, str]],
) -> list[Item]:
    """Leaves in the checkout the largest set of `items` that merges and passes the checks
    together, and returns it; what left is added to `returned` and `skipped`."""
    base = items[0][0]["base_branch"]
    base_checked = False
    while items:
        conflicts = _pile(checkout, start, items)
        if conflicts:
            for (f, r), files in conflicts:
                if (f, r) not in items:
                    continue  # stacked on one that just left: it conflicts only because of that
                review = core.return_for_conflict(con, f["id"], r["id"], files)
                returned.append({"phase": f["id"], "reason": "merge conflict", "review": review})
                items = _without(items, f["id"], skipped)
            continue  # pile again without them
        failure = _combined_failure(checkout, cfg)
        if failure is None:
            break
        if not base_checked:  # do not blame a phase for a base that was already broken
            _pile(checkout, start, [])
            if (broken := _combined_failure(checkout, cfg)) is not None:
                raise _failure("MERGE_CHECK_FAILED", broken[0], broken[1], checkout / cfg.merge.cwd)
            base_checked = True
        f, r = _culprit(checkout, cfg, start, items)
        cmd, res = failure
        tail = "\n".join((res.stdout + res.stderr).strip().splitlines()[-15:])
        finding = {
            "file": "(merge)", "line": 0, "severity": "BLOCKER",
            "problem": f"`{cmd}` fails once this phase is merged with the others approved",
            "expected": f"merge origin/{base} into the branch after the others land, fix, commit "
            "and request review again",
        }  # fmt: skip
        review = core.return_to_author(
            con, f["id"], r["id"], [finding],
            f"$ {cmd}  (exit {res.returncode})\n{tail}", reason="batch_check_failed",
        )  # fmt: skip
        returned.append({"phase": f["id"], "reason": f"`{cmd}` failed", "review": review})
        items = _without(items, f["id"], skipped)
    return items


def merge_batch(
    con: sqlite3.Connection, repo: Path, cfg: Config, phase_ids: list[str]
) -> dict[str, Any]:
    """Merges the approved phases `phase_ids` (parents before the phases stacked on them) as one
    batch per base branch. Returns `merged`, `returned` (handed back to the author: a conflict,
    or the phase that breaks the combined result), `skipped` (stacked on one that left) and
    `failed` (pushed, but its proof in git or one of its `[merge].after` hooks failed; a phase
    whose hook failed is in `merged` too).

    An error that stops one base (a dirty checkout, a base that fails the checks alone, a push
    refused) is raised only while nothing happened yet. Once a phase was merged or returned, the
    result is what the owner needs: the phases of that base are listed in `failed` with the
    error and stay APPROVED (one entry with an empty `phase` when none was left), and the
    other bases still run.

    The integration checkout is reset to where it started between attempts; `_integration`
    already refused a checkout with uncommitted changes, so only this run's merges are undone.
    A tracked file changed while the batch runs stops it with MERGE_DIRTY instead of being
    reset away (`_back_to`)."""
    together = frozenset(phase_ids)
    items = [prepare(con, repo, p, together=together) for p in phase_ids]
    for f, r in items:  # `prepare` has the PR's rule; a merge wants the parent in the base
        check_parent(con, f, r, together=together)
    result: dict[str, list[Any]] = {"merged": [], "returned": [], "skipped": [], "failed": []}
    for base in dict.fromkeys(f["base_branch"] for f, _ in items):
        mine = [x for x in items if x[0]["base_branch"] == base]
        try:
            _batch_base(con, repo, cfg, base, mine, result)
        except BifrostError as e:
            if not (result["merged"] or result["returned"]):
                raise
            settled = {x["phase"] for key in ("returned", "skipped") for x in result[key]}
            stopped = [f["id"] for f, _ in mine if f["id"] not in settled]
            log(f"merge --batch: base {base} stopped: {e}")
            # with every phase of the base already returned, the error still has to be told
            result["failed"] += [
                {"phase": p, "base": base, "code": e.code, "reason": str(e)}
                for p in stopped or [""]
            ]
    return result
