# pyright: reportPrivateUsage=false
"""Native merge of an APPROVED phase (`bifrost merge PHASE`), with no project script.

Order: the phase branch's HEAD must be the approved review's `head_sha`; in the integration
checkout (`[merge].worktree`, or `repo`), brought up to date with `origin`, `git merge --no-ff` of
that exact sha into the PHASE's `base_branch` (the one in the database); `[merge].checks` run on
the MERGED result; push; the phase is marked MERGED only after git proves the sha is an ancestor
of the remote base; then `[merge].after` hooks run. A refused push undoes the merge, updates the
base and does it all again, `PUSH_ATTEMPTS` times at most, so what is pushed has always passed.
The owner's confirmation (TTY + typing the id) is the caller's job; the review and head they saw
are passed as `confirmed` and checked again before the merge, before the push and before any
phase is handed back. One merge runs at a time per repository (`lock`), a local base with commits
`origin` lacks is refused, and a push that worked is always recorded, with a `warning` on the
`review_decided` event if something moved meanwhile.

`checks`, `after` and `cwd` are read from the base commit (`policy.py`), so neither the phase nor
an uncommitted edit chooses them. A check that fails on the merged result, while the base alone
passes, hands the phase back to its author; one that could not run blames nobody.

`merge_batch` (`bifrost merge --queue --batch`) merges several approved phases locally, runs
`[merge].checks` ONCE on the combined result, and pushes once. Phases that pass alone can break
each other; this is where that shows. When the combined result fails, the first phase whose
arrival breaks it is found by bisection, left out and handed back to its author, and the rest is
tried again.
"""

import fcntl
import os
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bifrost import core, env, policy, procs, signals
from bifrost.config import Config
from bifrost.errors import BifrostError
from bifrost.log import log

PUSH_ATTEMPTS = 3
TIMEOUT_CMD_S = 1800

# `_checks` is for `pr.py`: a PR tests the phase's branch, in its worktree
__all__ = [
    "_checks", "check_confirmed", "check_parent", "lock", "merge_batch", "merge_phase", "prepare",
    "warned",
]  # fmt: skip

LOCK_FILE = "bifrost-merge.lock"
FETCH_TIMEOUT_S = 30
_active = 0  # merges this process is running, see `wait_idle`
Confirmation = tuple[int, str]  # (review id, head sha) the owner saw when answering


