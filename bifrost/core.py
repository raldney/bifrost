"""bifrost core: phase graph, reviews and git guards, with no dependency on the MCP SDK.

Everything takes the SQLite connection and, when it needs git, the path of the target repository.
The state lives outside the repository (`state_path`). `now` (epoch, in seconds) can be
injected for tests.

Roles: whoever implements asks for a review (`request_review`); another agent claims it
(`claim_review`) and decides (`submit_review`). bifrost never calls an LLM: it is a database plus
deterministic rules that answer "what is unblocked right now" (`ready_work`).
"""

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from bifrost import gitproof, policy, procs
from bifrost.config import (
    FILES_PLACEHOLDER,
    Config,
    ReviewGate,
    command_list,
)
from bifrost.env import for_checks
from bifrost.errors import BifrostError
from bifrost.evidence import scan_diff
from bifrost.globs import matches
from bifrost.log import log

PHASE_LEASE_S = 30 * 60
CLAIM_REVIEW_S = 2 * 60 * 60
VERDICTS = frozenset({"approved", "merged", "changes_requested", "blocked"})
SEVERITIES = frozenset({"BLOCKER", "MAJOR", "MINOR"})
SEVERE = frozenset({"BLOCKER", "MAJOR"})
# the Portuguese severities are still accepted on input and on read, and mean the same
_SEVERITY_ALIASES = {"BLOQUEANTE": "BLOCKER", "IMPORTANTE": "MAJOR", "MENOR": "MINOR"}
_CRITICAL = "critical"
_LEGACY_CRITICAL = "critica"  # stored by versions before the English rename
ACTIVE_STATUSES = frozenset({"IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED"})
SESSION_EXPIRED_S = 90  # with no heartbeat for this long, the agent's session is considered lost
ONE_OPEN_REVIEW_INDEX = "idx_reviews_one_open"
SYSTEM_REVIEWER = "bifrost"  # the reviewer of a verdict bifrost itself recorded
OWNER = "owner"  # who decides a `review = "human"` phase, from the terminal
REVIEW_MODES = ("agent", "human")
# index names of versions before the English rename; dropped on open (`_drop_legacy_indexes`)
_LEGACY_INDEXES = (
    "idx_reviews_fase", "idx_edges_destino", "idx_agents_abertas", "idx_reviews_um_aberto",
)  # fmt: skip

SCHEMA = """
CREATE TABLE IF NOT EXISTS phases (
    id TEXT PRIMARY KEY,
    plan TEXT NOT NULL, phase TEXT NOT NULL, slug TEXT NOT NULL, title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    plan_path TEXT,
    priority INTEGER NOT NULL DEFAULT 2,
    critical INTEGER NOT NULL DEFAULT 0,
    lane TEXT,
    touches TEXT NOT NULL DEFAULT '[]',
    branch TEXT NOT NULL UNIQUE,
    base_branch TEXT NOT NULL,
    worktree TEXT,
    started INTEGER NOT NULL DEFAULT 0,
    merged_sha TEXT,
    pr_url TEXT,
    pr_sha TEXT,
    stacked_on TEXT,
    claimed_by TEXT,
    lease_until REAL,
    dropped_at REAL,
    dropped_reason TEXT
);
CREATE TABLE IF NOT EXISTS edges (
    from_id TEXT NOT NULL REFERENCES phases(id),
    to_id TEXT NOT NULL REFERENCES phases(id),
    relation TEXT NOT NULL DEFAULT 'blocks',
    PRIMARY KEY (from_id, to_id, relation)
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phase_id TEXT NOT NULL REFERENCES phases(id),
    implemented_by TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    summary TEXT NOT NULL, tests TEXT NOT NULL,
    changed_files TEXT NOT NULL, commits INTEGER NOT NULL, stat TEXT NOT NULL DEFAULT '',
    criticality TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'PENDING',
    claimed_by TEXT, claim_until REAL,
    verdict TEXT, notes TEXT, findings TEXT,
    acked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    family TEXT
);
CREATE INDEX IF NOT EXISTS idx_reviews_phase ON reviews(phase_id, id);
CREATE INDEX IF NOT EXISTS idx_reviews_inbox ON reviews(implemented_by, acked)
    WHERE verdict IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(to_id);
CREATE TABLE IF NOT EXISTS agents (
    session TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    pid INTEGER NOT NULL,
    cwd TEXT, client TEXT, family TEXT,
    started_at REAL NOT NULL, last_seen REAL NOT NULL, ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_agents_open ON agents(agent) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    agent TEXT NOT NULL,
    phase_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open',
    answer TEXT,
    acked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, decided_at REAL
);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phase_id TEXT NOT NULL REFERENCES phases(id),
    agent TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewer TEXT, notes TEXT,
    acked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, decided_at REAL
);
CREATE INDEX IF NOT EXISTS idx_plans_phase ON plans(phase_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    agent TEXT, ref TEXT,
    data TEXT NOT NULL DEFAULT '{}'
);
"""


def _repo_identity(repo: Path) -> str:
    """`<name>-<hash>`: the hash comes from the COMMON git directory (the same for the main checkout
    and for every worktree), so two repositories with the same name in different folders do not
    share a database, and a worktree uses the same database as its repository."""
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    common_dir = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else repo
    common_dir = common_dir.resolve()
    name = (
        common_dir.parent.name
        if common_dir.name == ".git"
        else common_dir.name.removesuffix(".git")
    )
    return f"{name}-{hashlib.sha1(str(common_dir).encode()).hexdigest()[:8]}"


def repo_name(repo: Path) -> str:
    """Repository folder name, taken from the common git directory (so a worktree gives the name of
    its repository, not of its own folder)."""
    return _repo_identity(repo).rsplit("-", 1)[0]


def _home_state_root() -> Path:
    return Path.home() / ".local" / "state" / "bifrost"


def state_root() -> Path:
    """Where every repository's state folder lives: `$XDG_STATE_HOME/bifrost` when the variable
    holds an absolute path (the XDG rule: a relative one is ignored), else
    `~/.local/state/bifrost`."""
    xdg = os.environ.get("XDG_STATE_HOME", "")
    return Path(xdg) / "bifrost" if xdg and Path(xdg).is_absolute() else _home_state_root()


def state_path(repo: Path) -> Path:
    """`<state root>/<name>-<hash>/state.db` (see `state_root`): outside the tree, the same for
    every worktree of the repository and never versioned. A database that already exists under
    `~/.local/state/bifrost` keeps being used while `$XDG_STATE_HOME` has none for this repository:
    versions before the variable was read always wrote there, and that state must not vanish."""
    identity = _repo_identity(repo)
    path = state_root() / identity / "state.db"
    legacy = _home_state_root() / identity / "state.db"
    return legacy if not path.exists() and legacy.exists() else path


def open_db(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _migrate_evidence(con: sqlite3.Connection, phase_columns: set[str]) -> None:
    if "checks" not in phase_columns:
        con.execute("ALTER TABLE phases ADD COLUMN checks TEXT NOT NULL DEFAULT '[]'")
    review_cols = {r["name"] for r in con.execute("PRAGMA table_info(reviews)")}
    if "evidence" not in review_cols:
        con.execute("ALTER TABLE reviews ADD COLUMN evidence TEXT")
    if "changed_lines" not in review_cols:
        con.execute("ALTER TABLE reviews ADD COLUMN changed_lines INTEGER")


def _migrate_plans_and_requests(con: sqlite3.Connection, phase_columns: set[str]) -> None:
    if "plan_review" not in phase_columns:
        con.execute("ALTER TABLE phases ADD COLUMN plan_review INTEGER NOT NULL DEFAULT 0")
    if "review_mode" not in phase_columns:
        con.execute("ALTER TABLE phases ADD COLUMN review_mode TEXT NOT NULL DEFAULT 'agent'")
    request_cols = {r["name"] for r in con.execute("PRAGMA table_info(requests)")}
    if "acked" not in request_cols:
        con.execute("ALTER TABLE requests ADD COLUMN acked INTEGER NOT NULL DEFAULT 0")


def _migrate(con: sqlite3.Connection) -> None:
    """New columns in existing databases (`CREATE TABLE IF NOT EXISTS` does not add them)."""
    columns = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    for name, ddl in (
        ("extra_rounds", "INTEGER NOT NULL DEFAULT 0"),
        ("dropped_at", "REAL"),
        ("dropped_reason", "TEXT"),
        ("pr_url", "TEXT"),
        ("pr_sha", "TEXT"),
        ("slot", "INTEGER"),
        ("implementers", "TEXT NOT NULL DEFAULT '[]'"),
        ("reviewers", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if name not in columns:
            con.execute(f"ALTER TABLE phases ADD COLUMN {name} {ddl}")
    _migrate_evidence(con, columns)
    if "stacked_on" not in columns:
        con.execute("ALTER TABLE phases ADD COLUMN stacked_on TEXT")
        if "stack_on" in columns:
            con.execute("UPDATE phases SET stacked_on=stack_on WHERE stacked_on IS NULL")
    _migrate_plans_and_requests(con, columns)
    _migrate_sessions(con, columns)
    _migrate_family(con)
    _drop_legacy_indexes(con)
    _index_one_open(con)
    repair_stacked_bases(con)


def _migrate_sessions(con: sqlite3.Connection, phase_columns: set[str]) -> None:
    """The session that holds a claim, and when a session's process started."""
    if "claimed_session" not in phase_columns:
        con.execute("ALTER TABLE phases ADD COLUMN claimed_session TEXT")
    if "pid_start" not in {r["name"] for r in con.execute("PRAGMA table_info(agents)")}:
        con.execute("ALTER TABLE agents ADD COLUMN pid_start TEXT")
    if "run_token" not in {r["name"] for r in con.execute("PRAGMA table_info(agents)")}:
        con.execute("ALTER TABLE agents ADD COLUMN run_token TEXT")


def _migrate_family(con: sqlite3.Connection) -> None:
    """The model family of a session and of a review's author. Older rows stay NULL and are
    resolved when read: a server still running the old code keeps writing them."""
    for table in ("agents", "reviews"):
        if "family" not in {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN family TEXT")


def repair_stacked_bases(con: sqlite3.Connection) -> None:
    """Gives the root base back to a row whose `base_branch` was overwritten with its parent's
    branch when it was stacked, following `stacked_on` upwards. A cycle or a missing parent leaves
    the row as it is. Runs on every open (a server still running the old code can overwrite the
    base again) and takes a write lock only when there is a row to fix."""
    rows = {
        r["id"]: r
        for r in con.execute("SELECT id, branch, base_branch, stacked_on FROM phases ORDER BY id")
    }
    fixes: list[tuple[str, str]] = []
    for row in rows.values():
        base, node, visited, broken = row["base_branch"], row, {row["id"]}, ""
        while node["stacked_on"]:
            parent = rows.get(node["stacked_on"])
            if parent is None:
                broken = f"phase '{node['stacked_on']}' does not exist"
                break
            if base != parent["branch"]:
                break
            if parent["id"] in visited:
                broken = "the stack is a cycle"
                break
            visited.add(parent["id"])
            base, node = parent["base_branch"], parent
        if broken:
            log(f"base_branch of '{row['id']}' left as '{row['base_branch']}': {broken}")
        elif base != row["base_branch"]:
            fixes.append((base, row["id"]))
    if fixes:
        with transaction(con):
            con.executemany("UPDATE phases SET base_branch=? WHERE id=?", fixes)


def _drop_legacy_indexes(con: sqlite3.Connection) -> None:
    """The indexes created under their Portuguese names: the schema has just created each one
    again under its English name, so the old copy only costs writes. Read first, so a database
    that has none (every one, after the first open) takes no write lock here."""
    marks = ",".join("?" * len(_LEGACY_INDEXES))
    found = con.execute(
        f"SELECT name FROM sqlite_master WHERE type='index' AND name IN ({marks})", _LEGACY_INDEXES
    ).fetchall()
    for r in found:
        con.execute(f"DROP INDEX IF EXISTS {r['name']}")


def _index_one_open(con: sqlite3.Connection) -> None:
    """Invariant in the database itself: at most 1 open review (verdict IS NULL) per phase.
    A legacy database with duplicates cannot get the index yet; `repair_open_reviews` (via
    `bifrost doctor --repair`) marks the extras SUPERSEDED and creates it."""
    with contextlib.suppress(sqlite3.IntegrityError):
        con.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {ONE_OPEN_REVIEW_INDEX}"
            " ON reviews(phase_id) WHERE verdict IS NULL"
        )


def phases_with_duplicate_review(con: sqlite3.Connection) -> dict[str, list[int]]:
    """Phases with more than 1 open review (PENDING or CLAIMED): `{phase: [review ids]}`."""
    output: dict[str, list[int]] = {}
    for r in con.execute(
        "SELECT phase_id, id FROM reviews WHERE verdict IS NULL ORDER BY phase_id, created_at, id"
    ):
        output.setdefault(r["phase_id"], []).append(r["id"])
    return {k: v for k, v in output.items() if len(v) > 1}


def _supersede(con: sqlite3.Connection, ids: list[int]) -> None:
    """Closes reviews without a verdict from a reviewer; history stays (nothing is deleted)."""
    con.executemany(
        "UPDATE reviews SET status='SUPERSEDED', verdict='superseded', claimed_by=NULL,"
        " claim_until=NULL, acked=1 WHERE id=? AND verdict IS NULL",
        [(i,) for i in ids],
    )


def repair_open_reviews(con: sqlite3.Connection) -> dict[str, list[int]]:
    """Keeps the newest open review of each phase and marks the older ones SUPERSEDED. Returns
    `{phase: [superseded ids]}`. Recreates the unique index afterwards."""
    done: dict[str, list[int]] = {}
    with transaction(con):
        for phase_id, ids in phases_with_duplicate_review(con).items():
            _supersede(con, ids[:-1])
            done[phase_id] = ids[:-1]
    _index_one_open(con)
    return done


@contextmanager
def transaction(con: sqlite3.Connection) -> Generator[None]:
    """Transaction that already locks writes (two agents cannot win the same race)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def _now(now: float | None) -> float:
    return time.time() if now is None else now


# ── git ──────────────────────────────────────────────────────────────────────────────────────


def _git(
    cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",  # a diff may carry any bytes
        check=False,
        env={**os.environ, **env} if env else None,
    )
    if check and r.returncode != 0:
        raise BifrostError(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _base_ref(cwd: Path, base_branch: str) -> str:
    # full names: a local branch or tag called `origin/<base>` must not take the remote's place
    for ref in (f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    raise BifrostError(
        f"base '{base_branch}' does not exist (nor origin/{base_branch}) in this repository"
    )


def _prefix(pattern: str) -> str:
    cuts = [i for i, c in enumerate(pattern) if c in "*?["]
    return pattern[: cuts[0]] if cuts else pattern


def _overlaps(a: Iterable[str], b: Iterable[str]) -> bool:
    return any(
        _prefix(x).startswith(_prefix(y)) or _prefix(y).startswith(_prefix(x)) for x in a for y in b
    )


# ── phases and edges ──────────────────────────────────────────────────────────────────────────


def _phase(con: sqlite3.Connection, phase_id: str) -> sqlite3.Row:
    f = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
    if f is None:
        raise BifrostError(f"phase '{phase_id}' does not exist", code="PHASE_NOT_FOUND")
    return f


def _reaches(con: sqlite3.Connection, source: str, target: str) -> bool:
    """Is there a path `source -> ... -> target` along the edges (blocker -> blocked)?"""
    seen: set[str] = set()
    stack = [source]
    while stack:
        current = stack.pop()
        if current == target:
            return True
        if current in seen:
            continue
        seen.add(current)
        stack += [
            r["to_id"]
            for r in con.execute("SELECT to_id FROM edges WHERE from_id=?", (current,)).fetchall()
        ]
    return False


def upsert_phase(  # noqa: PLR0913 - one keyword per column of the phase record
    con: sqlite3.Connection,
    id: str,
    *,
    plan: str,
    phase: str,
    slug: str,
    title: str,
    instructions: str,
    base_branch: str,
    branch: str | None = None,
    plan_path: str | None = None,
    priority: int = 2,
    critical: bool = False,
    lane: str | None = None,
    touches: Iterable[str] = (),
    blocked_by: Iterable[str] = (),
    checks: Iterable[str] = (),
    stack_on: str | None = None,
    plan_review: bool = False,
    review: str = "agent",
    implementers: Iterable[str] = (),
    reviewers: Iterable[str] = (),
) -> None:
    """Registers or updates a phase and its dependencies (`blocked_by`). The state (started,
    merged, claim) is never touched by an upsert. Cycles are refused. `checks` are the phase's
    own commands, run by `request_review` like `[review_gate].verify`. `stack_on` names the one
    dependency this phase may start from once it is APPROVED, before its merge; `plan_review`
    asks for an approved plan before any code review; `review` says who reviews the code;
    `implementers` and `reviewers` name the agent(s)/families responsible for implementing and
    validating the phase."""
    blocked_by = list(dict.fromkeys([*blocked_by, *([stack_on] if stack_on else [])]))
    impl_list = list(dict.fromkeys(x.strip() for x in implementers if str(x).strip()))
    rev_list = list(dict.fromkeys(x.strip() for x in reviewers if str(x).strip()))
    try:
        checks = command_list("checks", checks)
    except ValueError as e:
        raise BifrostError(f"phase '{id}': {e}", code="INVALID_CHECKS") from e
    branch = branch or f"feat/{plan}-{phase}".replace(".", "-")
    if review not in REVIEW_MODES:
        raise BifrostError(
            f"phase '{id}': review = {review!r}; use one of {', '.join(REVIEW_MODES)}",
            code="PHASE_FIELD_INVALID",
        )
    with transaction(con):
        for b in blocked_by:
            _phase(con, b)
            if b == id or _reaches(con, id, b):
                raise BifrostError(f"cycle: '{b}' already depends on '{id}'", code="PHASE_CYCLE")
        if stack_on and _phase(con, stack_on)["base_branch"] != base_branch:
            raise BifrostError(
                f"phase '{id}' stacks on '{stack_on}', which has another base branch",
                code="PHASE_FIELD_INVALID",
            )
        con.execute(
            """INSERT INTO phases (id, plan, phase, slug, title, instructions, plan_path, priority,
                                   critical, lane, touches, branch, base_branch, checks,
                                   stacked_on, plan_review, review_mode, implementers, reviewers)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET plan=excluded.plan, phase=excluded.phase,
                 slug=excluded.slug, title=excluded.title, instructions=excluded.instructions,
                 plan_path=excluded.plan_path, priority=excluded.priority,
                 critical=excluded.critical, lane=excluded.lane, touches=excluded.touches,
                 branch=excluded.branch, checks=excluded.checks,
                 base_branch=excluded.base_branch,
                 stacked_on=CASE WHEN phases.started=1
                   THEN phases.stacked_on ELSE excluded.stacked_on END,
                 plan_review=excluded.plan_review, review_mode=excluded.review_mode,
                 implementers=excluded.implementers, reviewers=excluded.reviewers""",
            (id, plan, phase, slug, title, instructions, plan_path, priority, int(critical), lane,
             json.dumps(sorted(touches)), branch, base_branch, json.dumps(checks),
             stack_on, int(plan_review), review, json.dumps(impl_list), json.dumps(rev_list)),
        )  # fmt: skip
        con.execute("DELETE FROM edges WHERE to_id=? AND relation='blocks'", (id,))
        con.executemany(
            "INSERT INTO edges (from_id, to_id, relation) VALUES (?,?, 'blocks')",
            [(b, id) for b in blocked_by],
        )


def _last_review(con: sqlite3.Connection, phase_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM reviews WHERE phase_id=? ORDER BY id DESC LIMIT 1", (phase_id,)
    ).fetchone()


def phase_status(
    con: sqlite3.Connection,
    phase_id: str,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> str:
    """OPEN, IN_PROGRESS, IN_REVIEW, CHANGES_REQUESTED, APPROVED (approved, waiting for the owner's
    merge or PR; holds the lane and the files), PR_OPEN (approved and PR opened; releases slot,
    lane, touches and blockers), BLOCKED, ABANDONED (expired claim), MERGED or DROPPED (taken out
    of the plan for good by `abandon`; checked after MERGED and before the reviews).
    Derived, never stored: there is no duplicated state between `phases` and `reviews`."""
    expiry_s = _cfg(config).returned_expiry_minutes * 60
    return _status_from(_phase(con, phase_id), _last_review(con, phase_id), _now(now), expiry_s)


def _status_from(
    f: sqlite3.Row, r: sqlite3.Row | None, now: float, returned_expiry_s: float = 0
) -> str:
    """The status of the phase `f`, given its last review `r` (None: never asked for one). With
    `returned_expiry_s`, a returned or blocked phase whose author's claim ran out that long ago is
    ABANDONED: nobody is coming back for it, so another agent may take it over. The claim never
    ends before the verdict that returned the phase (`_returned_now`)."""
    if f["merged_sha"]:
        return "MERGED"
    if f["dropped_at"] is not None:
        return "DROPPED"
    if r is not None:
        if r["verdict"] in ("changes_requested", "blocked"):
            gone = returned_expiry_s > 0 and (f["lease_until"] or 0) + returned_expiry_s < now
            if gone:
                return "ABANDONED"
            return "CHANGES_REQUESTED" if r["verdict"] == "changes_requested" else "BLOCKED"
        if r["verdict"] == "approved":
            cols = f.keys()
            if "pr_url" in cols and f["pr_url"] and f["pr_sha"] == r["head_sha"]:
                return "PR_OPEN"
            return "APPROVED"
        if r["verdict"] is None:
            return "IN_REVIEW"
    if not f["started"]:
        return "OPEN"
    return "IN_PROGRESS" if (f["lease_until"] or 0) >= now else "ABANDONED"


def _phases(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM phases ORDER BY priority, id").fetchall()


def _pending_blockers(con: sqlite3.Connection, phase_id: str, now: float) -> list[str]:
    ids = [
        r["from_id"]
        for r in con.execute(
            "SELECT from_id FROM edges WHERE to_id=? AND relation='blocks'", (phase_id,)
        ).fetchall()
    ]
    parent = _get(_phase(con, phase_id), "stacked_on")
    return [i for i in ids if phase_status(con, i, now) not in _satisfied(i == parent)]


_DONE = ("MERGED", "DROPPED")


def _satisfied(stacked: bool) -> tuple[str, ...]:
    """The statuses of a dependency that let the dependent start: over or with a PR open, or, for
    the phase it stacks on, APPROVED (its branch is what the dependent grows from)."""
    done = (*_DONE, "PR_OPEN")
    return (*done, "APPROVED") if stacked else done


def _unmerged(status: str, stacked: bool) -> bool:
    """A dependency that was let through while its work is not in the base yet."""
    return status == "PR_OPEN" or (stacked and status == "APPROVED")


def _stack_candidates(con: sqlite3.Connection, phase_id: str, now: float) -> list[str]:
    parent = _get(_phase(con, phase_id), "stacked_on")
    return [
        r["from_id"]
        for r in con.execute(
            "SELECT from_id FROM edges WHERE to_id=? AND relation='blocks'", (phase_id,)
        ).fetchall()
        if _unmerged(phase_status(con, r["from_id"], now), r["from_id"] == parent)
    ]


def _get(row: sqlite3.Row, column: str, default: Any = None) -> Any:
    """`row[column]`, or `default` in a database written before the column existed. For the pure
    reads the TUI makes on a read-only connection, which nothing migrates."""
    return row[column] if column in row.keys() else default  # noqa: SIM118 - a Row has no `in`


def live_parent(con: sqlite3.Connection, f: sqlite3.Row) -> sqlite3.Row | None:
    """The phase `f` is stacked on while its work is not in the base: not merged, not dropped."""
    parent_id = _get(f, "stacked_on")
    if not parent_id:
        return None
    parent = con.execute("SELECT * FROM phases WHERE id=?", (parent_id,)).fetchone()
    if parent is None or parent["merged_sha"] or _get(parent, "dropped_at") is not None:
        return None
    return parent


def pr_base(con: sqlite3.Connection, f: sqlite3.Row) -> str:
    """The branch a PR of `f` targets: the parent's while the parent has its PR open, else the
    root base."""
    parent = live_parent(con, f)
    if parent is not None and phase_status(con, parent["id"]) == "PR_OPEN":
        return str(parent["branch"])
    return str(f["base_branch"])


def _ancestors(parents: dict[str, str], phase_id: str) -> set[str]:
    seen: set[str] = set()
    node = parents.get(phase_id)
    while node is not None and node not in seen:
        seen.add(node)
        node = parents.get(node)
    return seen


def blockers(con: sqlite3.Connection, phase_id: str, now: float | None = None) -> list[str]:
    """Ids of the phase's dependencies that are not merged yet."""
    return _pending_blockers(con, phase_id, _now(now))


@dataclasses.dataclass(frozen=True)
class _Board:
    """Every phase with its derived status and its dependencies, read once (three queries). The
    queue asks the same questions of every phase: answering each one from the database made
    `ready_work` grow with the square of the number of phases."""

    phases: list[sqlite3.Row]
    status: dict[str, str]
    waits_on: dict[str, list[str]]  # phase -> the phases that block it, merged or not
    active: list[sqlite3.Row]  # the phases in ACTIVE_STATUSES, in queue order
    parent: dict[str, str]  # phase -> the phase it stacks on

    def pending_blockers(self, phase_id: str) -> list[str]:
        parent = self.parent.get(phase_id)
        return [
            i
            for i in self.waits_on.get(phase_id, [])
            if self.status[i] not in _satisfied(i == parent)
        ]

    def stack_candidates(self, phase_id: str) -> list[str]:
        parent = self.parent.get(phase_id)
        return [
            i for i in self.waits_on.get(phase_id, []) if _unmerged(self.status[i], i == parent)
        ]


def _board(con: sqlite3.Connection, now: float, cfg: Config | None = None) -> _Board:
    phases = _phases(con)
    last = {
        r["phase_id"]: r
        for r in con.execute(
            "SELECT phase_id, verdict, head_sha FROM reviews"
            " WHERE id IN (SELECT MAX(id) FROM reviews GROUP BY phase_id)"
        )
    }
    expiry_s = _cfg(cfg).returned_expiry_minutes * 60
    status = {f["id"]: _status_from(f, last.get(f["id"]), now, expiry_s) for f in phases}
    waits_on: dict[str, list[str]] = {}
    for r in con.execute("SELECT from_id, to_id FROM edges WHERE relation='blocks' ORDER BY rowid"):
        waits_on.setdefault(r["to_id"], []).append(r["from_id"])
    active = [f for f in phases if status[f["id"]] in ACTIVE_STATUSES]
    parent = {f["id"]: f["stacked_on"] for f in phases if _get(f, "stacked_on")}
    return _Board(phases, status, waits_on, active, parent)


def _contended(touches: str, shared: tuple[str, ...]) -> list[str]:
    """The phase's `touches` minus the patterns `shared_paths` lets every phase use at once."""
    return [p for p in json.loads(touches) if not any(p == s or matches(p, s) for s in shared)]


def _conflict(board: _Board, phase: sqlite3.Row, shared: tuple[str, ...] = ()) -> str | None:
    """Lane or files already in use by an active phase (units in a lane do not run together)."""
    mine = _contended(phase["touches"], shared)
    mine_below = _ancestors(board.parent, phase["id"])
    for other in board.active:
        # phases of one stack share a history on purpose: no lane or file conflict among them
        if (
            other["id"] == phase["id"]
            or other["id"] in mine_below
            or phase["id"] in _ancestors(board.parent, other["id"])
        ):
            continue
        if phase["lane"] and phase["lane"] == other["lane"]:
            return f"lane {phase['lane']} occupied by {other['id']}"
        if _overlaps(mine, _contended(other["touches"], shared)):
            return f"files contested with {other['id']}"
    return None


def contested_with(
    con: sqlite3.Connection,
    phase_id: str,
    paths: Iterable[str],
    now: float | None = None,
    *,
    config: Config | None = None,
) -> list[str]:
    """The active phases, other than `phase_id` and the one it stacks with, whose files overlap
    `paths`: what `start_phase` refuses to run together. `shared_paths` are nobody's."""
    cfg = _cfg(config)
    board = _board(con, _now(now), cfg)
    phase = _phase(con, phase_id)
    wanted = _contended(json.dumps(list(paths)), cfg.shared_paths)
    return [
        other["id"]
        for other in board.active
        if other["id"] != phase_id
        and not _stacked_pair(phase, other)
        and _overlaps(wanted, _contended(other["touches"], cfg.shared_paths))
    ]


def _stacked_pair(a: sqlite3.Row, b: sqlite3.Row) -> bool:
    """One stacks on the other: they share a history on purpose, so neither lane nor files are a
    conflict between the two."""
    return _get(a, "stacked_on") == b["id"] or _get(b, "stacked_on") == a["id"]


def _cfg(config: Config | None) -> Config:
    """The repository configuration; without it, the generic defaults."""
    return config or Config()


def _ineligible_reason(
    board: _Board,
    phase: sqlite3.Row,
    limit: int,
    shared: tuple[str, ...] = (),
    *,
    ignore_agent_limit: bool = False,
) -> str | None:
    pending_blockers = board.pending_blockers(phase["id"])
    if pending_blockers:
        return "waits for " + ", ".join(pending_blockers)
    unmerged = board.stack_candidates(phase["id"])
    if len(unmerged) > 1:
        kind = "PR_OPEN" if all(board.status[i] == "PR_OPEN" for i in unmerged) else "unmerged"
        return (
            f"cannot stack on multiple {kind} deps ({', '.join(unmerged)}); "
            "merge at least one first"
        )
    if (c := _conflict(board, phase, shared)) is not None:
        return c
    if not ignore_agent_limit and len(board.active) >= limit:
        return f"limit of {limit} agents in parallel"
    return None


def _renew(con: sqlite3.Connection, agent: str, session: str | None, now: float) -> None:
    """A call renews the claims of its own session that have not expired; a claim nobody's session
    holds (after `reassign`, or from before sessions) is bound to it first. A caller without a
    session renews only those. The caller holds the transaction."""
    live = " AND started=1 AND merged_sha IS NULL AND lease_until>=?"
    if session is not None:
        if not _is_open(con, session):
            return
        con.execute(
            "UPDATE phases SET claimed_session=? WHERE claimed_by=? AND claimed_session IS NULL"
            + live,
            (session, agent, now),
        )
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND claimed_session IS ?" + live,
        (now + PHASE_LEASE_S, agent, session, now),
    )


def _limit_candidates(
    candidates: list[dict[str, Any]], lanes: dict[str, str | None], slots: int
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Of the phases that can start, only one per lane (those in the same lane do not run together)
    and at most the free agent slots. The rest become `waiting`, with the reason."""
    queue: list[dict[str, Any]] = []
    deferred: list[dict[str, str]] = []
    lane_owner: dict[str, str] = {}
    for c in candidates:
        lane = lanes[c["phase"]]
        if lane and lane in lane_owner:
            deferred.append(
                {"phase": c["phase"], "reason": f"same lane {lane} as {lane_owner[lane]}"}
            )
        elif len(queue) >= slots:
            deferred.append(
                {"phase": c["phase"], "reason": f"no slot: room for {slots} more agent(s)"}
            )
        else:
            queue.append(c)
            if lane:
                lane_owner[lane] = c["phase"]
    return queue, deferred


def _phase_agents(f: sqlite3.Row, column: str) -> list[str]:
    """Assigned agent/family list on a phase row (`implementers` or `reviewers`), tolerating
    older read-only databases that do not have the column."""
    raw = _get(f, column)
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    return [x for x in cast(list[object], items) if isinstance(x, str) and x.strip()]


def agent_matches_assignment(
    con: sqlite3.Connection,
    agent: str,
    assigned: Sequence[str],
    *,
    session: str | None = None,
) -> bool:
    """True when `assigned` is empty (anyone allowed) or `agent` matches any entry by exact id,
    resolved model family (e.g. `claude`, `gemini`), or `owner`/`human`."""
    if not assigned:
        return True
    wanted = {x.strip().lower() for x in assigned if x.strip()}
    if not wanted:
        return True
    if agent.lower() in wanted:
        return True
    if agent == OWNER and "human" in wanted:
        return True
    family = _family_of(con, agent, session)
    if family and family.lower() in wanted:
        return True
    base = agent_family(agent)
    return bool(base and base.lower() in wanted)


def ready_work(
    con: sqlite3.Connection,
    agent: str,
    now: float | None = None,
    *,
    renew: bool = True,
    config: Config | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """The agent's queue: P1 fix what the reviewer sent back, send or fix a plan that is owed,
    decide another agent's pending plan (`review_plan`), and what was decided for this agent
    since it last looked (`plan_approved`, `read_answer`: shown once, see `_decided`); P2 start an
    unblocked phase (all
    dependencies MERGED, no lane or file contention). P2 brings at most one phase per lane and only
    the slots that still fit under the limit of parallel agents. `renew=False` only reads (whoever
    waits from outside must not keep another agent's phases alive)."""
    now = _now(now)
    limit = _cfg(config).max_agents
    reap_dead(con, now)  # whatever `renew` says: a dead session holds nothing
    if renew:
        with transaction(con):
            _renew(con, agent, session, now)
    p1: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    lanes: dict[str, str | None] = {}
    waiting: list[dict[str, str]] = []
    cfg = _cfg(config)
    board = _board(con, now, cfg)
    for f in board.phases:
        st = board.status[f["id"]]
        if st == "CHANGES_REQUESTED" and f["claimed_by"] == agent:
            r = _last_review(con, f["id"])
            n = len(json.loads(r["findings"] or "[]")) if r else 0
            p1.append({"priority": 1, "action": "fix", "phase": f["id"], "findings": n})
        elif st == "IN_PROGRESS" and f["claimed_by"] == agent:
            p1 += _plan_work(con, f, cfg)
        elif st in ("OPEN", "ABANDONED"):
            assigned_impl = _phase_agents(f, "implementers")
            if assigned_impl and not agent_matches_assignment(
                con, agent, assigned_impl, session=session
            ):
                waiting.append(
                    {"phase": f["id"], "reason": f"assigned to {', '.join(assigned_impl)}"}
                )
                continue
            reason = _ineligible_reason(board, f, limit, cfg.shared_paths)
            if reason is not None:
                waiting.append({"phase": f["id"], "reason": reason})
                continue
            action = "take_over" if st == "ABANDONED" else "start"
            candidates.append(
                {"priority": 2, "action": action, "phase": f["id"], "title": f["title"]}
            )
            lanes[f["id"]] = f["lane"]
    p1 += [
        {"priority": 1, "action": "review_plan", "plan": r["id"], "phase": r["phase_id"],
         "author": r["agent"]}
        for r in reviewable_plans(con, agent, cfg)
    ]  # fmt: skip
    p1 += _decided(con, agent, p1, deliver=renew)
    slots = max(limit - len(board.active), 0)
    p2, deferred = _limit_candidates(candidates, lanes, slots)
    alive = [f for f in board.phases if board.status[f["id"]] != "DROPPED"]
    merged = sum(1 for f in alive if board.status[f["id"]] == "MERGED")
    return {
        "agent": agent,
        "queue": p1 + p2,
        "waiting": (waiting + deferred)[:10],
        "active": [f["id"] for f in board.active],
        "merged": f"{merged}/{len(alive)}",
    }


def plan_holders(con: sqlite3.Connection) -> dict[str, str | None]:
    """Who holds each phase that has a plan."""
    rows = con.execute(
        "SELECT id, claimed_by FROM phases WHERE id IN (SELECT phase_id FROM plans)"
    ).fetchall()
    return {r["id"]: r["claimed_by"] for r in rows}


def pending_plans(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """The newest plan of each phase, while it waits for a verdict and the phase is still to be
    done: the plan of a phase already merged or dropped has nothing left to decide."""
    return con.execute(
        "SELECT * FROM plans WHERE id IN (SELECT MAX(id) FROM plans GROUP BY phase_id)"
        " AND status='pending' AND phase_id IN"
        " (SELECT id FROM phases WHERE merged_sha IS NULL AND dropped_at IS NULL) ORDER BY id"
    ).fetchall()


def reviewable_plans(con: sqlite3.Connection, agent: str, cfg: Config) -> list[sqlite3.Row]:
    """The pending plans `agent` may decide: none when the owner decides them
    (`plan_reviewer = "owner"`), never its own nor that of a phase it holds (taken over) and,
    under `review_other_family`, not those of its family. Only the newest plan of each phase
    counts."""
    if cfg.plan_reviewer != "agent":
        return []
    pending = pending_plans(con)
    holders = plan_holders(con)
    family = agent_family(agent) if cfg.review_other_family else None

    def allowed(r: sqlite3.Row) -> bool:
        involved = [a for a in (r["agent"], holders.get(r["phase_id"])) if a]
        return agent not in involved and (
            family is None or all(family != agent_family(a) for a in involved)
        )

    return [r for r in pending if allowed(r)]


def _plan_work(con: sqlite3.Connection, f: sqlite3.Row, cfg: Config) -> list[dict[str, Any]]:
    """The queue item of a phase in progress that still owes a plan (none sent, or sent back), or
    whose plan was approved and the agent was not told yet."""
    if not (f["plan_review"] or cfg.plan_review):
        return []
    r = con.execute(
        "SELECT id, status, notes, acked FROM plans WHERE phase_id=? ORDER BY id DESC LIMIT 1",
        (f["id"],),
    ).fetchone()
    if r is None:
        return [{"priority": 1, "action": "submit_plan", "phase": f["id"]}]
    if r["status"] == "changes_requested":
        return [{"priority": 1, "action": "fix_plan", "phase": f["id"], "notes": r["notes"] or ""}]
    if r["status"] == "approved" and not r["acked"]:
        return [{"priority": 1, "action": "plan_approved", "phase": f["id"], "plan": r["id"]}]
    return []


def _decided(
    con: sqlite3.Connection, agent: str, p1: list[dict[str, Any]], *, deliver: bool
) -> list[dict[str, Any]]:
    """What the owner answered to this agent (`read_answer`: a question, a scope or a phase
    request) since it last read its queue. Without these and `plan_approved`, an agent waiting
    for a verdict on its plan or for an answer had nothing to be woken by.

    They are news, not work: with `deliver` (the agent's own `ready_work`) they are marked as
    told, together with the `plan_approved` items already in `p1`, and do not come back. A wait
    reads without `deliver`, so it wakes the agent and leaves the news for it to read."""
    rows = con.execute(
        "SELECT * FROM requests WHERE agent=? AND status!='open' AND acked=0 ORDER BY id", (agent,)
    ).fetchall()
    answers = [
        {"priority": 1, "action": "read_answer", "request": r["id"], "kind": r["kind"],
         "status": r["status"], "phase": r["phase_id"], "answer": r["answer"] or ""}
        for r in rows
    ]  # fmt: skip
    if deliver:
        con.executemany("UPDATE requests SET acked=1 WHERE id=?", [(r["id"],) for r in rows])
        told = [(x["plan"],) for x in p1 if x["action"] == "plan_approved"]
        con.executemany("UPDATE plans SET acked=1 WHERE id=?", told)
    return answers


def _worktree_name(branch: str) -> str:
    return branch.replace("/", "-")


def start_phase(  # noqa: PLR0913 -- optional keyword flags for tests, session and manual start
    con: sqlite3.Connection,
    repo: Path,
    agent: str,
    phase_id: str,
    *,
    now: float | None = None,
    fetch: bool = True,
    config: Config | None = None,
    session: str | None = None,
    ignore_agent_limit: bool = False,
) -> dict[str, Any]:
    """Claims the phase and creates the worktree `<repo>/.claude/worktrees/<branch>` from its base
    (not from the repository's default branch). Returns the agent's isolation variables. With
    `ignore_agent_limit=True` (manual owner trigger), bypasses `max_agents`."""
    now = _now(now)
    cfg = _cfg(config)
    limit = cfg.max_agents
    reap_dead(con, now)
    with transaction(con):
        f = _phase(con, phase_id)
        st = phase_status(con, phase_id, now, config=cfg)
        if st not in ("OPEN", "ABANDONED"):
            raise BifrostError(
                f"phase '{phase_id}' is {st}; only OPEN or ABANDONED can be started",
                code="PHASE_STATUS_INVALID",
            )
        assigned_impl = _phase_agents(f, "implementers")
        if (
            assigned_impl
            and not ignore_agent_limit
            and not agent_matches_assignment(con, agent, assigned_impl, session=session)
        ):
            raise BifrostError(
                f"phase '{phase_id}' is assigned to {', '.join(assigned_impl)}, not {agent}",
                code="PHASE_ASSIGNED_TO_OTHER",
            )
        reason = _ineligible_reason(
            _board(con, now, cfg),
            f,
            limit,
            cfg.shared_paths,
            ignore_agent_limit=ignore_agent_limit,
        )
        if reason is not None:
            code = "AGENT_LIMIT" if reason.startswith("limit of ") else "PHASE_BLOCKED"
            raise BifrostError(f"phase '{phase_id}' is not unblocked: {reason}", code=code)
        previous = (
            f["started"], f["claimed_by"], f["lease_until"], f["worktree"],
            f["stacked_on"], f["slot"], f["claimed_session"],
        )  # fmt: skip
        handover = _handover(con, f, agent)
        slot = _free_slot(con, f)
        unmerged = _stack_candidates(con, phase_id, now)
        stacked_on = unmerged[0] if len(unmerged) == 1 else f["stacked_on"]
        con.execute(
            "UPDATE phases SET started=1, claimed_by=?, claimed_session=?, lease_until=?,"
            " stacked_on=?, slot=? WHERE id=?",
            (agent, session, now + PHASE_LEASE_S, stacked_on, slot, phase_id),
        )
        f = _phase(con, phase_id)
        parent = live_parent(con, f)
    # guarded by the session: a claim that changed hands meanwhile is left as its holder has it
    mine = (phase_id, agent, session)
    guard = " WHERE id=? AND claimed_by=? AND claimed_session IS ?"
    try:
        destination, reused, warning = _prepare_worktree(repo, f, fetch, parent)
    except BaseException:
        # git failed after the claim was stored: put the phase back as it was, so the lane and the
        # agent slot are not stuck until the claim expires
        with transaction(con):
            con.execute(
                "UPDATE phases SET started=?, claimed_by=?, lease_until=?, worktree=?,"
                " stacked_on=?, slot=?, claimed_session=?" + guard,
                (*previous, *mine),
            )
        raise
    with transaction(con):
        stored = con.execute(
            "UPDATE phases SET worktree=?" + guard, (str(destination), *mine)
        ).rowcount
        if not stored:
            raise BifrostError(
                f"phase '{phase_id}' changed hands while its worktree was being prepared",
                code="CLAIM_LOST",
            )
        _event(
            con, "phase_started", agent, phase_id, now,
            branch=f["branch"], stacked_on=f["stacked_on"],
        )  # fmt: skip
    output: dict[str, Any] = {
        "phase": phase_id,
        "branch": f["branch"],
        "base_branch": f["base_branch"],
        "worktree": str(destination),
        "reused": reused,
        "lane": f["lane"],
        "touches": json.loads(f["touches"]),
        "plan_path": f["plan_path"],
        "instructions": f["instructions"],
        "env": {"BIFROST_AGENT": agent, **cfg.phase_environment(agent, phase_id, slot)},
    }
    if handover is not None:
        output["handover"] = handover
    output.update(_start_phase_context(con, repo, f, phase_id))
    if parent is not None:
        output["stacked_on"] = parent["id"]
        output["stacked_branch"] = parent["branch"]
    if warning:
        output["warning"] = warning
    return output


def _free_slot(con: sqlite3.Connection, f: sqlite3.Row) -> int:
    """The lowest number (from 1) no other running phase holds: what `{slot}` in `[phase_env]`
    becomes, so each worktree gets its own port or database name. A phase keeps its number while
    nobody else took it. Call it inside the transaction that stores the number."""
    taken = {
        r["slot"]
        for r in con.execute(
            "SELECT slot FROM phases WHERE started=1 AND merged_sha IS NULL AND dropped_at IS NULL"
            " AND slot IS NOT NULL AND id<>?",
            (f["id"],),
        )
    }
    if f["slot"] is not None and f["slot"] not in taken:
        return int(f["slot"])
    return next(n for n in range(1, len(taken) + 2) if n not in taken)


def _ensure_slot(con: sqlite3.Connection, phase_id: str) -> int:
    """The phase's slot, given now to one that has none: started before slots existed, or
    restored from the state mirror."""
    with transaction(con):
        f = _phase(con, phase_id)
        if f["slot"] is not None:
            return int(f["slot"])
        slot = _free_slot(con, f)
        con.execute("UPDATE phases SET slot=? WHERE id=?", (slot, phase_id))
    return slot
def _handover(con: sqlite3.Connection, f: sqlite3.Row, agent: str) -> dict[str, Any] | None:
    """What the agent taking a phase over needs from whoever held it before: who it was, how many
    rounds the phase went through and the last verdict with its findings. None on a first start."""
    if not f["started"] or f["claimed_by"] in (None, agent):
        return None
    reviews = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict IS NOT NULL AND verdict<>'superseded'"
        " ORDER BY id",
        (f["id"],),
    ).fetchall()
    trail: dict[str, Any] = {"previous_agent": f["claimed_by"], "reviews": len(reviews)}
    if reviews:
        last = reviews[-1]
        trail["last_review"] = {
            "review": last["id"], "verdict": last["verdict"], "reviewer": last["claimed_by"],
            "summary": last["summary"], "notes": last["notes"] or "",
            "findings": _read_findings(last["findings"]),
        }  # fmt: skip
    return trail


def _stack_ref(cwd: Path, branch: str) -> str:
    """The parent's branch as git knows it here: the local one (the freshest: its worktree lives
    in this repository), else the remote's."""
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    raise BifrostError(
        f"branch '{branch}' of the phase this one stacks on does not exist here",
        code="STACK_PARENT_MISSING",
    )


def _compare_ref(cwd: Path, f: sqlite3.Row, parent: sqlite3.Row | None) -> str:
    """What a phase grows from and is compared against: its parent's branch while the parent's
    work is not in the base, else the base."""
    return _stack_ref(cwd, parent["branch"]) if parent else _base_ref(cwd, f["base_branch"])


def _prepare_worktree(
    repo: Path, f: sqlite3.Row, fetch: bool, parent: sqlite3.Row | None
) -> tuple[Path, bool, str | None]:
    """Creates (or reuses) the phase's worktree. A failing fetch does not stop the work, but becomes
    a warning: the branch is created from the base's local ref, which may be behind the remote.
    A stacked phase (`stacked` = its parent's branch) is created from that branch instead."""
    warning = None
    if fetch and (error := _update_base(repo, f["base_branch"])) is not None:
        warning = (
            f"fetch of origin/{f['base_branch']} failed ({error}); the branch uses the local ref, "
            "which may be out of date"
        )
    if fetch and parent is not None:
        # a parent known only to origin (state from another machine) needs its ref here; a
        # failure is fine, an APPROVED parent may never have been pushed
        _update_base(repo, parent["branch"])
    destination = repo / ".claude" / "worktrees" / _worktree_name(f["branch"])
    reused = destination.exists()
    if not reused:
        ref = _compare_ref(repo, f, parent)
        local = f"refs/heads/{f['branch']}"
        exists = _git(repo, "rev-parse", "--verify", "--quiet", local, check=False)
        if exists.returncode == 0:
            _git(repo, "worktree", "add", "-q", str(destination), f["branch"])
        else:
            _git(repo, "worktree", "add", "-q", str(destination), "-b", f["branch"], ref)
    return destination, reused, warning


# ── review ───────────────────────────────────────────────────────────────────────────────────


_REVIEWABLE = ("IN_PROGRESS", "ABANDONED", "IN_REVIEW", "CHANGES_REQUESTED", "BLOCKED")


def review_cwd(con: sqlite3.Connection, repo: Path, agent: str, now: float | None = None) -> Path:
    """Directory for a `request_review` sent with no `cwd`: the worktree of the one phase the agent
    is working on. The MCP server runs at the repository root (usually on a protected branch), so
    its own directory would never resolve the phase. Zero or several candidates: the repository,
    and the protected-branch refusal tells the agent to pass `cwd`."""
    now = _now(now)
    rows = con.execute(
        "SELECT id, worktree FROM phases WHERE claimed_by=? AND worktree IS NOT NULL", (agent,)
    ).fetchall()
    found = [
        Path(r["worktree"])
        for r in rows
        if phase_status(con, r["id"], now) in _REVIEWABLE and Path(r["worktree"]).is_dir()
    ]
    return found[0] if len(found) == 1 else repo


def _phase_of_branch(con: sqlite3.Connection, branch: str) -> sqlite3.Row:
    f = con.execute("SELECT * FROM phases WHERE branch=?", (branch,)).fetchone()
    if f is None:
        raise BifrostError(
            f"branch '{branch}' does not belong to any registered phase",
            code="BRANCH_WITHOUT_PHASE",
        )
    return f


def _check_scope(f: sqlite3.Row, files: list[str], cfg: Config) -> None:
    """Refuses empty `touches` (unless `empty_touches = "allow"`) and files outside `touches`."""
    scope = json.loads(f["touches"])
    if not scope and files and cfg.empty_touches == "refuse":
        raise BifrostError(
            f"phase '{f['id']}' does not declare `touches` and the review has changed files: "
            "with no declared scope, any change would pass. Declare `touches` in the phase's unit "
            'or, in the repo\'s .bifrost/config.toml, set empty_touches = "allow" to allow it',
            code="TOUCHES_EMPTY",
        )
    outside = [a for a in files if scope and not any(matches(a, p) for p in scope)]
    if outside:
        raise BifrostError(
            "files outside the phase's scope (touches): " + ", ".join(outside),
            code="SCOPE_VIOLATION",
        )


@dataclass(frozen=True)
class _Limits:
    """`timeout_s` for each command and, when configured, one deadline for all of them."""

    each: int
    until: float | None  # `time.monotonic()`; None = no total limit

    @classmethod
    def of(cls, gate: ReviewGate) -> _Limits:
        total = gate.total_timeout_s
        return cls(gate.timeout_s, None if total is None else time.monotonic() + total)


@dataclass(frozen=True)
class _Run:
    exit_code: int
    output: str
    broken: bool  # it could not run or did not end in time: says nothing about the change


def _run_command(
    command: list[str], cwd: Path, limits: _Limits, env: dict[str, str] | None = None
) -> _Run:
    left = None if limits.until is None else limits.until - time.monotonic()
    if left is not None and left <= 0:
        return _Run(124, "not run: the gate's total_timeout_s had already passed", True)
    total_is_next = left is not None and left < limits.each
    timeout = left if left is not None and total_is_next else limits.each
    r = procs.run(command, cwd=cwd, timeout=timeout, env=env)
    if r.ended == "not_started":
        return _Run(127, f"could not start: {r.error}", True)
    if r.ended == "finished" and r.broken:
        return _Run(r.exit_code or 0, f"{r.output}\nkilled from outside, not a failure of it", True)
    if r.ended == "timed_out":
        name = "total_timeout_s" if total_is_next else "timeout_s"
        return _Run(124, f"{r.output}\ntimed out ({name})", True)
    return _Run(r.exit_code or 0, r.output, False)


def _refuse_gate(headline: str, failures: list[tuple[bool, str]]) -> None:
    """`REVIEW_GATE_ERROR` when nothing that ran failed: the change is not to blame."""
    if not failures:
        return
    broken = all(b for b, _ in failures)
    if broken:
        headline = "the review gate could not run (not a failure of the change):"
    raise BifrostError(
        headline + "\n" + "\n\n".join(text for _, text in failures),
        code="REVIEW_GATE_ERROR" if broken else "REVIEW_GATE_FAILED",
    )


def _run_gate(cwd: Path, files: list[str], gate: ReviewGate, limits: _Limits) -> None:
    """Runs `[review_gate].commands` over the changed files with the configured extensions that
    still exist and live under `gate.cwd`. Refuses listing each failed command and the tail of its
    output."""
    base = (cwd / gate.cwd).resolve()
    targets: list[str] = []
    for a in files:
        p = (cwd / a).resolve()
        if p.suffix in gate.extensions and p.is_file() and p.is_relative_to(base):
            targets.append(p.relative_to(base).as_posix())
    if not targets:
        return
    failures: list[tuple[bool, str]] = []
    for template in gate.commands:
        try:
            parts = shlex.split(template)
        except ValueError as e:
            failures.append((True, f"$ {template}\ncould not be read: {e}"))
            continue
        cmd = [x for p in parts for x in (targets if p == FILES_PLACEHOLDER else [p])]
        r = _run_command(cmd, base, limits, for_checks())
        if r.exit_code != 0:
            shown = " ".join(shlex.quote(x) for x in cmd)
            output = "\n".join(r.output.strip().splitlines()[-40:])
            text = f"$ {shown}  (exit {r.exit_code}, cwd {gate.cwd.as_posix()})\n{output}"
            failures.append((r.broken, text))
    _refuse_gate(
        "review_gate failed on the files changed by the phase; fix and commit before asking "
        "for review:",
        failures,
    )


def _check_size(cwd: Path, ref: str, head: str, files: list[str], cfg: Config) -> None:
    """Refuses a review above `max_changed_files` or `max_changed_lines`: a diff nobody can read
    gets approved without being read. The way out is to split the phase."""
    if cfg.max_changed_files and len(files) > cfg.max_changed_files:
        raise BifrostError(
            f"{len(files)} changed files, the limit is {cfg.max_changed_files} "
            "(max_changed_files): split the phase into smaller ones",
            code="REVIEW_TOO_LARGE",
        )
    if not cfg.max_changed_lines:
        return
    lines = 0
    # -M: a moved file is not rewritten lines, whatever `diff.renames` says on this machine
    for row in _git(cwd, "diff", "-M", "--numstat", f"{ref}...{head}").stdout.splitlines():
        added, removed, *_ = row.split("\t")
        lines += sum(int(n) for n in (added, removed) if n.isdigit())  # "-" marks a binary file
    if lines > cfg.max_changed_lines:
        raise BifrostError(
            f"{lines} changed lines, the limit is {cfg.max_changed_lines} "
            "(max_changed_lines): split the phase into smaller ones",
            code="REVIEW_TOO_LARGE",
        )


def _run_checks(
    base: Path, commands: list[str], limits: _Limits, extra_env: dict[str, str]
) -> list[dict[str, Any]]:
    """Runs each command as written and returns what was seen: command, exit code, seconds and
    the tail of the output. Refuses if any fails. `extra_env` is the phase's own variables, so
    the suite uses the ports and names the agent was given."""
    env = {**for_checks(), **extra_env}
    seen: list[dict[str, Any]] = []
    failures: list[tuple[bool, str]] = []
    for command in commands:
        started = time.monotonic()
        r = _run_command(shlex.split(command), base, limits, env)
        tail = "\n".join(r.output.strip().splitlines()[-15:])[-2000:]
        seconds = round(time.monotonic() - started, 1)
        seen.append(
            {"command": command, "exit_code": r.exit_code, "seconds": seconds, "tail": tail}
        )
        if r.exit_code != 0:
            failures.append((r.broken, f"$ {command}  (exit {r.exit_code}, cwd {base})\n{tail}"))
    _refuse_gate("the phase's checks failed; fix and commit before asking for review:", failures)
    return seen


def _removed_tests(cwd: Path, ref: str, head: str, globs: tuple[str, ...]) -> list[str]:
    """The test files the branch took away: deleted, or renamed to a path that is no test. One
    moved or renamed to another test path is still there, so it is not listed."""

    def is_test(path: str) -> bool:
        return any(matches(path, g) for g in globs)

    fields = iter(
        _git(
            cwd, "diff", "-M", "--diff-filter=DR", "--name-status", "-z", f"{ref}...{head}"
        ).stdout.split("\0")
    )  # fmt: skip
    removed: list[str] = []
    for status in fields:
        if not status:
            break
        old = next(fields)
        new = next(fields) if status.startswith("R") else None  # `R<score>`, old path, new path
        if is_test(old) and not (new and is_test(new)):
            removed.append(old)
    return removed


def _evidence(
    cwd: Path, ref: str, head: str, f: sqlite3.Row, files: list[str], cfg: Config,
    source: dict[str, str] | None, stored: sqlite3.Row | None,
) -> dict[str, Any]:  # fmt: skip
    """What bifrost itself saw of this request, kept with the review: the checks it ran
    (`[review_gate].verify`, then the phase's own `checks`), the test files the branch took away,
    the skips and check settings it changed and where the policy came from. A deleted test makes
    the suite pass just like a fixed bug does, so the reviewer is told. Empty when there is
    nothing to say. Asked again for the head of the `stored` review, what was seen then stands and
    nothing runs."""
    if stored is not None:
        return _stored_evidence(stored)
    gate = cfg.review_gate or ReviewGate()
    limits = _Limits.of(gate)
    if cfg.review_gate is not None:
        _run_gate(cwd, files, gate, limits)
    commands = [*gate.verify, *json.loads(f["checks"])]
    evidence: dict[str, Any] = {}
    if commands:
        agent = f["claimed_by"]
        env = {"BIFROST_AGENT": agent, **cfg.phase_environment(agent, f["id"], int(f["slot"]))}
        base = (cwd / gate.cwd).resolve()
        evidence["checks"] = _run_checks(base, commands, limits, env)
    removed = _removed_tests(cwd, ref, head, gate.tests_glob)
    if removed:
        evidence["removed_tests"] = removed
    diff = _git(
        cwd, "diff", "-M", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/",
        "--dst-prefix=b/", f"{ref}...{head}",
    ).stdout  # fmt: skip
    evidence.update(scan_diff(diff))
    if source:
        evidence["policy"] = source
    return evidence


def _review_policy(cwd: Path, base: str, cfg: Config) -> tuple[Config, dict[str, str] | None]:
    """`cfg` with the gate, `critical_paths` and `empty_touches` as the base commit has them, and
    where they came from. A base with no config file leaves `cfg`, the one of the main checkout."""
    found = policy.read(cwd, base)
    theirs = found.config
    if found.source == "checkout":
        return cfg, {"source": "checkout"} if theirs != Config() else None
    mine = replace(
        cfg, review_gate=theirs.review_gate, critical_paths=theirs.critical_paths,
        empty_touches=theirs.empty_touches,
    )  # fmt: skip
    return mine, {"source": found.source, "ref": str(found.ref), "commit": str(found.commit)}


@contextmanager
def _gate_lock(con: sqlite3.Connection, phase_id: str) -> Generator[None]:
    """One gate at a time per phase, across processes: a file lock next to the database, gone
    with the process that held it. A second request is refused, not queued."""
    database = con.execute("PRAGMA database_list").fetchone()["file"]
    if not database:  # in memory: nobody else can see this queue
        yield
        return
    path = f"{database}.gate-{quote(phase_id, safe='')}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BifrostError(
                f"the review gate of '{phase_id}' is already running; wait for it to end",
                code="REVIEW_GATE_BUSY",
            ) from None
        yield
    finally:
        os.close(fd)


def _same_head_review(
    con: sqlite3.Connection, phase_id: str, agent: str, head: str
) -> sqlite3.Row | None:
    """The open review this author already has for `head`: its gate ran and passed."""
    r = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict IS NULL"
        " ORDER BY created_at DESC, id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    return r if r and r["head_sha"] == head and r["implemented_by"] == agent else None
def _write_request(
    con: sqlite3.Connection,
    f: sqlite3.Row,
    author: tuple[str, str | None],
    data: tuple[Any, ...],
    now: float,
) -> int:
    """Inside the transaction: keeps 1 open review per phase and returns its id."""
    open_rows = con.execute(
        "SELECT id, status, claimed_by, claim_until, implemented_by FROM reviews"
        " WHERE phase_id=? AND verdict IS NULL ORDER BY created_at, id",
        (f["id"],),
    ).fetchall()
    # never 2 open reviews in a phase: one being reviewed refuses the new request (safe: the
    # reviewer's work is not thrown away); otherwise the newest is replaced in place and any
    # extra (legacy data) is closed as SUPERSEDED
    for o in open_rows:
        if o["status"] == "CLAIMED" and (o["claim_until"] or 0) >= now:
            raise BifrostError(
                f"review {o['id']} is being reviewed by {o['claimed_by']}; "
                "wait for the verdict (or for the reviewer's claim to expire) before asking "
                "again",
                code="REVIEW_IN_PROGRESS",
            )
    open_review = open_rows[-1] if open_rows else None
    agent, family = author
    # a review another name opened is closed, not rewritten: its author stays on record
    if open_review is not None and open_review["implemented_by"] != agent:
        open_review = None
        _supersede(con, [o["id"] for o in open_rows])
    else:
        _supersede(con, [o["id"] for o in open_rows[:-1]])
    # asking again proves the author read the earlier verdicts of this phase: they leave the inbox
    con.execute(
        "UPDATE reviews SET acked=1 WHERE phase_id=? AND verdict IS NOT NULL AND acked=0",
        (f["id"],),
    )
    if open_review is not None:
        con.execute(
            """UPDATE reviews SET head_sha=?, summary=?, tests=?, changed_files=?, commits=?,
               stat=?, criticality=?, evidence=?, changed_lines=?, family=?, status='PENDING',
               claimed_by=NULL, claim_until=NULL WHERE id=?""",
            (*data, family, open_review["id"]),
        )
        review_id = open_review["id"]
    else:
        review_id = con.execute(
            """INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,
               changed_files, commits, stat, criticality, evidence, changed_lines, family,
               created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f["id"], agent, *data, family, now),
        ).lastrowid
    return int(review_id or 0)


def _claimant_may_ask(
    con: sqlite3.Connection, f: sqlite3.Row, session: str | None, st: str
) -> bool:
    """The claim is the caller's session's, or nobody's; a phase sent back also goes to a successor
    of an ended session, under the same name."""
    held = f["claimed_session"]
    if held is None or held == session:
        return True
    return st == "CHANGES_REQUESTED" and not _is_open(con, held)


def _claim_snapshot(con: sqlite3.Connection, phase_id: str, now: float) -> tuple[Any, ...]:
    """What must not change while the gate runs: the claim, the state and the head under review."""
    f = _phase(con, phase_id)
    r = _last_review(con, phase_id)
    review = (r["id"], r["head_sha"], r["verdict"]) if r else None
    return f["claimed_by"], f["claimed_session"], phase_status(con, phase_id, now), review


def _require_clean(cwd: Path) -> None:
    dirty = _git(cwd, "status", "--porcelain").stdout.strip()
    if dirty:
        raise BifrostError(
            "there are uncommitted files; commit to the branch before the review:\n" + dirty
        )


def _claim_for(
    con: sqlite3.Connection, f: sqlite3.Row, agent: str, session: str | None, now: float
) -> tuple[Any, ...]:
    """Refuses a claim held by another session; returns what to compare before writing."""
    claim = _claim_snapshot(con, f["id"], now)
    if not _claimant_may_ask(con, f, session, claim[2]):
        raise BifrostError(
            f"phase '{f['id']}' is reserved by another session of {agent}; if it is ABANDONED, "
            "resume it with start_phase, else ask the owner to `bifrost reassign` it",
            code="PHASE_RESERVED_BY_OTHER_AGENT",
        )
    return claim


def _claim_unchanged(
    con: sqlite3.Connection, phase_id: str, claim: tuple[Any, ...], now: float
) -> None:
    if _claim_snapshot(con, phase_id, now) != claim:
        raise BifrostError(
            f"the claim on '{phase_id}' changed while the checks ran (holder, state or "
            "reviewed head); nothing was stored",
            code="CLAIM_CHANGED",
        )


def _claimable(
    con: sqlite3.Connection, f: sqlite3.Row, agent: str, session: str | None, now: float
) -> tuple[Any, ...]:
    """Refuses a closed phase and a claim that is not the caller's; returns the claim."""
    _refuse_closed(f)
    if f["claimed_by"] != agent:
        raise BifrostError(
            f"phase '{f['id']}' is reserved for {f['claimed_by']}, not for {agent}",
            code="PHASE_RESERVED_BY_OTHER_AGENT",
        )
    return _claim_for(con, f, agent, session, now)


def check_same_repository(repo: Path, cwd: Path) -> None:
    """Refuses a `cwd` that is not a checkout of `repo`. Another clone has its own `origin/<base>`,
    and with it a gate, a scope check and critical paths of its own choosing."""

    def common(where: Path) -> str:
        found = _git(where, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False)
        return os.path.realpath(found.stdout.strip()) if found.returncode == 0 else ""

    if not common(cwd) or common(cwd) != common(repo):
        raise BifrostError(
            f"{cwd} is not a worktree of {repo}; pass the `worktree` start_phase returned",
            code="REVIEW_WRONG_REPOSITORY",
        )


def review_phase(con: sqlite3.Connection, cwd: Path, config: Config | None = None) -> sqlite3.Row:
    """The phase `request_review` from `cwd` is about: the one of the branch checked out there."""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    bases = {r["base_branch"] for r in _phases(con) if not r["stacked_on"]}
    if branch in _cfg(config).protected_branches or branch in bases:
        raise BifrostError(
            f"'{branch}' is a protected or integration branch; "
            "ask for a review of the phase's branch (pass `cwd` = the phase's worktree, "
            "the `worktree` returned by start_phase)",
            code="BRANCH_PROTECTED",
        )
    return _phase_of_branch(con, branch)


def phase_of_review(con: sqlite3.Connection, review_id: int) -> str | None:
    """The phase a review belongs to, or None when there is no such review."""
    row = con.execute("SELECT phase_id FROM reviews WHERE id=?", (review_id,)).fetchone()
    return None if row is None else str(row["phase_id"])
def request_review(
    con: sqlite3.Connection,
    cwd: Path,
    agent: str,
    summary: str,
    tests: str,
    *,
    now: float | None = None,
    config: Config | None = None,
    session: str | None = None,
) -> dict[str, Any]:
    """Opens (or replaces, in the same round) the review of the current branch's phase. Refuses:
    dirty tree, zero commits over the base, protected or integration branch, files outside
    `touches`, a claim held by another session, a gate already running for the phase. The gate,
    `critical_paths` and `empty_touches` are the base's. An open review of the same head is
    rewritten with the new `summary` and `tests` without running the gate again."""
    fixed = now
    now = _now(now)
    cfg = _cfg(config)
    if not summary.strip() or not tests.strip():
        raise BifrostError(
            "summary and tests are required (tests: commands run and their result)",
            code="REVIEW_DATA_REQUIRED",
        )
    f = review_phase(con, cwd, cfg)
    _claimable(con, f, agent, session, now)
    if (_get(f, "plan_review") or cfg.plan_review) and plan_state(con, f["id"]) != "approved":
        raise BifrostError(
            f"phase '{f['id']}' needs an approved plan before a code review: send it with "
            "submit_plan and wait for the verdict",
            code="PLAN_NOT_APPROVED",
        )
    returned = con.execute(
        "SELECT COUNT(*) FROM reviews WHERE phase_id=? AND verdict='changes_requested'"
        " AND COALESCE(claimed_by, '')<>?",
        (f["id"], SYSTEM_REVIEWER),
    ).fetchone()[0]  # a merge conflict is not a round the author lost
    if returned >= cfg.max_rounds + f["extra_rounds"]:
        cap = cfg.max_rounds + f["extra_rounds"]
        raise BifrostError(
            f"limit of {cap} returns reached in '{f['id']}': stop and "
            f"report to the owner; they can allow one more with `bifrost grant-round {f['id']}`",
            code="RETURN_LIMIT_REACHED",
        )
    _require_clean(cwd)
    # a stacked phase is compared against its parent's branch: the reviewer sees its own work only
    ref = _compare_ref(cwd, f, live_parent(con, f))
    # one commit for everything the review says, even if HEAD moves while the checks run
    head = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    commits = int(_git(cwd, "rev-list", "--count", f"{ref}..{head}").stdout.strip())
    if commits == 0:
        raise BifrostError(f"0 commits in {ref}..HEAD: nothing to review")
    output = _git(cwd, "diff", "--no-renames", "--name-only", "-z", f"{ref}...{head}").stdout
    files = [
        a for a in output.split("\0") if a
    ]  # -z: no quoting and no splitting on spaces/accents
    cfg, source = _review_policy(cwd, f["base_branch"], cfg)
    _check_scope(f, files, cfg)
    _check_size(cwd, ref, head, files, cfg)
    critical = f["critical"] or any(cfg.is_critical(a) for a in files)
    stat = _git(
        cwd, "diff", "-M", "--shortstat", f"{ref}...{head}", env={"LC_ALL": "C"}
    ).stdout.strip()
    lines = sum(int(n) for n in re.findall(r"(\d+) (?:insertion|deletion)", stat))
    level = _CRITICAL if critical else "normal"
    with _gate_lock(con, f["id"]):
        # read again under the lock: the claim may have changed hands since `f` was read
        claim = _claimable(con, _phase(con, f["id"]), agent, session, now)
        stored = _same_head_review(con, f["id"], agent, head)
        _ensure_slot(con, f["id"])
        f = _phase(con, f["id"])
        found = _evidence(cwd, ref, head, f, files, cfg, source, stored)
        seen = json.dumps(found) if found else None
        data = (head, summary.strip(), tests.strip(), json.dumps(files), commits, stat, level,
                seen, lines)  # fmt: skip
        with transaction(con):
            now = _now(fixed)  # the gate takes minutes
            _claim_unchanged(con, f["id"], claim, now)
            author = (agent, _family_of(con, agent, session))
            review_id = _write_request(con, f, author, data, now)
            if session is not None:
                con.execute("UPDATE phases SET claimed_session=? WHERE id=?", (session, f["id"]))
            _renew(con, agent, session, now)
            _event(con, "review_requested", agent, f["id"], now, review=review_id, commits=commits)
    result: dict[str, Any] = {
        "review": review_id, "phase": f["id"], "head_sha": head, "commits": commits,
        "files": files, "criticality": level,
    }  # fmt: skip
    if found:
        result["evidence"] = found
    return result


def plan_state(con: sqlite3.Connection, phase_id: str) -> str | None:
    """`pending`, `approved` or `changes_requested`: the newest plan sent for the phase. None when
    there is none."""
    r = con.execute(
        "SELECT status FROM plans WHERE phase_id=? ORDER BY id DESC LIMIT 1", (phase_id,)
    ).fetchone()
    return None if r is None else str(r["status"])


def _stored_evidence(review: sqlite3.Row) -> dict[str, Any]:
    """`reviews.evidence`, or nothing in a database written before the column existed: the panel
    reads those on a read-only connection, which nothing migrates."""
    stored = dict(review).get("evidence")
    return json.loads(stored) if stored else {}


def list_pending(con: sqlite3.Connection, now: float | None = None) -> list[dict[str, Any]]:
    """Reviews waiting for a reviewer (PENDING, or claimed with an expired claim). Summary only.
    `compare_with` names the branch `files` and `stat` were measured against: the base, or the
    parent's branch for a phase stacked on one not merged yet (then `stacked_on` names the
    parent). It is a name, not a ref: the base is `origin/<name>` first, the parent's branch is
    the local one first."""
    now = _now(now)
    lines = con.execute(
        """SELECT r.*, p.title, p.branch, p.base_branch FROM reviews r
           JOIN phases p ON p.id = r.phase_id
           WHERE r.verdict IS NULL AND (r.status='PENDING' OR r.claim_until < ?)
             AND p.merged_sha IS NULL AND p.dropped_at IS NULL
           ORDER BY r.id""",
        (now,),
    ).fetchall()
    modes = {f["id"]: _get(f, "review_mode", "agent") for f in _phases(con)}

    def comparison(phase_id: str, base: str) -> dict[str, str]:
        parent = live_parent(con, _phase(con, phase_id))
        if parent is None:
            return {"compare_with": base}
        return {"compare_with": parent["branch"], "stacked_on": parent["id"]}

    def prior_extra(phase_id: str, review_id: int) -> dict[str, Any]:
        prior, total = _prior_reviews(con, phase_id, exclude_review_id=review_id)
        if not prior:
            return {}
        extra: dict[str, Any] = {"prior_reviews": prior}
        if total > len(prior):
            extra["prior_rounds"] = total
        return extra

    return [
        {"review": r["id"], "phase": r["phase_id"], "title": r["title"],
         "implemented_by": r["implemented_by"], "branch": r["branch"],
         "base_branch": r["base_branch"], "head_sha": r["head_sha"], "summary": r["summary"],
         "tests": r["tests"], "files": json.loads(r["changed_files"]), "stat": r["stat"],
         "criticality": _criticality(r["criticality"]),
         "evidence": _stored_evidence(r), "reviewer": modes[r["phase_id"]],
         **comparison(r["phase_id"], r["base_branch"]),
         **prior_extra(r["phase_id"], r["id"])}
        for r in lines
    ]  # fmt: skip


def claimable_reviews(
    con: sqlite3.Connection,
    agent: str | None = None,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> list[dict[str, Any]]:
    """`list_pending` minus what `claim_review` would refuse `agent`: what a wait for reviews
    wakes up for. A `review = "human"` phase is the owner's; without an agent, every
    agent-reviewable pending review."""
    pending = list_pending(con, now)

    def may(r: dict[str, Any]) -> bool:
        if r["reviewer"] == "human":
            return agent == OWNER
        if agent is None:
            return True
        return _reviewer_refusal(con, agent, r["phase"], config=config) is None

    return [r for r in pending if may(r)]


def _reviewer_refusal(
    con: sqlite3.Connection,
    agent: str,
    phase_id: str,
    *,
    config: Config | None,
    session: str | None = None,
) -> BifrostError | None:
    """Why `agent` may not review the phase, or None. Its authors are whoever asked for any round
    of it and whoever holds it now; with `review_other_family`, none of them may share the
    reviewer's family, and a family nobody can tell refuses too."""
    f = _phase(con, phase_id)
    authors: list[tuple[str, str | None]] = [
        (r["implemented_by"], r["family"])
        for r in con.execute(
            "SELECT implemented_by, family FROM reviews WHERE phase_id=? ORDER BY id", (phase_id,)
        )
    ]
    if f["claimed_by"]:
        authors.append((f["claimed_by"], _family_of(con, f["claimed_by"], f["claimed_session"])))
    if any(agent == name for name, _ in authors):
        return BifrostError("the reviewer cannot be the phase's author", code="REVIEWER_IS_AUTHOR")
    assigned_revs = _phase_agents(f, "reviewers")
    if (
        assigned_revs
        and agent != OWNER
        and not agent_matches_assignment(con, agent, assigned_revs, session=session)
    ):
        return BifrostError(
            f"phase '{phase_id}' is assigned for validation to {', '.join(assigned_revs)}, "
            f"not {agent}",
            code="REVIEWER_NOT_ASSIGNED",
        )
    if not _cfg(config).review_other_family or agent == OWNER:
        return None
    mine = _family_of(con, agent, session)
    # pairs, not a dict: one name may have had another family in an earlier round
    known = [(name, family or _family_of(con, name)) for name, family in authors]
    same = next((name for name, family in known if mine and family == mine), None)
    if same is not None:
        return BifrostError(
            f"{agent} and the author {same} are both '{mine}': this repository asks for a "
            "reviewer of another agent family (review_other_family)",
            code="REVIEWER_SAME_FAMILY",
        )
    unknown = [agent] if mine is None else sorted({n for n, family in known if not family})
    if unknown:
        return BifrostError(
            f"the agent family of {', '.join(unknown)} is unknown, and this repository asks for "
            "a reviewer of another one (review_other_family): set BIFROST_FAMILY in the MCP "
            "client configuration",
            code="REVIEWER_FAMILY_UNKNOWN",
        )
    return None


def _refuse_closed(f: sqlite3.Row) -> None:
    """A merged or dropped phase takes no more reviews."""
    if f["merged_sha"]:
        raise BifrostError(
            f"phase '{f['id']}' is already merged; it takes no more reviews",
            code="PHASE_ALREADY_MERGED",
        )
    if f["dropped_at"] is not None:
        raise BifrostError(
            f"phase '{f['id']}' was dropped from the plan; it takes no more reviews",
            code="PHASE_DROPPED",
        )


def claim_review(
    con: sqlite3.Connection,
    agent: str,
    review_id: int,
    now: float | None = None,
    *,
    config: Config | None = None,
    session: str | None = None,
) -> None:
    """Claims the review atomically; refuses who worked on any round of the phase and, with
    `review_other_family`, a reviewer of an author's agent family (the same model reviewing
    itself keeps the author's blind spots). A phase with `review = "human"` is claimed by the
    owner only (`bifrost claim --agent owner`, at a terminal)."""
    now = _now(now)
    with transaction(con):
        r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if r is None:
            raise BifrostError(f"review {review_id} does not exist", code="REVIEW_NOT_FOUND")
        phase_row = _phase(con, r["phase_id"])
        _refuse_closed(phase_row)
        if _get(phase_row, "review_mode", "agent") == "human" and agent != OWNER:
            raise BifrostError(
                f"phase '{r['phase_id']}' is reviewed by a person (review = \"human\"): the owner "
                f"claims it with `bifrost claim {review_id} --agent {OWNER}`",
                code="REVIEW_HUMAN_ONLY",
            )
        refusal = _reviewer_refusal(con, agent, r["phase_id"], config=config, session=session)
        if refusal is not None:
            raise refusal
        available = r["verdict"] is None and (
            r["status"] == "PENDING" or (r["claim_until"] or 0) < now
        )
        if not available:
            raise BifrostError(
                f"review {review_id} is not available (already claimed or decided)",
                code="REVIEW_UNAVAILABLE",
            )
        con.execute(
            "UPDATE reviews SET status='CLAIMED', claimed_by=?, claim_until=? WHERE id=?",
            (agent, now + CLAIM_REVIEW_S, review_id),
        )
        _event(con, "review_claimed", agent, r["phase_id"], now, review=review_id)


def _validate_findings(findings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not findings:
        raise BifrostError(
            "changes_requested requires non-empty `findings`", code="FINDINGS_REQUIRED"
        )
    return _check_findings(findings)


def _check_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for i, a in enumerate(findings):
        missing = {"file", "line", "problem", "expected"} - set(a)
        if missing:
            raise BifrostError(
                f"finding {i} is missing: {', '.join(sorted(missing))}", code="FINDING_INCOMPLETE"
            )
        sev = a.get("severity")
        if sev is not None and normalize_severity(sev) is None:
            raise BifrostError(
                f"finding {i}: invalid severity '{sev}'; use {sorted(SEVERITIES)}",
                code="SEVERITY_INVALID",
            )
    return [_with_severity(a) for a in findings]


def normalize_severity(value: object) -> str | None:
    """`BLOCKER`/`MAJOR`/`MINOR`; the Portuguese spellings map to them. None for anything else."""
    if not isinstance(value, str):
        return None
    value = _SEVERITY_ALIASES.get(value, value)
    return value if value in SEVERITIES else None


def _with_severity(a: dict[str, Any]) -> dict[str, Any]:
    """The finding with its `severity` (when it has one) in the English spelling."""
    severity = normalize_severity(a.get("severity"))
    return a if severity is None else {**a, "severity": severity}


def _read_findings(raw: str | None) -> list[dict[str, Any]]:
    """Findings stored in the database, with old severities read as the new ones."""
    return [_with_severity(a) for a in json.loads(raw or "[]")]


def _criticality(value: str) -> str:
    """`critical` or `normal`; rows written before the English rename say `critica`."""
    return _CRITICAL if value in (_CRITICAL, _LEGACY_CRITICAL) else value


def finding_severity(a: dict[str, Any]) -> str:
    """The `severity` field; without it, the `BLOCKER:`/`MAJOR:`/`MINOR:` problem prefix (the
    Portuguese ones count too); neither: MAJOR."""
    if (severity := normalize_severity(a.get("severity"))) is not None:
        return severity
    prefix = str(a.get("problem", "")).split(":", 1)[0].strip().upper()
    return normalize_severity(prefix) or "MAJOR"


def _update_base(repo: Path, base_branch: str) -> str | None:
    """`git fetch` of the base. Returns the error message, or None on success."""
    r = _git(repo, "fetch", "-q", "origin", base_branch, check=False)
    return (
        None if r.returncode == 0 else (r.stderr or r.stdout).strip() or "failure with no message"
    )


def _verify_merge(repo: Path, base_branch: str, head_sha: str, fetch: bool) -> None:
    """Fail closed: if the fetch was requested and failed, do not confirm the merge against a local
    ref that may be stale. Whoever wants the local ref asks for `fetch=False` on purpose."""
    if fetch and (error := _update_base(repo, base_branch)) is not None:
        raise BifrostError(
            f"could not update origin/{base_branch} ({error}); the merge cannot be "
            "verified against a possibly stale local ref",
            code="MERGE_NOT_VERIFIED",
        )
    ref = _base_ref(repo, base_branch)
    shown = ref.removeprefix("refs/remotes/").removeprefix("refs/heads/")
    if _git(repo, "merge-base", "--is-ancestor", head_sha, ref, check=False).returncode != 0:
        raise BifrostError(
            f"{head_sha[:8]} is not an ancestor of {shown}: the merge was not verified",
            code="MERGE_NOT_VERIFIED",
        )


def _check_verdict(
    r: sqlite3.Row,
    f: sqlite3.Row,
    repo: Path,
    verdict: str,
    notes: str,
    findings: list[dict[str, Any]] | None,
    user_ok: bool,
    fetch: bool,
) -> list[dict[str, Any]]:
    """Requirements of each verdict; returns the findings to store (empty if there are none)."""
    if verdict == "changes_requested":
        return _validate_findings(findings)
    if verdict == "approved":
        checked = _check_findings(findings or [])
        severe = [a for a in checked if finding_severity(a) in SEVERE]
        if severe:
            raise BifrostError(
                f"approved refused: {len(severe)} open BLOCKER/MAJOR finding(s); "
                "use changes_requested or lower the severity",
                code="APPROVED_WITH_SEVERE_FINDING",
            )
        return checked
    if verdict == "blocked" and not notes.strip():
        raise BifrostError("blocked requires `notes` with the reason", code="BLOCKED_WITHOUT_NOTES")
    if verdict == "merged":
        if _criticality(r["criticality"]) == _CRITICAL and not user_ok:
            raise BifrostError(
                "critical phase: the merge requires user_ok=true (the user's go-ahead)",
                code="CRITICAL_PHASE_WITHOUT_USER_OK",
            )
        _verify_merge(repo, f["base_branch"], r["head_sha"], fetch)
    return []


def submit_review(  # noqa: PLR0913 - the verdict's fields, keyword-only after `verdict`
    con: sqlite3.Connection,
    repo: Path,
    agent: str,
    review_id: int,
    verdict: str,
    *,
    notes: str = "",
    findings: list[dict[str, Any]] | None = None,
    user_ok: bool = False,
    fetch: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """Stores the verdict. `approved` tells the author the review passed and that only the owner's
    merge is missing (the phase holds the lane until then); after the merge the same reviewer
    stores `merged`. `merged` only holds if the phase's head is already an ancestor of ITS BASE
    branch (not of another integration branch), and a critical phase requires `user_ok`.
    `changes_requested` requires structured findings (file, line, problem, expected); `blocked`
    requires notes.

    git is checked outside the transaction, but the write only happens if the review is still
    exactly as it was validated: claimed by this reviewer, with the claim still valid and the same
    head_sha. If it changed (new request, another reviewer, expired claim), nothing is written."""
    now = _now(now)
    if verdict not in VERDICTS:
        raise BifrostError(
            f"invalid verdict '{verdict}'; use {sorted(VERDICTS)}", code="VERDICT_INVALID"
        )
    r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise BifrostError(f"review {review_id} does not exist", code="REVIEW_NOT_FOUND")
    # approved -> merged: the same reviewer closes the cycle after the owner's merge (expired claim)
    # the same goes for changes_requested when another path fixed it and merged without a new
    # request: git (ancestor of BASE) and the critical phases' `user_ok` are still checked in
    # _check_verdict
    promotes = (
        verdict == "merged"
        and r["verdict"] in ("approved", "changes_requested")
        and r["claimed_by"] == agent
    )
    if not promotes and (
        r["status"] != "CLAIMED" or r["claimed_by"] != agent or r["verdict"] is not None
    ):
        raise BifrostError(
            f"review {review_id} is not claimed by {agent}", code="REVIEW_NOT_CLAIMED"
        )
    if not promotes and (r["claim_until"] or 0) < now:
        raise BifrostError(
            f"the claim on review {review_id} expired; claim it again to decide",
            code="CLAIM_EXPIRED",
        )
    f = _phase(con, r["phase_id"])
    checked_findings = _check_verdict(r, f, repo, verdict, notes, findings, user_ok, fetch)
    merged_at = None
    if verdict == "merged":
        merged_at = merge_date(con, repo, f, r["head_sha"])
    with transaction(con):
        condition = (
            "verdict IN ('approved','changes_requested')"
            if promotes
            else "status='CLAIMED' AND verdict IS NULL AND claim_until>=?"
        )
        args = (verdict, notes, json.dumps(checked_findings), review_id, agent, r["head_sha"])
        written = con.execute(
            f"""UPDATE reviews SET verdict=?, notes=?, findings=?, status='DONE', acked=0
                WHERE id=? AND claimed_by=? AND head_sha=? AND {condition}""",
            args if promotes else (*args, now),
        ).rowcount
        if written == 0:
            raise BifrostError(
                f"review {review_id} changed since it was validated (new request, another reviewer "
                "or expired claim); nothing was stored. Re-read with list_pending and claim again",
                code="REVIEW_CHANGED",
            )
        if verdict == "merged":
            set_merged(
                con, f["id"], r["head_sha"], via="submit_review", merged_at=merged_at,
                agent=agent, now=now,
            )  # fmt: skip
        if verdict in ("changes_requested", "blocked"):
            _returned_now(con, f["id"], now)
        _event(con, "review_decided", agent, f["id"], now, review=review_id, verdict=verdict)
    return {"review": review_id, "phase": f["id"], "verdict": verdict}


def return_for_conflict(
    con: sqlite3.Connection,
    phase_id: str,
    approved_review: int,
    files: list[str],
    now: float | None = None,
) -> int:
    """The approved phase no longer merges into its base: hands it back to its author with one
    finding per conflicting file (see `return_to_author`)."""
    base = _phase(con, phase_id)["base_branch"]
    expected = f"merge origin/{base} into the branch, resolve, commit and request review again"
    findings = [
        {"file": a, "line": 0, "problem": f"merge conflict with {base}", "expected": expected,
         "severity": "BLOCKER"}
        for a in (files or ["(merge)"])
    ]  # fmt: skip
    notes = f"the approved commit conflicts with {base}; nothing was merged"
    return return_to_author(
        con, phase_id, approved_review, findings, notes, reason="merge_conflict", now=now
    )


def return_to_author(
    con: sqlite3.Connection,
    phase_id: str,
    approved_review: int,
    findings: list[dict[str, Any]],
    notes: str,
    *,
    reason: str,
    now: float | None = None,
) -> int:
    """An approved phase bifrost could not merge goes back to its author as a `changes_requested`
    verdict from bifrost. The approved review stays as it was (history); the new one is what the
    author sees in the inbox. It does not count as a return against `max_rounds`."""
    now = _now(now)
    with transaction(con):
        r = con.execute("SELECT * FROM reviews WHERE id=?", (approved_review,)).fetchone()
        review_id = con.execute(
            """INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,
               changed_files, commits, stat, criticality, status, claimed_by, verdict, notes,
               findings, family, created_at)
               VALUES (?,?,?,?,?,?,?,?,?, 'DONE', ?, 'changes_requested', ?, ?, ?, ?)""",
            (phase_id, r["implemented_by"], r["head_sha"], r["summary"], r["tests"],
             r["changed_files"], r["commits"], r["stat"], r["criticality"], SYSTEM_REVIEWER,
             notes, json.dumps(findings), r["family"], now),
        ).lastrowid  # fmt: skip
        _returned_now(con, phase_id, now)
        _event(con, "review_decided", SYSTEM_REVIEWER, phase_id, now, review=review_id,
               verdict="changes_requested", reason=reason)  # fmt: skip
    return int(review_id or 0)


def _returned_now(con: sqlite3.Connection, phase_id: str, now: float) -> None:
    """A phase that goes back to its author: the author's claim counts from this verdict when it
    had run out before it (the review took long, or the merge came the next day). Without this
    `returned_expiry_minutes` would hand the phase to anybody the moment it was returned."""
    con.execute(
        "UPDATE phases SET lease_until=MAX(COALESCE(lease_until, 0), ?) WHERE id=?",
        (now, phase_id),
    )


REJECTABLE_STATUSES = frozenset({"APPROVED", "IN_REVIEW", "PR_OPEN", "BLOCKED"})


def _reject_payload(
    reason: str, notes: Sequence[Mapping[str, str]]
) -> tuple[list[dict[str, Any]], str, int]:
    clean = reason.strip()
    findings: list[dict[str, Any]] = []
    note_summaries: list[str] = []
    for note in notes:
        kind = str(note.get("kind", "note")).strip() or "note"
        title = str(note.get("title", "")).strip()
        body = str(note.get("body", "")).strip()
        if not title and not body:
            continue
        label = f"[{kind}] {title}" if title else f"[{kind}]"
        text = f"{label}: {body}" if body else label
        note_summaries.append(text)
        findings.append(
            {
                "file": "(owner-note)",
                "line": 0,
                "severity": "BLOCKER",
                "problem": text,
                "expected": clean or "Address this owner note before requesting review again",
            }
        )
    if clean:
        findings.append(
            {
                "file": "(owner-reject)",
                "line": 0,
                "severity": "BLOCKER",
                "problem": clean,
                "expected": "Address the owner's rejection feedback, commit and request review",
            }
        )
    if not findings:
        raise BifrostError(
            "reject needs a reason or at least one attached note on the phase",
            code="REJECT_REASON_REQUIRED",
        )
    parts: list[str] = []
    if clean:
        parts.append(clean)
    if note_summaries:
        parts.append("Owner notes: " + " | ".join(note_summaries))
    return findings, " — ".join(parts), len(note_summaries)


def reject_phase(
    con: sqlite3.Connection,
    phase_id: str,
    reason: str = "",
    *,
    notes: Sequence[Mapping[str, str]] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """Owner rejects a review/merge proposal and returns the phase to `CHANGES_REQUESTED` with
    the rejection reason and any attached Norn notes as structured BLOCKER findings."""
    now = _now(now)
    findings, verdict_notes, attached = _reject_payload(reason, notes)
    with transaction(con):
        f = _phase(con, phase_id)
        st = phase_status(con, phase_id, now)
        if st not in REJECTABLE_STATUSES:
            allowed = ", ".join(sorted(REJECTABLE_STATUSES))
            raise BifrostError(
                f"phase '{phase_id}' is {st}; only {allowed} can be rejected back to work",
                code="PHASE_STATUS_INVALID",
            )
        r = _last_review(con, phase_id)
        if r is None:
            raise BifrostError(
                f"phase '{phase_id}' has no review to reject", code="REVIEW_NOT_FOUND"
            )
        if r["verdict"] is None:
            review_id = int(r["id"])
            con.execute(
                "UPDATE reviews SET status='DONE', claimed_by=?, verdict='changes_requested',"
                " notes=?, findings=?, acked=0 WHERE id=?",
                (OWNER, verdict_notes, json.dumps(findings), review_id),
            )
        else:
            review_id = int(
                con.execute(
                    """INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,
                       changed_files, commits, stat, criticality, status, claimed_by, verdict,
                       notes, findings, family, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?, 'DONE', ?, 'changes_requested', ?, ?, ?, ?)""",
                    (
                        phase_id, r["implemented_by"], r["head_sha"], r["summary"], r["tests"],
                        r["changed_files"], r["commits"], r["stat"], r["criticality"], OWNER,
                        verdict_notes, json.dumps(findings), r["family"], now,
                    ),
                ).lastrowid
                or 0
            )
        if _get(f, "pr_url"):
            con.execute("UPDATE phases SET pr_url=NULL WHERE id=?", (phase_id,))
        _returned_now(con, phase_id, now)
        _event(
            con, "review_decided", OWNER, phase_id, now,
            review=review_id, verdict="changes_requested", reason="owner_rejected",
        )  # fmt: skip
    return {
        "phase": phase_id,
        "review": review_id,
        "verdict": "changes_requested",
        "status": "CHANGES_REQUESTED",
        "notes_attached": attached,
        "findings": len(findings),
    }


def inbox(
    con: sqlite3.Connection,
    agent: str,
    now: float | None = None,
    *,
    renew: bool = True,
    session: str | None = None,
) -> list[dict[str, Any]]:
    """Verdicts not yet read. Reading does not remove them: only `ack` does (the message does not
    vanish if the session drops midway). `renew=False` reads without touching the agent's claim
    (whoever waits from outside, like `bifrost wait`, must not keep another agent's phases
    alive)."""
    if renew:
        with transaction(con):
            _renew(con, agent, session, _now(now))
    lines = con.execute(
        "SELECT r.* FROM reviews r JOIN phases p ON p.id = r.phase_id"
        " WHERE COALESCE(p.claimed_by, r.implemented_by)=?"
        " AND r.verdict IS NOT NULL AND r.acked=0 ORDER BY r.id",
        (agent,),
    ).fetchall()
    return [
        {"review": r["id"], "phase": r["phase_id"], "verdict": r["verdict"], "notes": r["notes"],
         "findings": _read_findings(r["findings"])}
        for r in lines
    ]  # fmt: skip


def ack(con: sqlite3.Connection, agent: str, review_id: int) -> None:
    n = con.execute(
        "UPDATE reviews SET acked=1 WHERE id=? AND verdict IS NOT NULL AND ? ="
        " (SELECT COALESCE(p.claimed_by, reviews.implemented_by) FROM phases p"
        " WHERE p.id = reviews.phase_id)",
        (review_id, agent),
    ).rowcount
    if n == 0:
        raise BifrostError(
            f"there is no verdict on review {review_id} for {agent} to acknowledge",
            code="NO_VERDICT_TO_ACK",
        )


def _idle_minutes(con: sqlite3.Connection, repo: Path, f: sqlite3.Row, now: float) -> int:
    """Minutes since the phase last moved: its newest commit, or its start if that is later. The
    heartbeat keeps a claim alive whatever the agent does, so the commits are what says whether
    the work is going anywhere."""
    started = con.execute(
        "SELECT MAX(ts) FROM events WHERE kind='phase_started' AND ref=?", (f["id"],)
    ).fetchone()[0]
    r = _git(repo, "log", "-1", "--format=%ct", f"refs/heads/{f['branch']}", check=False)
    commit = float(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else 0.0
    last = max(started or 0.0, commit)
    return int((now - last) // 60) if last else 0


def status(
    con: sqlite3.Connection,
    now: float | None = None,
    *,
    repo: Path | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Overview for the user (`bifrost status`). With `repo`, a phase in progress also says how
    long it has gone without a commit (`idle_minutes`) and whether that reached
    `stalled_after_minutes` (`stalled`)."""
    now = _now(now)
    cfg = _cfg(config)
    phases: list[dict[str, Any]] = []
    asking = {
        r["phase_id"]
        for r in con.execute(
            "SELECT DISTINCT phase_id FROM requests WHERE kind='question' AND status='open'"
        )
    }
    for f in _phases(con):
        st = phase_status(con, f["id"], now, config=cfg)
        row: dict[str, Any] = {
            "id": f["id"], "status": st, "lane": f["lane"], "agent": f["claimed_by"],
            "branch": f["branch"],
        }  # fmt: skip
        if _get(f, "pr_url"):
            row["pr_url"] = f["pr_url"]
        waiting = f["id"] in asking and st in ACTIVE_STATUSES
        if st == "IN_PROGRESS" and repo is not None:
            row["idle_minutes"] = _idle_minutes(con, repo, f, now)
            # an agent waiting for the owner's answer is not stuck: the owner is
            row["stalled"] = not waiting and row["idle_minutes"] >= cfg.stalled_after_minutes
        if waiting:
            row["needs_answer"] = True
        row.update(_status_extras(con, repo, f, st, cfg))
        phases.append(row)
    alive = [f for f in phases if f["status"] != "DROPPED"]  # dropped phases leave the total
    return {
        "merged": f"{sum(1 for f in alive if f['status'] == 'MERGED')}/{len(alive)}",
        "phases": phases,
    }


def _status_extras(
    con: sqlite3.Connection, repo: Path | None, f: sqlite3.Row, st: str, cfg: Config
) -> dict[str, Any]:
    """What only some phases have to say in `status`: the plan's state when one is required, who
    reviews when it is a person, and the phase it stacks on (with `parent_moved` when the parent's
    branch has commits this one does not: merge it in)."""
    extras: dict[str, Any] = {}
    if (_get(f, "plan_review") or cfg.plan_review) and st in ACTIVE_STATUSES:
        extras["plan"] = plan_state(con, f["id"]) or "missing"
    if _get(f, "review_mode", "agent") != "agent":
        extras["review"] = f["review_mode"]
    impls = _phase_agents(f, "implementers")
    revs = _phase_agents(f, "reviewers")
    if impls:
        extras["implementers"] = impls
        if len(impls) > 1:
            extras["multi_agent"] = True
    if revs:
        extras["reviewers"] = revs
    parent = live_parent(con, f)
    if parent is not None:
        extras["stacked_on"] = parent["id"]
        if repo is not None and st in ACTIVE_STATUSES:
            behind = _git(
                repo, "merge-base", "--is-ancestor", f"refs/heads/{parent['branch']}",
                f"refs/heads/{f['branch']}", check=False,
            ).returncode  # fmt: skip
            extras["parent_moved"] = behind == 1  # 1 = not an ancestor; other codes = no such ref
    return extras


def blocking(
    con: sqlite3.Connection, now: float | None = None, *, config: Config | None = None
) -> dict[str, Any]:
    """Where the queue is held. `phases`: each phase other phases wait for, with those it holds
    and the minutes since it was first started (None: nobody started it), the one holding most
    first. `paths`: each `touches` pattern two or more phases still to be merged contend for (a
    PR_OPEN phase has released its files)."""
    now = _now(now)
    cfg = _cfg(config)
    board = _board(con, now, cfg)
    live = [f for f in board.phases if board.status[f["id"]] not in _DONE]
    held: dict[str, list[str]] = {}
    for f in live:
        for b in board.pending_blockers(f["id"]):
            held.setdefault(b, []).append(f["id"])
    by_id = {f["id"]: f for f in board.phases}
    started = {
        r["ref"]: r["ts"]
        for r in con.execute(
            "SELECT ref, MIN(ts) AS ts FROM events WHERE kind='phase_started' GROUP BY ref"
        )
    }
    phases: list[dict[str, Any]] = [
        {"phase": b, "status": board.status[b], "agent": by_id[b]["claimed_by"],
         "blocks": sorted(ids),
         "minutes": int((now - started[b]) // 60) if b in started else None}
        for b, ids in held.items()
    ]  # fmt: skip
    phases.sort(key=lambda x: (-len(x["blocks"]), x["phase"]))
    touches = {
        f["id"]: _contended(f["touches"], cfg.shared_paths)
        for f in live
        if board.status[f["id"]] != "PR_OPEN"
    }
    paths = [
        {"path": pattern, "phases": [i for i, t in touches.items() if _overlaps([pattern], t)]}
        for pattern in sorted({p for t in touches.values() for p in t})
    ]
    paths = [x for x in paths if len(x["phases"]) > 1]
    paths.sort(key=lambda x: (-len(x["phases"]), x["path"]))
    return {"phases": phases, "paths": paths}


def _clip_text(text: str, limit: int) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: max(1, limit - 1)].rstrip() + "…"


def _start_phase_context(
    con: sqlite3.Connection, repo: Path, f: sqlite3.Row, phase_id: str
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    prior, prior_total = _prior_reviews(con, phase_id)
    if prior:
        extra["prior_reviews"] = prior
        if prior_total > len(prior):
            extra["prior_rounds"] = prior_total
    lessons = _relevant_lessons(con, repo, f)
    if lessons:
        extra["relevant_lessons"] = lessons
    impls = _phase_agents(f, "implementers")
    revs = _phase_agents(f, "reviewers")
    if impls:
        extra["implementers"] = impls
        if len(impls) > 1:
            extra["multi_agent"] = True
    if revs:
        extra["reviewers"] = revs
    return extra


def _relevant_lessons(
    con: sqlite3.Connection, repo: Path, f: sqlite3.Row
) -> list[dict[str, Any]]:
    from bifrost import review_rag

    return review_rag.lessons_for_phase(
        con,
        str(f["id"]),
        str(f["title"] or ""),
        str(f["instructions"] or ""),
        json.loads(f["touches"] or "[]"),
        repo=repo,
    )


def _review_outcome(r: sqlite3.Row, *, compact: bool = False) -> dict[str, Any]:
    findings = _read_findings(r["findings"])
    if compact:
        return {
            "review": r["id"],
            "phase": r["phase_id"],
            "implemented_by": r["implemented_by"],
            "reviewer": r["claimed_by"],
            "status": r["status"],
            "verdict": r["verdict"],
            "notes": _clip_text(str(r["notes"] or ""), 140),
            "findings_count": len(findings),
            "acked": bool(r["acked"]),
            "created_at": r["created_at"],
        }
    return {
        "review": r["id"],
        "phase": r["phase_id"],
        "implemented_by": r["implemented_by"],
        "reviewer": r["claimed_by"],
        "status": r["status"],
        "verdict": r["verdict"],
        "summary": r["summary"] or "",
        "notes": r["notes"] or "",
        "findings": findings,
        "acked": bool(r["acked"]),
        "created_at": r["created_at"],
    }


def _prior_reviews(
    con: sqlite3.Connection,
    phase_id: str,
    *,
    exclude_review_id: int | None = None,
    max_rounds: int = 1,
    max_findings: int = 5,
) -> tuple[list[dict[str, Any]], int]:
    """Most recent decided, non-superseded review(s) of `phase_id` (bounded to avoid token bloat)
    plus the total count of decided rounds."""
    clauses = ["phase_id=?", "verdict IS NOT NULL", "verdict<>'superseded'"]
    args: list[Any] = [phase_id]
    if exclude_review_id is not None:
        clauses.append("id<>?")
        args.append(exclude_review_id)
    rows = con.execute(
        f"SELECT * FROM reviews WHERE {' AND '.join(clauses)} ORDER BY id", args
    ).fetchall()
    total = len(rows)
    kept = rows[-max_rounds:] if max_rounds > 0 else []
    items: list[dict[str, Any]] = []
    for r in kept:
        findings = _read_findings(r["findings"])
        entry: dict[str, Any] = {
            "review": r["id"],
            "implemented_by": r["implemented_by"],
            "reviewer": r["claimed_by"],
            "verdict": r["verdict"],
            "summary": _clip_text(str(r["summary"] or ""), 160),
            "notes": _clip_text(str(r["notes"] or ""), 240),
            "findings": findings[:max_findings],
        }
        if len(findings) > max_findings:
            entry["findings_truncated"] = len(findings) - max_findings
        items.append(entry)
    return items, total


def review_detail(con: sqlite3.Connection, review_id: int) -> dict[str, Any]:
    """Full details of one review by id (for on-demand expansion after compact/RAG reads)."""
    r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise BifrostError(f"review {review_id} does not exist", code="REVIEW_NOT_FOUND")
    return _review_outcome(r, compact=False)


def phase_reviews(
    con: sqlite3.Connection, phase_id: str, *, compact: bool = False
) -> list[dict[str, Any]]:
    """Review rounds of `phase_id` (oldest first). `compact=True` returns lightweight metadata
    without duplicating finding bodies on every historical round."""
    _phase(con, phase_id)
    rows = con.execute("SELECT * FROM reviews WHERE phase_id=? ORDER BY id", (phase_id,)).fetchall()
    return [_review_outcome(r, compact=compact) for r in rows]


def _agent_review_stats(
    authored: list[sqlite3.Row], reviewed: list[sqlite3.Row]
) -> dict[str, Any]:
    findings_count = {"BLOCKER": 0, "MAJOR": 0, "MINOR": 0}
    for r in authored:
        for finding in _read_findings(r["findings"]):
            sev = finding_severity(finding)
            findings_count[sev] = findings_count.get(sev, 0) + 1
    return {
        "authored": {
            "reviews": len(authored),
            "approved": sum(1 for r in authored if r["verdict"] == "approved"),
            "merged": sum(1 for r in authored if r["verdict"] == "merged"),
            "changes_requested": sum(1 for r in authored if r["verdict"] == "changes_requested"),
            "blocked": sum(1 for r in authored if r["verdict"] == "blocked"),
            "unacked": sum(1 for r in authored if not r["acked"]),
            "findings": findings_count,
        },
        "reviewed": {
            "reviews": len(reviewed),
            "approved": sum(1 for r in reviewed if r["verdict"] == "approved"),
            "merged": sum(1 for r in reviewed if r["verdict"] == "merged"),
            "changes_requested": sum(1 for r in reviewed if r["verdict"] == "changes_requested"),
            "blocked": sum(1 for r in reviewed if r["verdict"] == "blocked"),
        },
    }


def agent_reviews(
    con: sqlite3.Connection, agent: str, *, limit: int = 20, compact: bool = False
) -> dict[str, Any]:
    """Review outcomes involving `agent`: verdicts on phases it authored/holds and reviews it
    decided as reviewer, newest first. With `compact=True`, only unacked authored items include
    inline findings; older acked items stay lightweight."""
    authored_all = con.execute(
        "SELECT r.* FROM reviews r LEFT JOIN phases p ON p.id = r.phase_id"
        " WHERE (r.implemented_by=? OR p.claimed_by=?)"
        " AND r.verdict IS NOT NULL AND r.verdict<>'superseded'"
        " ORDER BY r.id DESC",
        (agent, agent),
    ).fetchall()
    reviewed_all = con.execute(
        "SELECT * FROM reviews WHERE claimed_by=?"
        " AND verdict IS NOT NULL AND verdict<>'superseded'"
        " ORDER BY id DESC",
        (agent,),
    ).fetchall()
    cap = max(1, limit)
    authored_items = [
        _review_outcome(r, compact=(compact and bool(r["acked"]))) for r in authored_all[:cap]
    ]
    reviewed_items = [_review_outcome(r, compact=compact) for r in reviewed_all[:cap]]
    return {
        "agent": agent,
        "stats": _agent_review_stats(authored_all, reviewed_all),
        "authored": authored_items,
        "reviewed": reviewed_items,
    }


def phase_card(
    con: sqlite3.Connection,
    phase_id: str,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """A phase's card (pure read): what was registered, the derived status, dependencies still
    open, the latest review in full and a compact index of all rounds (use `review_detail` or
    `review_rag.search` to expand older rounds on demand)."""
    now = _now(now)
    f = _phase(con, phase_id)
    compact_reviews = phase_reviews(con, phase_id, compact=True)
    last_row = _last_review(con, phase_id)
    impls = _phase_agents(f, "implementers")
    revs = _phase_agents(f, "reviewers")
    return {
        "id": f["id"], "plan": f["plan"], "phase": f["phase"], "title": f["title"],
        "instructions": f["instructions"], "branch": f["branch"], "base_branch": f["base_branch"],
        "lane": f["lane"], "touches": json.loads(f["touches"]), "priority": f["priority"],
        "critical": bool(f["critical"]), "agent": f["claimed_by"],
        "implementers": impls, "reviewers": revs, "multi_agent": len(impls) > 1,
        "status": phase_status(con, phase_id, now, config=config),
        "blocked_by": _pending_blockers(con, phase_id, now),
        "reviews": compact_reviews,
        "last_review": _review_outcome(last_row, compact=False) if last_row is not None else None,
    }  # fmt: skip


def grant_round(
    con: sqlite3.Connection, phase_id: str, n: int = 1, *, config: Config | None = None
) -> dict[str, Any]:
    """The owner allows `n` more returns on the phase (it went over the `max_rounds` limit)."""
    _phase(con, phase_id)
    con.execute("UPDATE phases SET extra_rounds = extra_rounds + ? WHERE id=?", (n, phase_id))
    f = _phase(con, phase_id)
    return {"phase": phase_id, "cap": _cfg(config).max_rounds + f["extra_rounds"]}


def abandon(
    con: sqlite3.Connection, phase_id: str, reason: str, now: float | None = None
) -> dict[str, Any]:
    """Takes the phase out of the plan for good (status DROPPED): no review and no merge needed.
    Allowed from OPEN, ABANDONED (expired claim), CHANGES_REQUESTED and BLOCKED. Refused if the
    phase is merged or already dropped, if someone is working on it (IN_PROGRESS, IN_REVIEW,
    APPROVED) or if a live phase still depends on it: the owner removes that dependency first."""
    now = _now(now)
    text = reason.strip()
    if not text:
        raise BifrostError(
            "abandon needs a reason: say why the phase leaves the plan",
            code="DROP_REASON_REQUIRED",
        )
    with transaction(con):
        f = _phase(con, phase_id)
        if f["merged_sha"]:
            raise BifrostError(
                f"phase '{phase_id}' is already merged: it cannot be dropped",
                code="PHASE_ALREADY_MERGED",
            )
        st = phase_status(con, phase_id, now)
        if st == "DROPPED":
            raise BifrostError(
                f"phase '{phase_id}' is already DROPPED", code="PHASE_ALREADY_DROPPED"
            )
        if st in ("IN_PROGRESS", "IN_REVIEW", "APPROVED"):
            raise BifrostError(
                f"phase '{phase_id}' is {st}: someone is working on it or the owner has not "
                "decided yet; drop it only after its review is decided and it is sent back",
                code="PHASE_IN_USE",
            )
        dependents = [
            r["to_id"]
            for r in con.execute(
                "SELECT to_id FROM edges WHERE from_id=? AND relation='blocks' ORDER BY to_id",
                (phase_id,),
            ).fetchall()
            if phase_status(con, r["to_id"], now) not in ("MERGED", "DROPPED")
        ]
        if dependents:
            raise BifrostError(
                f"phase '{phase_id}' is a dependency of {', '.join(dependents)} (not merged nor "
                "dropped): remove that dependency from the plan first",
                code="PHASE_HAS_DEPENDENTS",
            )
        con.execute(
            "UPDATE phases SET dropped_at=?, dropped_reason=? WHERE id=?", (now, text, phase_id)
        )
    return {"phase": phase_id, "status": "DROPPED", "reason": text}


_REASSIGNABLE = ("IN_PROGRESS", "ABANDONED", "CHANGES_REQUESTED", "BLOCKED")


def reassign(
    con: sqlite3.Connection, phase_id: str, agent: str, now: float | None = None
) -> dict[str, Any]:
    """The owner hands the phase's claim to another agent, keeping branch, worktree and commits.
    The holder's heartbeats renew the claim while its session is open, so without this the claim
    never expires. The same name is accepted when the session holding the claim has ended:
    otherwise a successor under that name could not take a BLOCKED phase. Refused while a review
    is open or approved (the verdict belongs to the author), and for a phase nobody started
    (OPEN: the agent just runs start_phase)."""
    now = _now(now)
    name = agent.strip()
    if not name:
        raise BifrostError("reassign needs the agent that takes the phase", code="AGENT_REQUIRED")
    with transaction(con):
        f = _phase(con, phase_id)
        st = phase_status(con, phase_id, now)
        if st not in _REASSIGNABLE:
            raise BifrostError(
                f"phase '{phase_id}' is {st}; only {', '.join(_REASSIGNABLE)} can be reassigned",
                code="PHASE_STATUS_INVALID",
            )
        held = f["claimed_session"]
        # the same name is a change only when the session that holds the claim has ended
        if f["claimed_by"] == name and (held is None or _is_open(con, held)):
            raise BifrostError(
                f"phase '{phase_id}' is already with {name}", code="PHASE_ALREADY_WITH_AGENT"
            )
        con.execute(
            "UPDATE phases SET claimed_by=?, claimed_session=NULL, lease_until=?, started=1"
            " WHERE id=?",
            (name, now + PHASE_LEASE_S, phase_id),
        )
        if st in ("CHANGES_REQUESTED", "BLOCKED") and (last := _last_review(con, phase_id)):
            # the previous holder may have read it: the new one has not
            con.execute("UPDATE reviews SET acked=0 WHERE id=?", (last["id"],))
        _event(con, "phase_reassigned", "owner", phase_id, now, previous=f["claimed_by"], to=name)
    return {
        "phase": phase_id,
        "from": f["claimed_by"],
        "to": name,
        "status": st,
        "branch": f["branch"],
        "worktree": f["worktree"],
    }


def stats(con: sqlite3.Connection) -> dict[str, Any]:
    """Numbers per agent (who implemented): phases, reviews, returns, findings by severity."""
    agents: dict[str, dict[str, Any]] = {}
    for r in con.execute("SELECT * FROM reviews ORDER BY id").fetchall():
        a = agents.setdefault(
            r["implemented_by"],
            {"reviews": 0, "approved": 0, "returned": 0, "blocked": 0, "phases": set(),
             "findings": {"BLOCKER": 0, "MAJOR": 0, "MINOR": 0}},
        )  # fmt: skip
        a["reviews"] += 1
        a["phases"].add(r["phase_id"])
        v = r["verdict"]
        a["approved"] += v in ("approved", "merged")
        a["returned"] += v == "changes_requested"
        a["blocked"] += v == "blocked"
        if v == "changes_requested":
            for finding in json.loads(r["findings"] or "[]"):
                a["findings"][finding_severity(finding)] += 1
    output: dict[str, Any] = {}
    for name, a in sorted(agents.items()):
        phases = len(a.pop("phases"))
        merged = con.execute(
            "SELECT COUNT(DISTINCT p.id) FROM phases p JOIN reviews r ON r.phase_id=p.id"
            " WHERE r.implemented_by=? AND p.merged_sha IS NOT NULL",
            (name,),
        ).fetchone()[0]
        by_phase = round(a["returned"] / phases, 2) if phases else 0.0
        output[name] = {**a, "phases": phases, "merged": merged, "returns_per_phase": by_phase}
    return output


# ── administration: merge already done, export and seed ─────────────────────────────────────────


def _heads(con: sqlite3.Connection, repo: Path, f: sqlite3.Row) -> set[str]:
    """What is known to be a head of the phase: every reviewed head and the branch's tip."""
    rows = con.execute("SELECT head_sha FROM reviews WHERE phase_id=?", (f["id"],))
    heads = {str(r["head_sha"]) for r in rows}
    for ref in (f"refs/heads/{f['branch']}", f"refs/remotes/origin/{f['branch']}"):
        heads.add(_git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip())
    return heads


def merge_date(con: sqlite3.Connection, repo: Path, f: sqlite3.Row, sha: str) -> float | None:
    """The date of the merge commit that brought `sha` into the phase's base, or None when git
    does not say. `sha` is that commit or the head it merged; the date of a head never counts.
    It only informs: nothing that goes wrong here may stop a merge from being recorded."""
    try:
        return _find_merge_date(con, repo, f, sha)
    except Exception as e:  # a push may already be out: the record matters, the date does not
        log(f"merge date of {f['id']} unknown: {type(e).__name__}: {e}")
        return None


def _find_merge_date(con: sqlite3.Connection, repo: Path, f: sqlite3.Row, sha: str) -> float | None:
    """What `merge_date` returns, when git and the database answer."""
    history = gitproof.read_history(repo, _base_ref(repo, f["base_branch"]))
    full = _git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False)
    wanted = full.stdout.strip()
    commits = history.commits
    by_sha = {c.sha: c for c in commits}
    line: set[str] = set()  # the base's own commits, following first parents from its tip
    tip = by_sha.get(commits[0].sha)
    while tip is not None:
        line.add(tip.sha)
        tip = by_sha.get(tip.parents[0]) if tip.parents else None
    merges = [c for c in commits if c.parents[1:2] == (wanted,)]
    if not merges and wanted in line and wanted not in _heads(con, repo, f):
        merges = [c for c in (by_sha[wanted],) if len(c.parents) > 1]  # `sha` is the merge
    # a reverted merge proves nothing, and one made on the base counts before one made inside
    # some branch
    standing = [c for c in merges if c.sha not in history.reverted]
    if not standing:
        return None
    return min(standing, key=lambda c: (c.sha not in line, c.date)).date


def note_merged(
    con: sqlite3.Connection,
    phase_id: str,
    sha: str,
    *,
    via: str,
    merged_at: float | None,
    agent: str | None = None,
    now: float | None = None,
) -> None:
    """The one `phase_merged` of a phase. `merged_at` None = the date is unknown. The caller
    holds the transaction that set `merged_sha`."""
    _event(con, "phase_merged", agent, phase_id, now, via=via, sha=sha, merged_at=merged_at)


def set_merged(
    con: sqlite3.Connection,
    phase_id: str,
    sha: str,
    *,
    via: str,
    merged_at: float | None,
    agent: str | None = None,
    now: float | None = None,
) -> None:
    """Stores `merged_sha`; the first time, also the event. The caller holds the transaction."""
    first = _phase(con, phase_id)["merged_sha"] is None
    con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, phase_id))
    left = con.execute("SELECT id FROM reviews WHERE phase_id=? AND verdict IS NULL", (phase_id,))
    _supersede(con, [int(r["id"]) for r in left])  # nothing is left to decide
    if first:
        note_merged(con, phase_id, sha, via=via, merged_at=merged_at, agent=agent, now=now)


def mark_merged(
    con: sqlite3.Connection,
    repo: Path,
    phase_id: str,
    sha: str,
    *,
    fetch: bool = True,
    verify: bool = True,
    via: str = "mark_merged",
) -> None:
    """Marks the phase as merged. By default (`verify=True`) the SHA only counts if it is an
    ancestor of the phase's base: the same test as `submit_review(merged)`. Pass `verify=False`
    for PR squash/rebase merges where the remote created a new commit SHA."""
    f = _phase(con, phase_id)
    if verify:
        _verify_merge(repo, f["base_branch"], sha, fetch)
    merged_at = None if f["merged_sha"] else merge_date(con, repo, f, sha)
    with transaction(con):
        set_merged(con, phase_id, sha, via=via, merged_at=merged_at)


_MARKABLE = ("OPEN", "ABANDONED", "CHANGES_REQUESTED", "BLOCKED", "APPROVED")


def mark_merged_by_owner(
    con: sqlite3.Connection, repo: Path, phase_id: str, sha: str, *, fetch: bool = True
) -> dict[str, Any]:
    """`bifrost mark-merged`: the owner records a phase whose work reached the base outside the
    flow (no claim, review or `bifrost merge`). The SHA must be an ancestor of the phase's base.
    Refused for a merged or dropped phase and while someone works on it (IN_PROGRESS,
    IN_REVIEW)."""
    if _phase(con, phase_id)["merged_sha"]:
        raise BifrostError(f"phase '{phase_id}' is already merged", code="PHASE_ALREADY_MERGED")
    st = phase_status(con, phase_id)
    if st not in _MARKABLE:
        raise BifrostError(
            f"phase '{phase_id}' is {st}; only {', '.join(_MARKABLE)} can be marked merged",
            code="PHASE_STATUS_INVALID",
        )
    mark_merged(con, repo, phase_id, sha.strip(), fetch=fetch)
    return {"phase": phase_id, "merged_sha": sha.strip()}


def export_jsonl(
    con: sqlite3.Connection, now: float | None = None, *, config: Config | None = None
) -> list[dict[str, Any]]:
    """One row per phase (JSON serializable) for human reading or a voluntary commit. Never read
    back: the database is the only source of truth."""
    now = _now(now)
    output: list[dict[str, Any]] = []
    for f in _phases(con):
        blocking_ids = [
            r["from_id"]
            for r in con.execute(
                "SELECT from_id FROM edges WHERE to_id=? ORDER BY from_id", (f["id"],)
            ).fetchall()
        ]
        reviews = [
            {"review": r["id"], "head_sha": r["head_sha"], "author": r["implemented_by"],
             "verdict": r["verdict"], "criticality": _criticality(r["criticality"])}
            for r in con.execute(
                "SELECT * FROM reviews WHERE phase_id=? ORDER BY id", (f["id"],)
            ).fetchall()
        ]  # fmt: skip
        output.append(
            {"id": f["id"], "title": f["title"],
             "status": phase_status(con, f["id"], now, config=config),
             "branch": f["branch"], "base_branch": f["base_branch"], "lane": f["lane"],
             "touches": json.loads(f["touches"]), "blocked_by": blocking_ids,
             "agent": f["claimed_by"], "merged_sha": f["merged_sha"], "reviews": reviews}
        )  # fmt: skip
    return output


_SEED_FIELDS = frozenset(
    {"id", "plan", "phase", "slug", "title", "instructions", "base_branch", "branch", "plan_path",
     "priority", "critical", "lane", "touches", "blocked_by", "merged_sha", "checks",
     "stack_on", "plan_review", "review", "implementers", "reviewers",
    }
)  # fmt: skip


def seed_phases(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The phases of a seed JSON document: the `phases` key (the old `fases` is accepted).
    Writing both is an error, like the other aliases."""
    if "phases" in document and "fases" in document:
        raise BifrostError("the seed has both 'phases' and 'fases': write only 'phases'")
    key = "phases" if "phases" in document else "fases"
    if key not in document:
        raise BifrostError("the seed has no 'phases' list")
    phases: list[dict[str, Any]] = document[key]
    return phases


def _seed_needs(f: dict[str, Any]) -> list[str]:
    """The phases that must exist before `f`: `blocked_by` and the one it stacks on."""
    return [*f.get("blocked_by", []), *([f["stack_on"]] if f.get("stack_on") else [])]


def seed(
    con: sqlite3.Connection, repo: Path, phases: list[dict[str, Any]], *, fetch: bool = True
) -> dict[str, Any]:
    """Registers a set of phases (in topological order, because the upsert requires the dependency
    to already exist) and marks as merged those carrying `merged_sha`, verifying in git.
    Idempotent."""
    by_id = {f["id"]: f for f in phases}
    for f in phases:
        extras = set(f) - _SEED_FIELDS
        if extras:
            raise BifrostError(f"phase '{f['id']}' has unknown field: {', '.join(sorted(extras))}")
        for b in _seed_needs(f):
            if b not in by_id:
                raise BifrostError(f"phase '{f['id']}' depends on '{b}', which is not in the seed")
    done: list[str] = []
    pending = list(phases)
    while pending:
        ready = [f for f in pending if all(b in done for b in _seed_needs(f))]
        if not ready:
            raise BifrostError(
                "cycle among the seed phases: " + ", ".join(f["id"] for f in pending)
            )
        for f in ready:
            data = {k: v for k, v in f.items() if k not in ("merged_sha", "id")}
            upsert_phase(con, f["id"], **data)
            done.append(f["id"])
        pending = [f for f in pending if f["id"] not in done]
    marked: list[str] = []
    for f in phases:
        if f.get("merged_sha"):
            mark_merged(con, repo, f["id"], f["merged_sha"], fetch=fetch, via="seed")
            marked.append(f["id"])
    return {"phases": len(phases), "merged_verified": marked}


# ── presence and events ───────────────────────────────────────────────────────────────────────


def _event(
    con: sqlite3.Connection,
    kind: str,
    agent: str | None = None,
    ref: str | None = None,
    now: float | None = None,
    **data: Any,
) -> None:
    """Records a fact for `bifrost watch` and for auditing. Never read back by the rules."""
    con.execute(
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (_now(now), kind, agent, ref, json.dumps(data, ensure_ascii=False)),
    )


def events_since(
    con: sqlite3.Connection, after_id: int = 0, limit: int = 100
) -> list[dict[str, Any]]:
    lines = con.execute(
        "SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after_id, limit)
    ).fetchall()
    return [
        {"id": r["id"], "ts": r["ts"], "kind": r["kind"], "agent": r["agent"], "ref": r["ref"],
         "data": json.loads(r["data"])}
        for r in lines
    ]  # fmt: skip


def agent_connect(
    con: sqlite3.Connection,
    agent: str,
    *,
    pid: int,
    cwd: str | None = None,
    client: str | None = None,
    family: str | None = None,
    run_token: str | None = None,
    now: float | None = None,
) -> str:
    """Opens an agent session (the MCP server calls this on startup) and returns its id."""
    now = _now(now)
    with transaction(con):
        return _insert_session(
            con, agent, pid=pid, cwd=cwd, client=client, family=family, run_token=run_token, now=now
        )


def _insert_session(
    con: sqlite3.Connection,
    agent: str,
    *,
    pid: int,
    cwd: str | None,
    client: str | None,
    family: str | None,
    run_token: str | None,
    now: float,
) -> str:
    """Inserts the session and its event. The caller must already hold the write lock."""
    session = uuid.uuid4().hex[:12]
    stat = _proc_stat(pid)
    family = _resolve_family(agent, client, family)
    con.execute(
        "INSERT INTO agents (session, agent, pid, pid_start, cwd, client, family, run_token,"
        " started_at, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (session, agent, pid, stat[1] if stat else None, cwd, client, family, run_token, now, now),
    )
    _event(con, "agent_connected", agent, session, now, pid=pid, client=client)
    return session


_FAMILY = re.compile(r"(?P<base>.+)-(?P<n>\d+)")

# `BIFROST_CLIENT` as `connect` writes it (and the client's own id) -> family of its models
_CLIENT_FAMILY = {"claude-code": "claude", "claude": "claude", "codex": "codex",
                  "gemini-cli": "gemini", "gemini": "gemini", "agy": "gemini"}  # fmt: skip
# `opencode` is left out on purpose: it runs the models of several providers


def _resolve_family(agent: str, client: str | None, declared: str | None = None) -> str | None:
    """Declared (`BIFROST_FAMILY`), else the client's, else the name's numeric suffix."""
    if declared and declared.strip():
        return declared.strip().lower()
    if known := _CLIENT_FAMILY.get(client or ""):
        return known
    base = agent_family(agent)
    return base.lower() if base else None


def _family_of(con: sqlite3.Connection, agent: str, session: str | None = None) -> str | None:
    """The family of `agent`: what its session recorded (by id, else the newest of the name, an
    open one first), else what its name says."""
    where, key = ("session", session) if session else ("agent", agent)
    row = con.execute(
        f"SELECT client, family FROM agents WHERE {where}=?"
        " ORDER BY ended_at IS NOT NULL, started_at DESC LIMIT 1",
        (key,),
    ).fetchone()
    if row is None:
        return _resolve_family(agent, None)
    return row["family"] or _resolve_family(agent, row["client"])


def agent_family(value: str) -> str | None:
    """`claude-1` -> `claude`: the family that gets numbered sessions. A value with no numeric
    suffix (`doctor`) is not a family: it is used exactly as it is."""
    matched = _FAMILY.fullmatch(value)
    return matched["base"] if matched else None


def _in_slot(agent: str, base: str) -> bool:
    """True when `agent` is `base-<digits>`, a number of this family."""
    return re.fullmatch(re.escape(base) + r"-\d+", agent) is not None


def agent_connect_slot(
    con: sqlite3.Connection,
    base: str,
    *,
    pid: int,
    cwd: str | None = None,
    client: str | None = None,
    family: str | None = None,
    run_token: str | None = None,
    now: float | None = None,
) -> tuple[str, str]:
    """Opens a session in the family `base` under the lowest free number (`base-1`, `base-2`...)
    and returns `(name, session id)`. Sessions of the family that were lost (no heartbeat, dead
    process) are closed first, so their number is free at once. The whole decision happens under
    the write lock: two concurrent connections never get the same name."""
    now = _now(now)
    with transaction(con):
        name = _free_name(base, _busy_names(con, base, now))
        session = _insert_session(
            con, name, pid=pid, cwd=cwd, client=client, family=family, run_token=run_token, now=now
        )
    return name, session


def _busy_names(con: sqlite3.Connection, base: str, now: float) -> set[str]:
    """Names of the family held by a session still there; the lost ones are closed on the way.
    The caller must hold the write lock."""
    busy: set[str] = set()
    for r in con.execute("SELECT * FROM agents WHERE ended_at IS NULL").fetchall():
        if not _in_slot(r["agent"], base):
            continue
        if _lost(r, now, SESSION_EXPIRED_S, verify_pid=True):
            _close_lost(con, r, now)
        else:
            busy.add(r["agent"])
    return busy


def _free_name(base: str, busy: set[str]) -> str:
    n = 1
    while f"{base}-{n}" in busy:
        n += 1
    return f"{base}-{n}"


# The claim is still its session's. A server started before `claimed_session` existed takes a phase
# over without writing it, and the row then names the session of the previous holder.
_HOLDER = (
    " claimed_by=(SELECT h.agent FROM agents AS h WHERE h.session=phases.claimed_session)"
)


def agent_wake(
    con: sqlite3.Connection,
    agent: str,
    session: str,
    *,
    pid: int,
    cwd: str | None = None,
    client: str | None = None,
    now: float | None = None,
) -> tuple[str, str]:
    """`(name, session id)` for a live process that holds `session`. While that session is open,
    the same pair. Once closed (it went silent), it is never reopened: a new session is opened,
    under the same name when nobody took it, and the unexpired claims of the old one move to it."""
    if _is_open(con, session):
        return agent, session
    now = _now(now)
    with transaction(con):
        base = agent_family(agent)
        name = agent
        if base is not None and agent in (busy := _busy_names(con, base, now)):
            name = _free_name(base, busy)
        old = con.execute(
            "SELECT family, run_token FROM agents WHERE session=?", (session,)
        ).fetchone()
        new = _insert_session(
            con, name, pid=pid, cwd=cwd, client=client,
            family=old["family"] if old else None,
            run_token=old["run_token"] if old else None, now=now,
        )  # fmt: skip
        con.execute(
            "UPDATE phases SET claimed_session=?, claimed_by=? WHERE claimed_session=?"
            " AND started=1 AND merged_sha IS NULL AND lease_until>=? AND" + _HOLDER,
            (new, name, session, now),
        )
    return name, new


def _is_open(con: sqlite3.Connection, session: str) -> bool:
    row = con.execute("SELECT 1 FROM agents WHERE session=? AND ended_at IS NULL", (session,))
    return row.fetchone() is not None


def agent_heartbeat(con: sqlite3.Connection, session: str, now: float | None = None) -> None:
    """Session heartbeat. While the agent's MCP server keeps beating, the phases it claimed stay
    its own: someone who spends more than 30 min implementing, without calling any tool, cannot be
    taken as gone. A closed session renews nothing, and no expired claim comes back."""
    now = _now(now)
    with transaction(con):
        if not _is_open(con, session):
            return
        con.execute("UPDATE agents SET last_seen=? WHERE session=?", (now, session))
        con.execute(
            "UPDATE phases SET lease_until=? WHERE claimed_session=? AND started=1"
            " AND merged_sha IS NULL AND lease_until>=? AND" + _HOLDER,
            (now + PHASE_LEASE_S, session, now),
        )


def agent_touch(con: sqlite3.Connection, session: str, now: float | None = None) -> None:
    """Every tool call also counts as a sign of life from the session."""
    con.execute(
        "UPDATE agents SET last_seen=? WHERE session=? AND ended_at IS NULL", (_now(now), session)
    )


def _expire_claims(con: sqlite3.Connection, session: str, now: float) -> None:
    """The session is gone for good: its phases in progress become ABANDONED at once. Phases in
    review, sent back or approved do not depend on the lease. The caller holds the write lock."""
    held = con.execute(
        "SELECT id FROM phases WHERE claimed_session=? AND lease_until>=? AND" + _HOLDER,
        (session, now),
    ).fetchall()
    for r in held:
        if phase_status(con, r["id"], now) == "IN_PROGRESS":
            con.execute("UPDATE phases SET lease_until=? WHERE id=?", (now - 1, r["id"]))


def agent_disconnect(con: sqlite3.Connection, session: str, now: float | None = None) -> None:
    now = _now(now)
    with transaction(con):
        r = con.execute("SELECT agent, ended_at FROM agents WHERE session=?", (session,)).fetchone()
        if r is None:
            return
        if r["ended_at"] is None:
            con.execute("UPDATE agents SET ended_at=? WHERE session=?", (now, session))
            _event(con, "agent_disconnected", r["agent"], session, now)
        _expire_claims(con, session, now)  # also of a session already closed for silence


def _proc_stat(pid: int) -> tuple[str, str] | None:
    """(state, start time) of the process, or None where there is no readable `/proc`."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        fields = stat.rsplit(")", 1)[1].split()  # the command name may hold spaces
        return fields[0], fields[19]
    except OSError, IndexError:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _dead(r: sqlite3.Row) -> bool:
    """The process is gone: no such pid, a zombie, or the pid now belongs to another process.
    Without `/proc` a reused pid cannot be told apart."""
    if not _pid_alive(r["pid"]):
        return True
    stat = _proc_stat(r["pid"])
    if stat is None:
        return False
    return stat[0] in ("Z", "X") or bool(r["pid_start"] and r["pid_start"] != stat[1])


def reap_dead(con: sqlite3.Connection, now: float | None = None) -> None:
    """Closes the sessions whose process died and frees their phases, also those of a session
    already closed for silence. Takes the write lock only when there is something to do."""
    now = _now(now)
    rows = con.execute(
        "SELECT * FROM agents WHERE ended_at IS NULL OR session IN (SELECT claimed_session"
        " FROM phases WHERE claimed_session IS NOT NULL AND merged_sha IS NULL"
        " AND lease_until>=? AND" + _HOLDER + ")",
        (now,),
    ).fetchall()
    for r in rows:
        if not _dead(r):
            continue
        with transaction(con):
            if r["ended_at"] is None:
                _close_lost(con, r, now)
            else:
                _expire_claims(con, r["session"], now)


def _lost(r: sqlite3.Row, now: float, expired_s: float, verify_pid: bool) -> bool:
    """No heartbeat for `expired_s`, or the process is gone."""
    return r["last_seen"] < now - expired_s or (verify_pid and _dead(r))


def _close_lost(
    con: sqlite3.Connection, r: sqlite3.Row, now: float, *, verify_pid: bool = True
) -> None:
    """Closes a lost session as of its last sign of life; if its process died, frees its phases
    too (a silent live one keeps its lease). The caller must hold the write lock."""
    closed = con.execute(
        "UPDATE agents SET ended_at=? WHERE session=? AND ended_at IS NULL",
        (r["last_seen"], r["session"]),
    ).rowcount
    if closed:
        _event(con, "agent_lost", r["agent"], r["session"], now, pid=r["pid"])
    if verify_pid and _dead(r):
        _expire_claims(con, r["session"], now)


def agents_online(
    con: sqlite3.Connection,
    now: float | None = None,
    expired_s: float = SESSION_EXPIRED_S,
    verify_pid: bool = True,
) -> list[dict[str, Any]]:
    """Agents connected right now. A session with no heartbeat for `expired_s`, or whose process
    died, is closed right here and becomes the `agent_lost` event (the server went down without
    saying goodbye)."""
    now = _now(now)
    online: list[dict[str, Any]] = []
    open_rows = con.execute(
        "SELECT * FROM agents WHERE ended_at IS NULL ORDER BY started_at"
    ).fetchall()
    for r in open_rows:
        if _lost(r, now, expired_s, verify_pid):
            with transaction(con):
                _close_lost(con, r, now, verify_pid=verify_pid)
            continue
        online.append(
            {"agent": r["agent"], "session": r["session"], "pid": r["pid"], "cwd": r["cwd"],
             "client": r["client"], "connected_for_s": int(now - r["started_at"]),
             "last_seen_ago_s": int(now - r["last_seen"])}
        )  # fmt: skip
    return online