@contextmanager
def lock(repo: Path) -> Generator[None]:
    """One merge at a time per repository, whichever worktree or client starts it. A second one is
    refused, not queued. The file stays; the lock goes with the process."""
    global _active
    common = core._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    fd = os.open(Path(common.stdout.strip()) / LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BifrostError(
                "another merge is running in this repository; wait for it to end",
                code="MERGE_IN_PROGRESS",
            ) from None
        _active += 1
        try:
            yield
        finally:
            _active -= 1
    finally:
        os.close(fd)


def wait_idle(timeout: float = 10.0) -> None:
    """Waits for a merge running in another thread to end, its clean-up included."""
    end = time.monotonic() + timeout
    while _active and time.monotonic() < end:
        time.sleep(0.05)


@dataclass(frozen=True)
class _Start:
    """Where the checkout was before this run, and the reviewed heads the run may merge on top."""

    sha: str
    heads: frozenset[str]


def _moved(con: sqlite3.Connection, repo: Path, f: sqlite3.Row, r: sqlite3.Row) -> str:
    """How phase `f` differs now from the approved review `r`, or "" when it does not."""
    status = core.phase_status(con, f["id"])
    if status != "APPROVED":
        return f"phase {f['id']} is {status}"
    latest = con.execute(
        "SELECT id, head_sha FROM reviews WHERE phase_id=? AND verdict='approved'"
        " ORDER BY id DESC LIMIT 1",
        (f["id"],),
    ).fetchone()
    if latest is None or (latest["id"], latest["head_sha"]) != (r["id"], r["head_sha"]):
        return f"review {r['id']} is no longer the approved review of {f['id']}"
    try:
        head = _branch_head(repo, f["branch"])
    except BifrostError:
        return ""  # no such branch here (a project script may keep it elsewhere): no new commit
    return "" if head == r["head_sha"] else f"branch {f['branch']} moved to {head[:8]}"


def _stale(why: str) -> BifrostError:
    return BifrostError(
        f"what was confirmed changed ({why}); nothing was pushed: look again and merge again",
        code="MERGE_CONFIRMATION_STALE",
    )


def check_confirmed(con: sqlite3.Connection, repo: Path, f: sqlite3.Row, r: sqlite3.Row) -> None:
    """Refuses unless the phase is still APPROVED by review `r`, with its branch at that head."""
    if why := _moved(con, repo, f, r):
        raise _stale(why)


def _match(r: sqlite3.Row, confirmed: Confirmation | None) -> None:
    if confirmed is not None and (r["id"], r["head_sha"]) != confirmed:
        raise _stale(f"review {confirmed[0]} was confirmed, the approved one is now {r['id']}")


def _execute(cmd: str, cwd: Path, environment: dict[str, str] | None = None) -> procs.Result:
    try:
        args = shlex.split(cmd)
    except ValueError as e:
        return procs.Result("not_started", None, 0.0, "", f"ValueError: {e}")
    return procs.run(args, cwd=cwd, timeout=TIMEOUT_CMD_S, env=environment)


def _completed(cmd: str, res: procs.Result) -> subprocess.CompletedProcess[str]:
    """What `_failure` reads; a command that did not finish is exit 127 with the reason."""
    if res.ended != "finished" or res.exit_code is None:
        why = res.error or f"timed out after {TIMEOUT_CMD_S} s"
        return subprocess.CompletedProcess(cmd, 127, res.output, why)
    return subprocess.CompletedProcess(cmd, res.exit_code, res.output, "")


def _run_command(
    cmd: str, cwd: Path, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return _completed(cmd, _execute(cmd, cwd, environment))


def _check(cmd: str, cwd: Path) -> tuple[procs.Result, subprocess.CompletedProcess[str]]:
    """One `[merge].checks` command."""
    ran = _execute(cmd, cwd, env.for_checks())
    return ran, _completed(cmd, ran)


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
        ran, res = _check(cmd, wt / cfg.merge.cwd)
        if res.returncode != 0:
            code = "MERGE_CHECK_ERROR" if ran.broken else "MERGE_CHECK_FAILED"
            raise _failure(code, cmd, res, wt / cfg.merge.cwd)


def merge_phase(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    phase_id: str,
    *,
    message: str = "",
    confirmed: Confirmation | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Merges one approved phase. `confirmed` is what the owner saw; `locked` says the caller
    already holds `lock` (it was taken before asking)."""
    warning = ""
    with nullcontext() if locked else lock(repo), signals.unwinding():
        f, r = prepare(con, repo, phase_id)
        _match(r, confirmed)
        check_parent(con, f, r)
        base, sha = f["base_branch"], r["head_sha"]
        checkout = _integration(repo, cfg, base)
        msg = message or _message(f)

        def verify() -> None:
            check_confirmed(con, repo, f, r)

        def build(start: _Start, gate: Config, _source: str) -> bool:
            _merge_one(con, repo, checkout, (f, r), msg)
            if (failure := _combined_failure(checkout, gate)) is not None:
                _refuse_merged(con, repo, checkout, gate, start, (f, r), failure)
            return True

        def record() -> None:
            nonlocal warning
            warning = _mark_merged(con, repo, checkout, f, r, "merge")

        gate = _deliver(checkout, base, cfg, frozenset({sha}), build, verify, record)
        _after_hooks(gate, checkout, f, r)
    result = {"phase": phase_id, "review": r["id"], "merge": "ok", "sha": sha}
    return {**result, "warning": warning} if warning else result


def _returned(r: sqlite3.Row, review: int) -> str:
    return (
        f"\nthe phase went back to {r['implemented_by']} as review {review} (changes_requested)"
    )


def _merge_one(
    con: sqlite3.Connection,
    repo: Path,
    checkout: Path,
    item: tuple[sqlite3.Row, sqlite3.Row],
    message: str,
) -> None:
    f, r = item
    git = core._git
    sha = r["head_sha"]
    m = git(checkout, "merge", "--no-ff", "-q", "-m", message, sha, check=False)
    if m.returncode == 0:
        return
    unmerged = git(checkout, "diff", "--name-only", "--diff-filter=U", "-z", check=False).stdout
    conflicting = [a for a in unmerged.split("\0") if a]
    git(checkout, "merge", "--abort", check=False)
    returned = ""
    if conflicting:  # a real conflict, not another failure: the author can fix it
        check_confirmed(con, repo, f, r)  # a stale run must not bury a newer review
        review = core.return_for_conflict(con, f["id"], r["id"], conflicting)
        returned = _returned(r, review)
    raise BifrostError(
        f"merge of {sha[:8]} into {f['base_branch']} failed (conflict?); the merge was aborted:\n"
        + (m.stdout + m.stderr).strip()
        + returned,
        code="MERGE_CONFLICT",
    )


def _return_failing(
    con: sqlite3.Connection,
    item: tuple[sqlite3.Row, sqlite3.Row],
    failure: tuple[str, subprocess.CompletedProcess[str]],
    merged_with: str,
    reason: str,
) -> int:
    """Hands the phase whose arrival breaks `[merge].checks` back to its author."""
    f, r = item
    cmd, res = failure
    base = f["base_branch"]
    tail = "\n".join((res.stdout + res.stderr).strip().splitlines()[-15:])
    finding = {
        "file": "(merge)", "line": 0, "severity": "BLOCKER",
        "problem": f"`{cmd}` fails once this phase is merged {merged_with}",
        "expected": f"merge origin/{base} into the branch, fix, commit and request review again",
    }  # fmt: skip
    return core.return_to_author(
        con, f["id"], r["id"], [finding],
        f"$ {cmd}  (exit {res.returncode})\n{tail}", reason=reason,
    )  # fmt: skip


def _refuse_merged(
    con: sqlite3.Connection,
    repo: Path,
    checkout: Path,
    cfg: Config,
    start: _Start,
    item: tuple[sqlite3.Row, sqlite3.Row],
    failure: tuple[str, subprocess.CompletedProcess[str]],
) -> None:
    """One phase merged and the checks failed: whose fault it is depends on the base alone."""
    f, r = item
    _back_to(checkout, start)
    cwd = checkout / cfg.merge.cwd
    if (broken := _combined_failure(checkout, cfg)) is not None:
        error = _failure("MERGE_CHECK_FAILED", broken[0], broken[1], cwd)
        raise BifrostError(
            f"the base {f['base_branch']} fails the checks by itself; no phase was returned:\n"
            f"{error}",
            code=error.code,
        )
    merged_with = f"into {f['base_branch']}"
    check_confirmed(con, repo, f, r)
    review = _return_failing(con, item, failure, merged_with, "merge_check_failed")
    error = _failure("MERGE_CHECK_FAILED", failure[0], failure[1], cwd)
    raise BifrostError(f"{error}{_returned(r, review)}", code=error.code)


def _gate(cfg: Config, checkout: Path, base: str) -> tuple[Config, str]:
    """`cfg` with `checks`, `cwd` and `after` as the base commit has them, and where that was
    read. A base with no config file leaves `cfg`, the one of the main checkout."""
    found = policy.read(checkout, base)
    name = ".bifrost/config.toml"
    if found.source == "checkout":
        return cfg, name
    theirs = found.config.merge
    mine = replace(cfg.merge, checks=theirs.checks, cwd=theirs.cwd, after=theirs.after)
    return replace(cfg, merge=mine), f"{found.ref}:{name}"


def _update(checkout: Path, base: str) -> str:
    """Fetches and fast-forwards the checkout's base; returns where it is."""
    git = core._git
    git(checkout, "fetch", "-q", "origin", base, check=False)
    git(checkout, "merge", "--ff-only", "-q", f"refs/remotes/origin/{base}", check=False)
    return git(checkout, "rev-parse", "HEAD").stdout.strip()


def _undo(checkout: Path, start: _Start, stopped: BaseException) -> None:
    """Cleans up after `stopped` (Ctrl-C included): the merges made so far are local and
    unchecked, and the next merge would push them along with its own. The caller re-raises."""
    core._git(checkout, "merge", "--abort", check=False)
    if isinstance(stopped, BifrostError) and stopped.code == "MERGE_DIRTY":
        return  # `_back_to` already did what it could, and the message says what is left
    try:
        _back_to(checkout, start)
    except BifrostError as left:
        # the checkout could not simply be reset (it has changes): what `left` says about
        # merges still local must reach the owner along with what stopped the merge
        log(f"merge: {left}")
        if isinstance(stopped, BifrostError):
            raise BifrostError(f"{stopped}\n\n{left}", code=stopped.code) from stopped


def _refuse_ahead(checkout: Path, base: str) -> None:
    """Commits the local base has and `origin` lacks (a merge left by a killed run, say) would go
    out with the push, without being anybody's to send."""
    git = core._git
    remote = f"refs/remotes/origin/{base}"
    if git(checkout, "rev-parse", "--verify", "--quiet", remote, check=False).returncode != 0:
        return  # origin has no such branch yet
    ahead = git(checkout, "log", "--format=%h %s", f"{remote}..HEAD").stdout.strip()
    if ahead:
        raise BifrostError(
            f"{base} in {checkout} has commits origin/{base} does not have; push them or move "
            f"them to another branch first:\n{ahead}",
            code="MERGE_LOCAL_AHEAD",
        )


def _took(checkout: Path, base: str) -> bool:
    """Whether origin has what the checkout holds, whatever `git push` reported."""
    git = core._git
    if git(checkout, "fetch", "-q", "origin", base, check=False).returncode != 0:
        return False
    remote = f"refs/remotes/origin/{base}"
    return git(checkout, "merge-base", "--is-ancestor", "HEAD", remote, check=False).returncode == 0


def _fetch_soon(checkout: Path, base: str) -> str:
    """A fetch for when the signals are held back: it may not wait forever. "" or why it failed."""
    args = ["git", "-C", str(checkout), "fetch", "-q", "origin", base]
    r = procs.run(args, cwd=checkout, timeout=FETCH_TIMEOUT_S)
    if r.exit_code == 0:
        return ""
    return r.error or r.output.strip() or f"the fetch did not end in {FETCH_TIMEOUT_S} s"


def _landed(checkout: Path, base: str) -> bool:
    """`_took` for a push cut short."""
    if _fetch_soon(checkout, base):
        return False
    remote = f"refs/remotes/origin/{base}"
    found = core._git(checkout, "merge-base", "--is-ancestor", "HEAD", remote, check=False)
    return found.returncode == 0


def _deliver(
    checkout: Path,
    base: str,
    cfg: Config,
    heads: frozenset[str],
    build: Callable[[_Start, Config, str], bool],
    verify: Callable[[], None],
    record: Callable[[], None],
) -> Config:
    """Builds and pushes a result of `base`. `build(start, gate, source)` leaves it merged and
    checked in the checkout and says whether there is anything to push; `verify()` refuses when
    what the owner confirmed has changed. A refused push goes back to `start`, takes the new
    `origin/<base>` and builds again. `heads` are the commits `build` may merge. `record()` stores
    what was pushed: once origin has it, no signal comes between the two. Returns the config of the
    base the pushed result was built on, whose `after` hooks apply."""
    git = core._git
    error = ""
    for attempt in range(PUSH_ATTEMPTS):
        start = _Start(_update(checkout, base), heads)
        remote = f"refs/remotes/origin/{base}"
        if not attempt:
            _refuse_ahead(checkout, base)
        if attempt and git(checkout, "merge-base", "--is-ancestor", remote, "HEAD",
                           check=False).returncode != 0:  # fmt: skip
            raise BifrostError(
                f"push of {base} was refused ({error}) and {checkout} cannot fast-forward to "
                f"origin/{base}: nothing was pushed; bring that checkout up to date and run again",
                code="MERGE_PUSH_FAILED",
            )
        pushing = sent = recorded = False
        try:
            verify()
            gate, source = _gate(cfg, checkout, base)
            if not build(start, gate, source):
                _back_to(checkout, start)
                return gate
            if _changed(checkout):  # what was checked is not what would be pushed
                _back_to(checkout, start)  # raises MERGE_DIRTY, keeping the changes
            verify()
            pushing = True
            error = _push(checkout, base)
            sent = not error or _took(checkout, base)  # in the `try`: it fetches
            if sent:
                with signals.held_back():
                    recorded = True
                    record()
                return gate
            pushing = False
            _back_to(checkout, start)
        except BaseException as stopped:
            with signals.held_back():
                if not recorded:
                    if sent or (pushing and _landed(checkout, base)):
                        record()
                    else:
                        _undo(checkout, start, stopped)
            raise
    _update(checkout, base)
    raise BifrostError(
        f"push of {base} failed {PUSH_ATTEMPTS} times: {error}\nnothing was pushed and the merge "
        f"was undone in {checkout}; run `bifrost merge` again",
        code="MERGE_PUSH_FAILED",
    )


def _push(integration_checkout: Path, base: str) -> str:
    """Pushes the base; "" when origin took it, else what git said."""
    p = core._git(integration_checkout, "push", "-q", "origin", base, check=False)
    return "" if p.returncode == 0 else (p.stderr or p.stdout).strip() or "push refused"


def _mark_merged(
    con: sqlite3.Connection,
    repo: Path,
    checkout: Path,
    f: sqlite3.Row,
    r: sqlite3.Row,
    via: str,
) -> str:
    """After a push that worked, the phase is MERGED whatever else happened: git and the database
    must not diverge. Returns (and stores on the event) what could not be proved or had moved."""
    phase_id, base, sha = f["id"], f["base_branch"], r["head_sha"]
    found: list[str] = []
    try:
        if why := _fetch_soon(checkout, base):
            found.append(f"could not update origin/{base} ({why})")
        core._verify_merge(checkout, base, sha, fetch=False)
    except BifrostError as e:
        found.append(str(e))
    if moved := _moved(con, repo, f, r):
        found.append(f"{moved} while the merge ran")
    warning = "; ".join(found)
    extra = {"warning": warning} if warning else {}
    merged_at = core.merge_date(con, checkout, f, sha)
    with core.transaction(con):
        core.set_merged(con, phase_id, sha, via=via, merged_at=merged_at, agent="owner")
        con.execute("UPDATE reviews SET verdict='merged', acked=0 WHERE id=?", (r["id"],))
        core._event(
            con,
            "review_decided",
            "owner",
            phase_id,
            core._now(None),
            review=r["id"],
            verdict="merged",
            **extra,
        )
    if warning:
        log(f"merge {phase_id}: recorded with a warning: {warning}")
    return warning


def warned(phase_id: str, warning: str) -> dict[str, str]:
    """A merge that happened and was recorded, but the owner has to look: for `failed`."""
    return {"phase": phase_id, "code": "MERGE_WARNING", "reason": warning}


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


def _back_to(checkout: Path, start: _Start) -> None:
    """Undoes this run's merges: the checkout goes back to `start`. The checkout was clean then,
    so a tracked file changed since is somebody's edit (without `[merge].worktree` this is the
    owner's own repository) or something a check wrote: it is not thrown away, and the run stops
    with the merges undone around those changes. This run only adds merges of the reviewed
    heads: any other commit on top of `start`, a merge made by hand included, is somebody else's,
    and then nothing is reset at all."""
    added = core._git(
        checkout, "rev-list", "--first-parent", "--parents", f"{start.sha}..HEAD", check=False
    ).stdout.splitlines()
    theirs = [c[:8] for c, *parents in map(str.split, added) if parents[1:2] == []
              or parents[1] not in start.heads]  # fmt: skip
    if theirs:
        raise BifrostError(
            f"commits this run did not make are in {checkout} ({', '.join(theirs[:5])}); nothing "
            f"was reset: this run's merges are still local and NOT pushed. Save those commits, "
            f"then go back to {start.sha[:8]}",
            code="MERGE_DIRTY",
        )
    changed = _changed(checkout)
    if not changed:
        core._git(checkout, "reset", "-q", "--hard", start.sha)
        return
    # --keep moves the branch and keeps local changes; it refuses when one of them is in a
    # file the undone merges touched, and then the checkout is left exactly as it is
    kept = core._git(checkout, "reset", "-q", "--keep", start.sha, check=False).returncode == 0
    state = (
        "this run's local merges were undone and the changes kept "
        f"(HEAD is back at {start.sha[:8]})"
        if kept
        else f"nothing was touched: this run's merges are still local and NOT pushed; undo "
        f"them with `git reset --keep {start.sha[:8]}` once the changes are saved"
    )
    raise BifrostError(
        f"the integration checkout {checkout} got uncommitted changes while the merge ran "
        f"({', '.join(changed[:5])}{', ...' if len(changed) > 5 else ''}); {state}. Commit or "
        "stash them (or give the merge its own checkout with `[merge].worktree`) and run again",
        code="MERGE_DIRTY",
    )


def _pile(checkout: Path, start: _Start, items: list[Item]) -> list[tuple[Item, list[str]]]:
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
    """The first `[merge].checks` command that fails on what the checkout holds now, or None.
    Refuses with MERGE_CHECK_ERROR one that could not run (no verdict on any phase), and with
    MERGE_DIRTY commits made meanwhile (they were not checked, and are nobody's to reset)."""
    git = core._git
    head = git(checkout, "rev-parse", "HEAD").stdout.strip()
    cwd = checkout / cfg.merge.cwd
    failure = None
    for cmd in cfg.merge.checks:
        ran, res = _check(cmd, cwd)
        if ran.broken:
            raise _failure("MERGE_CHECK_ERROR", cmd, res, cwd)
        if res.returncode != 0:
            failure = cmd, res
            break
    if git(checkout, "rev-parse", "HEAD").stdout.strip() != head:
        raise BifrostError(
            f"commits appeared in {checkout} while the checks ran; nothing was pushed or undone. "
            f"The merges under test end at {head[:8]}",
            code="MERGE_DIRTY",
        )
    return failure


def _culprit(checkout: Path, cfg: Config, start: _Start, items: list[Item]) -> Item:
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


def _conflicts_with_base(checkout: Path, base: str, head: str) -> list[str]:
    """The files `head` conflicts on with what origin's `base` holds now; touches no checkout."""
    ref = f"refs/remotes/origin/{base}"
    m = core._git(checkout, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
                  ref, head, check=False)  # fmt: skip
    if m.returncode not in (0, 1):
        raise BifrostError(f"git merge-tree failed: {m.stderr.strip()}", code="GIT_FAILED")
    return [a for a in m.stdout.split("\0")[1:] if a] if m.returncode else []


def _settle_held(
    con: sqlite3.Connection,
    repo: Path,
    checkout: Path,
    held: list[Item],
    result: dict[str, list[Any]],
) -> None:
    """The phases left out for a conflict, once the base has what the batch delivered: back to the
    author when they conflict with it; still approved when they only conflicted with a phase that
    was itself left out."""
    for f, r in held:
        review = 0
        try:
            files = _conflicts_with_base(checkout, f["base_branch"], r["head_sha"])
            if files:
                check_confirmed(con, repo, f, r)
                review = core.return_for_conflict(con, f["id"], r["id"], files)
        except BifrostError as e:
            result["failed"].append({"phase": f["id"], "code": e.code, "reason": str(e)})
            continue
        if files:
            result["returned"].append(
                {"phase": f["id"], "reason": "merge conflict", "review": review}
            )
        else:
            reason = "conflicted only with a phase that was left out; still approved, merge again"
            result["skipped"].append({"phase": f["id"], "reason": reason})


def _record_batch(
    con: sqlite3.Connection,
    repo: Path,
    checkout: Path,
    items: list[Item],
    result: dict[str, list[Any]],
) -> list[Item]:
    """Everything is in the remote base by now: one phase's failure must not leave the others
    APPROVED, so each is settled on its own and what went wrong is reported, not raised. Returns
    the recorded ones."""
    recorded: list[Item] = []
    for f, r in items:
        try:
            warning = _mark_merged(con, repo, checkout, f, r, "batch")
        except BifrostError as e:
            result["failed"].append({"phase": f["id"], "code": e.code, "reason": str(e)})
            continue
        result["merged"].append(f["id"])
        recorded.append((f, r))
        if warning:
            result["failed"].append(warned(f["id"], warning))
    return recorded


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

    held: list[Item] = []
    recorded: list[Item] = []

    def build(start: _Start, gate: Config, source: str) -> bool:
        nonlocal items  # a phase returned on one attempt stays out of the next
        if not gate.merge.checks:
            raise BifrostError(
                f"--batch needs [merge].checks, and {source} sets none: nothing would test the "
                "combined result. Set it in the base, or merge the phases one by one",
                code="MERGE_NO_CHECKS",
            )
        items = _settle(con, repo, gate, checkout, start, items, result, held)
        return bool(items)

    def verify() -> None:
        for f, r in items:
            check_confirmed(con, repo, f, r)

    def record() -> None:  # every phase, before any hook runs or is interrupted
        recorded.extend(_record_batch(con, repo, checkout, items, result))

    heads = frozenset(r["head_sha"] for _, r in items)
    gate = _deliver(checkout, base, cfg, heads, build, verify, record)
    _settle_held(con, repo, checkout, held, result)
    for f, r in recorded:
        try:
            _after_hooks(gate, checkout, f, r)
        except BifrostError as e:
            result["failed"].append({"phase": f["id"], "code": e.code, "reason": str(e)})


def _settle(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    checkout: Path,
    start: _Start,
    items: list[Item],
    result: dict[str, list[Any]],
    held: list[Item],
) -> list[Item]:
    """Leaves in the checkout the largest set of `items` that merges and passes the checks
    together, and returns it. What fails goes back to its author and into `result`; what
    conflicts goes to `held`: whose fault it is depends on what ends up in the base."""
    returned, skipped = result["returned"], result["skipped"]
    base_checked = False
    while items:
        conflicts = _pile(checkout, start, items)
        if conflicts:
            for (f, r), _files in conflicts:
                if (f, r) not in items:
                    continue  # stacked on one that just left: it conflicts only because of that
                check_confirmed(con, repo, f, r)
                held.append((f, r))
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
        cmd, _ = failure
        check_confirmed(con, repo, f, r)
        review = _return_failing(
            con, (f, r), failure, "with the others approved", "batch_check_failed"
        )  # fmt: skip
        returned.append({"phase": f["id"], "reason": f"`{cmd}` failed", "review": review})
        items = _without(items, f["id"], skipped)
    return items


def merge_batch(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    phase_ids: list[str],
    *,
    confirmed: Mapping[str, Confirmation] | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Merges the approved phases `phase_ids` (parents before the phases stacked on them) as one
    batch per base branch. Returns `merged`, `returned` (handed back to the author: a conflict,
    or the phase that breaks the combined result), `skipped` (stacked on one that left) and
    `failed` (an error on a base or a phase; also a phase in `merged` whose `[merge].after` hook
    failed, or that was recorded with a warning, code MERGE_WARNING). `confirmed` maps each phase
    to the (review, head) the owner saw; `locked` says the caller already holds `lock`.

    An error that stops one base (a dirty checkout, a base that fails the checks alone, a push
    refused) is raised only while nothing happened yet. Once a phase was merged or returned, the
    result is what the owner needs: the phases of that base are listed in `failed` with the
    error and stay APPROVED (one entry with an empty `phase` when none was left), and the
    other bases still run.

    The integration checkout is reset to where it started between attempts; `_integration`
    already refused a checkout with uncommitted changes, so only this run's merges are undone.
    A tracked file changed while the batch runs stops it with MERGE_DIRTY instead of being
    reset away (`_back_to`)."""
    with nullcontext() if locked else lock(repo), signals.unwinding():
        return _batch(con, repo, cfg, phase_ids, confirmed or {})


def _batch(
    con: sqlite3.Connection,
    repo: Path,
    cfg: Config,
    phase_ids: list[str],
    confirmed: Mapping[str, Confirmation],
) -> dict[str, Any]:
    together = frozenset(phase_ids)
    items = [prepare(con, repo, p, together=together) for p in phase_ids]
    for f, r in items:  # `prepare` has the PR's rule; a merge wants the parent in the base
        _match(r, confirmed.get(f["id"]))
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
