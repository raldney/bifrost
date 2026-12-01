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
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bifrost.config import DEFAULT_TESTS_GLOB, FILES_PLACEHOLDER, Config, ReviewGate
from bifrost.errors import BifrostError
from bifrost.globs import matches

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
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_phase ON reviews(phase_id, id);
CREATE INDEX IF NOT EXISTS idx_reviews_inbox ON reviews(implemented_by, acked)
    WHERE verdict IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(to_id);
CREATE TABLE IF NOT EXISTS agents (
    session TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    pid INTEGER NOT NULL,
    cwd TEXT, client TEXT,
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


# New columns in existing databases (`CREATE TABLE IF NOT EXISTS` does not add them).
_ADDED_COLUMNS = (
    ("phases", "extra_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("phases", "dropped_at", "REAL"),
    ("phases", "dropped_reason", "TEXT"),
    ("phases", "checks", "TEXT NOT NULL DEFAULT '[]'"),
    ("phases", "slot", "INTEGER"),
    ("phases", "stack_on", "TEXT"),
    ("phases", "plan_review", "INTEGER NOT NULL DEFAULT 0"),
    ("phases", "review_mode", "TEXT NOT NULL DEFAULT 'agent'"),
    ("reviews", "evidence", "TEXT"),
    ("requests", "acked", "INTEGER NOT NULL DEFAULT 0"),
)


def _migrate(con: sqlite3.Connection) -> None:
    present: dict[str, set[str]] = {}
    for table, column, definition in _ADDED_COLUMNS:
        if table not in present:
            present[table] = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in present[table]:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    _drop_legacy_indexes(con)
    _index_one_open(con)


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


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if check and r.returncode != 0:
        raise BifrostError(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _base_ref(cwd: Path, base_branch: str) -> str:
    for ref in (f"origin/{base_branch}", base_branch):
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
) -> None:
    """Registers or updates a phase and its dependencies (`blocked_by`). The state (started,
    merged, claim) is never touched by an upsert. Cycles are refused. `checks` are the phase's
    own commands, run by `request_review` like `[review_gate].verify`. `stack_on` names the one
    dependency this phase may start from once it is APPROVED, before its merge; `plan_review`
    asks for an approved plan before any code review; `review` says who reviews the code."""
    blocked_by = list(dict.fromkeys([*blocked_by, *([stack_on] if stack_on else [])]))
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
                                   critical, lane, touches, branch, base_branch, checks, stack_on,
                                   plan_review, review_mode)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET plan=excluded.plan, phase=excluded.phase,
                 slug=excluded.slug, title=excluded.title, instructions=excluded.instructions,
                 plan_path=excluded.plan_path, priority=excluded.priority,
                 critical=excluded.critical, lane=excluded.lane, touches=excluded.touches,
                 branch=excluded.branch, base_branch=excluded.base_branch,
                 checks=excluded.checks, stack_on=excluded.stack_on,
                 plan_review=excluded.plan_review, review_mode=excluded.review_mode""",
            (id, plan, phase, slug, title, instructions, plan_path, priority, int(critical), lane,
             json.dumps(sorted(touches)), branch, base_branch, json.dumps(list(checks)),
             stack_on, int(plan_review), review),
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
    merge; holds the lane and the files), BLOCKED, ABANDONED (expired claim), MERGED or DROPPED
    (taken out of the plan for good by `abandon`; checked after MERGED and before the reviews).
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
    parent = _get(_phase(con, phase_id), "stack_on")
    return [i for i in ids if phase_status(con, i, now) not in _satisfied(i == parent)]


def _get(row: sqlite3.Row, column: str, default: Any = None) -> Any:
    """`row[column]`, or `default` in a database written before the column existed. For the pure
    reads the TUI makes on a read-only connection, which nothing migrates."""
    return row[column] if column in row.keys() else default  # noqa: SIM118 - a Row has no `in`


_DONE = ("MERGED", "DROPPED")


def _satisfied(stacked: bool) -> tuple[str, ...]:
    """The statuses of a dependency that let the dependent start: over, or, for the phase it
    stacks on, APPROVED (its branch is what the dependent grows from)."""
    return (*_DONE, "APPROVED") if stacked else _DONE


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


def _board(con: sqlite3.Connection, now: float, cfg: Config | None = None) -> _Board:
    phases = _phases(con)
    last = {
        r["phase_id"]: r
        for r in con.execute(
            "SELECT phase_id, verdict FROM reviews"
            " WHERE id IN (SELECT MAX(id) FROM reviews GROUP BY phase_id)"
        )
    }
    expiry_s = _cfg(cfg).returned_expiry_minutes * 60
    status = {f["id"]: _status_from(f, last.get(f["id"]), now, expiry_s) for f in phases}
    waits_on: dict[str, list[str]] = {}
    for r in con.execute("SELECT from_id, to_id FROM edges WHERE relation='blocks' ORDER BY rowid"):
        waits_on.setdefault(r["to_id"], []).append(r["from_id"])
    active = [f for f in phases if status[f["id"]] in ACTIVE_STATUSES]
    parent = {f["id"]: f["stack_on"] for f in phases if f["stack_on"]}
    return _Board(phases, status, waits_on, active, parent)


def _contended(touches: str, shared: tuple[str, ...]) -> list[str]:
    """The phase's `touches` minus the patterns `shared_paths` lets every phase use at once."""
    return [p for p in json.loads(touches) if not any(p == s or matches(p, s) for s in shared)]


def _conflict(board: _Board, phase: sqlite3.Row, shared: tuple[str, ...] = ()) -> str | None:
    """Lane or files already in use by an active phase (units in a lane do not run together)."""
    mine = _contended(phase["touches"], shared)
    for other in board.active:
        if other["id"] == phase["id"] or _stacked_pair(phase, other):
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
    return a["stack_on"] == b["id"] or b["stack_on"] == a["id"]


def _cfg(config: Config | None) -> Config:
    """The repository configuration; without it, the generic defaults."""
    return config or Config()


def _ineligible_reason(
    board: _Board, phase: sqlite3.Row, limit: int, shared: tuple[str, ...] = ()
) -> str | None:
    pending_blockers = board.pending_blockers(phase["id"])
    if pending_blockers:
        return "waits for " + ", ".join(pending_blockers)
    if (c := _conflict(board, phase, shared)) is not None:
        return c
    if len(board.active) >= limit:
        return f"limit of {limit} agents in parallel"
    return None


def _renew(con: sqlite3.Connection, agent: str, now: float) -> None:
    """Every call from the agent renews the claim on its phases that are still standing."""
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1 AND merged_sha IS NULL"
        " AND lease_until>=?",
        (now + PHASE_LEASE_S, agent, now),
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


def ready_work(
    con: sqlite3.Connection,
    agent: str,
    now: float | None = None,
    *,
    renew: bool = True,
    config: Config | None = None,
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
    if renew:
        _renew(con, agent, now)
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
    merged = sum(1 for f in board.phases if f["merged_sha"])
    return {
        "agent": agent,
        "queue": p1 + p2,
        "waiting": (waiting + deferred)[:10],
        "active": [f["id"] for f in board.active],
        "merged": f"{merged}/{len(board.phases)}",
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


def start_phase(
    con: sqlite3.Connection,
    repo: Path,
    agent: str,
    phase_id: str,
    *,
    now: float | None = None,
    fetch: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """Claims the phase and creates the worktree `<repo>/.claude/worktrees/<branch>` from its base
    (not from the repository's default branch). Returns the agent's isolation variables."""
    now = _now(now)
    cfg = _cfg(config)
    limit = cfg.max_agents
    with transaction(con):
        f = _phase(con, phase_id)
        st = phase_status(con, phase_id, now, config=cfg)
        if st not in ("OPEN", "ABANDONED"):
            raise BifrostError(
                f"phase '{phase_id}' is {st}; only OPEN or ABANDONED can be started",
                code="PHASE_STATUS_INVALID",
            )
        reason = _ineligible_reason(_board(con, now, cfg), f, limit, cfg.shared_paths)
        if reason is not None:
            code = "AGENT_LIMIT" if reason.startswith("limit of ") else "PHASE_BLOCKED"
            raise BifrostError(f"phase '{phase_id}' is not unblocked: {reason}", code=code)
        previous = (f["started"], f["claimed_by"], f["lease_until"], f["worktree"], f["slot"])
        stacked = _stack_branch(con, f)
        handover = _handover(con, f, agent)
        slot = _free_slot(con, f)
        con.execute(
            "UPDATE phases SET started=1, claimed_by=?, lease_until=?, slot=? WHERE id=?",
            (agent, now + PHASE_LEASE_S, slot, phase_id),
        )
    try:
        destination, reused, warning = _prepare_worktree(repo, f, fetch, stacked)
    except BaseException:
        # git failed after the claim was stored: put the phase back as it was, so the lane and the
        # agent slot are not stuck until the claim expires
        con.execute(
            "UPDATE phases SET started=?, claimed_by=?, lease_until=?, worktree=?, slot=?"
            " WHERE id=? AND claimed_by=?",
            (*previous, phase_id, agent),
        )
        raise
    con.execute("UPDATE phases SET worktree=? WHERE id=?", (str(destination), phase_id))
    _event(con, "phase_started", agent, phase_id, now, branch=f["branch"])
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
    if stacked is not None:
        output["stacked_on"] = {"phase": f["stack_on"], "branch": stacked}
    if handover is not None:
        output["handover"] = handover
    if warning:
        output["warning"] = warning
    return output


def _free_slot(con: sqlite3.Connection, f: sqlite3.Row) -> int:
    """The lowest number (from 1) no other running phase holds: what `{slot}` in `[phase_env]`
    becomes, so each worktree gets its own port or database name. A phase keeps its number while
    nobody else took it."""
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


def _stack_branch(con: sqlite3.Connection, f: sqlite3.Row) -> str | None:
    """The branch the stacked phase `f` grows from and is compared against: its parent's, while
    the parent is not merged. After that the base holds the parent's commits and the phase is
    like any other."""
    if not f["stack_on"]:
        return None
    parent = _phase(con, f["stack_on"])
    over = parent["merged_sha"] or parent["dropped_at"] is not None
    return None if over else str(parent["branch"])


def _stack_ref(cwd: Path, branch: str) -> str:
    """The parent's branch as git knows it here: the local one (the freshest: its worktree lives
    in this repository), else the remote's."""
    for ref in (f"refs/heads/{branch}", f"origin/{branch}"):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    raise BifrostError(
        f"branch '{branch}' of the phase this one stacks on does not exist here",
        code="STACK_PARENT_MISSING",
    )


def _prepare_worktree(
    repo: Path, f: sqlite3.Row, fetch: bool, stacked: str | None = None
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
    destination = repo / ".claude" / "worktrees" / _worktree_name(f["branch"])
    reused = destination.exists()
    if not reused:
        ref = _stack_ref(repo, stacked) if stacked else _base_ref(repo, f["base_branch"])
        exists = _git(repo, "rev-parse", "--verify", "--quiet", f["branch"], check=False)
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


def _run_gate(cwd: Path, files: list[str], gate: ReviewGate) -> None:
    """Runs `[review_gate]` over the changed files with the configured extensions that still exist
    and live under `gate.cwd`. Refuses listing each failed command and the tail of its output."""
    base = (cwd / gate.cwd).resolve()
    targets: list[str] = []
    for a in files:
        p = (cwd / a).resolve()
        if p.suffix in gate.extensions and p.is_file() and p.is_relative_to(base):
            targets.append(p.relative_to(base).as_posix())
    if not targets:
        return
    failures: list[str] = []
    for template in gate.commands:
        parts = shlex.split(template)
        cmd = [x for p in parts for x in (targets if p == FILES_PLACEHOLDER else [p])]
        shown = " ".join(shlex.quote(x) for x in cmd)
        try:
            r = subprocess.run(
                cmd, cwd=base, capture_output=True, text=True, timeout=gate.timeout_s, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            failures.append(f"$ {shown}\n{type(e).__name__}: {e}")
            continue
        if r.returncode != 0:
            output = "\n".join((r.stdout + r.stderr).strip().splitlines()[-40:])
            failures.append(
                f"$ {shown}  (exit {r.returncode}, cwd {gate.cwd.as_posix()})\n{output}"
            )
    if failures:
        raise BifrostError(
            "review_gate failed on the files changed by the phase; fix and commit before asking "
            "for review:\n" + "\n\n".join(failures),
            code="REVIEW_GATE_FAILED",
        )


def _check_size(cwd: Path, ref: str, files: list[str], cfg: Config) -> None:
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
    for row in _git(cwd, "diff", "--numstat", f"{ref}...HEAD").stdout.splitlines():
        added, removed, *_ = row.split("\t")
        lines += sum(int(n) for n in (added, removed) if n.isdigit())  # "-" marks a binary file
    if lines > cfg.max_changed_lines:
        raise BifrostError(
            f"{lines} changed lines, the limit is {cfg.max_changed_lines} "
            "(max_changed_lines): split the phase into smaller ones",
            code="REVIEW_TOO_LARGE",
        )


def _run_checks(
    base: Path, commands: list[str], timeout_s: int, extra_env: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """Runs each command as it is and returns what was seen: command, exit code, seconds and the
    tail of the output. Refuses if any fails. `extra_env` goes on top of this process's
    environment: the phase's own variables, so the suite uses the same ports and database names
    the agent was given, not the server's."""
    env = {**os.environ, **(extra_env or {})}
    seen: list[dict[str, Any]] = []
    failures: list[str] = []
    for command in commands:
        started = time.monotonic()
        try:
            r = subprocess.run(
                shlex.split(command), cwd=base, capture_output=True, text=True,
                timeout=timeout_s, check=False, env=env,
            )  # fmt: skip
            code, text = r.returncode, r.stdout + r.stderr
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            code, text = 127, f"{type(e).__name__}: {e}"
        tail = "\n".join(text.strip().splitlines()[-15:])
        seen.append(
            {"command": command, "exit_code": code,
             "seconds": round(time.monotonic() - started, 1), "tail": tail[-2000:]}
        )  # fmt: skip
        if code != 0:
            failures.append(f"$ {command}  (exit {code}, cwd {base})\n{tail}")
    if failures:
        raise BifrostError(
            "the phase's checks failed; fix and commit before asking for review:\n"
            + "\n\n".join(failures),
            code="REVIEW_GATE_FAILED",
        )
    return seen


def _evidence(cwd: Path, ref: str, f: sqlite3.Row, cfg: Config) -> dict[str, Any]:
    """What bifrost itself saw of this request, kept with the review: the checks it ran
    (`[review_gate].verify`, then the phase's own `checks`) and the test files the branch
    deleted. A deleted test makes the suite pass just like a fixed bug does, so the reviewer is
    told. Empty when there is nothing to say."""
    gate = cfg.review_gate
    commands = [*(gate.verify if gate else ()), *json.loads(f["checks"] or "[]")]
    evidence: dict[str, Any] = {}
    if commands:
        base = (cwd / gate.cwd).resolve() if gate else cwd
        agent = f["claimed_by"] or ""
        phase_env = cfg.phase_environment(agent, f["id"], f["slot"] or 0)
        evidence["checks"] = _run_checks(
            base, commands, gate.timeout_s if gate else 300,
            {"BIFROST_AGENT": agent, **phase_env},
        )  # fmt: skip
    removed = _removed_tests(cwd, ref, gate.tests_glob if gate else DEFAULT_TESTS_GLOB)
    if removed:
        evidence["removed_tests"] = removed
    return evidence


def _removed_tests(cwd: Path, ref: str, globs: Iterable[str]) -> list[str]:
    """The test files the branch took away: deleted, or renamed to a path that is no test. One
    moved or renamed to another test path is still there, so it is not listed."""
    globs = tuple(globs)

    def is_test(path: str) -> bool:
        return any(matches(path, g) for g in globs)

    fields = _git(
        cwd, "diff", "-M", "--diff-filter=DR", "--name-status", "-z", f"{ref}...HEAD"
    ).stdout.split("\0")
    removed: list[str] = []
    i = 0
    while i < len(fields) and fields[i]:
        renamed = fields[i].startswith("R")  # `R<score>`, then the old and the new path
        old = fields[i + 1]
        new = fields[i + 2] if renamed else None
        if is_test(old) and not (new and is_test(new)):
            removed.append(old)
        i += 3 if renamed else 2
    return removed


def _write_request(
    con: sqlite3.Connection, f: sqlite3.Row, agent: str, data: tuple[Any, ...], now: float
) -> int:
    """Inside the transaction: keeps 1 open review per phase and returns its id."""
    open_rows = con.execute(
        "SELECT id, status, claimed_by, claim_until FROM reviews"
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
    _supersede(con, [o["id"] for o in open_rows[:-1]])
    # asking again proves the author read the earlier verdicts of this phase: they leave the inbox
    con.execute(
        "UPDATE reviews SET acked=1 WHERE phase_id=? AND implemented_by=?"
        " AND verdict IS NOT NULL AND acked=0",
        (f["id"], agent),
    )
    if open_review is not None:
        con.execute(
            """UPDATE reviews SET head_sha=?, summary=?, tests=?, changed_files=?, commits=?,
               stat=?, criticality=?, evidence=?, status='PENDING', claimed_by=NULL,
               claim_until=NULL WHERE id=?""",
            (*data, open_review["id"]),
        )
        review_id = open_review["id"]
    else:
        review_id = con.execute(
            """INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,
               changed_files, commits, stat, criticality, evidence, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (f["id"], agent, *data, now),
        ).lastrowid
    return int(review_id or 0)


def _check_may_request(con: sqlite3.Connection, f: sqlite3.Row, agent: str, cfg: Config) -> None:
    """What the database alone says about a review request: the phase is alive, it is the
    agent's, its plan (when one is required) is approved and it has returns left."""
    if f["dropped_at"] is not None and not f["merged_sha"]:
        raise BifrostError(
            f"phase '{f['id']}' was dropped from the plan; it takes no more reviews",
            code="PHASE_DROPPED",
        )
    if f["claimed_by"] != agent:
        raise BifrostError(
            f"phase '{f['id']}' is reserved for {f['claimed_by']}, not for {agent}",
            code="PHASE_RESERVED_BY_OTHER_AGENT",
        )
    if (f["plan_review"] or cfg.plan_review) and plan_state(con, f["id"]) != "approved":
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


def request_review(
    con: sqlite3.Connection,
    cwd: Path,
    agent: str,
    summary: str,
    tests: str,
    *,
    now: float | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Opens (or replaces, in the same round) the review of the current branch's phase. Refuses:
    dirty tree, zero commits over the base, protected or integration branch, files outside
    `touches`."""
    now = _now(now)
    cfg = _cfg(config)
    if not summary.strip() or not tests.strip():
        raise BifrostError(
            "summary and tests are required (tests: commands run and their result)",
            code="REVIEW_DATA_REQUIRED",
        )
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    bases = {r["base_branch"] for r in _phases(con)}
    if branch in cfg.protected_branches or branch in bases:
        raise BifrostError(
            f"'{branch}' is a protected or integration branch; "
            "ask for a review of the phase's branch (pass `cwd` = the phase's worktree, "
            "the `worktree` returned by start_phase)",
            code="BRANCH_PROTECTED",
        )
    f = _phase_of_branch(con, branch)
    _check_may_request(con, f, agent, cfg)
    dirty = _git(cwd, "status", "--porcelain").stdout.strip()
    if dirty:
        raise BifrostError(
            "there are uncommitted files; commit to the branch before the review:\n" + dirty
        )
    # a stacked phase is compared against its parent's branch: the reviewer sees its own work only
    stacked = _stack_branch(con, f)
    ref = _stack_ref(cwd, stacked) if stacked else _base_ref(cwd, f["base_branch"])
    commits = int(_git(cwd, "rev-list", "--count", f"{ref}..HEAD").stdout.strip())
    if commits == 0:
        raise BifrostError(f"0 commits in {ref}..HEAD: nothing to review")
    output = _git(cwd, "diff", "--no-renames", "--name-only", "-z", f"{ref}...HEAD").stdout
    files = [
        a for a in output.split("\0") if a
    ]  # -z: no quoting and no splitting on spaces/accents
    _check_scope(f, files, cfg)
    _check_size(cwd, ref, files, cfg)
    if cfg.review_gate is not None:
        _run_gate(cwd, files, cfg.review_gate)
    evidence = _evidence(cwd, ref, f, cfg)
    critical = f["critical"] or any(cfg.is_critical(a) for a in files)
    stat = _git(cwd, "diff", "--shortstat", f"{ref}...HEAD").stdout.strip()
    head = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    data = (head, summary.strip(), tests.strip(), json.dumps(files), commits, stat,
             _CRITICAL if critical else "normal",
             json.dumps(evidence) if evidence else None)  # fmt: skip
    with transaction(con):
        review_id = _write_request(con, f, agent, data, now)
        _renew(con, agent, now)
        _event(con, "review_requested", agent, f["id"], now, review=review_id, commits=commits)
    result: dict[str, Any] = {
        "review": review_id, "phase": f["id"], "head_sha": head, "commits": commits,
        "files": files, "criticality": data[-2],
    }  # fmt: skip
    if evidence:
        result["evidence"] = evidence
    return result


def plan_state(con: sqlite3.Connection, phase_id: str) -> str | None:
    """`pending`, `approved` or `changes_requested`: the newest plan sent for the phase. None when
    there is none."""
    r = con.execute(
        "SELECT status FROM plans WHERE phase_id=? ORDER BY id DESC LIMIT 1", (phase_id,)
    ).fetchone()
    return None if r is None else str(r["status"])


def list_pending(con: sqlite3.Connection, now: float | None = None) -> list[dict[str, Any]]:
    """Reviews waiting for a reviewer (PENDING, or claimed with an expired claim). Summary only.
    `compare_with` names the branch `files` and `stat` were measured against, the one to diff the
    head with: the base, or the parent's branch for a phase stacked on one not merged yet (then
    `stacked_on` names the parent). Against the base, such a diff would show the parent's work.
    It is a name, not a ref: `request_review` resolved the base as `origin/<name>` first and the
    parent's branch as the local one first (`_base_ref`, `_stack_ref`)."""
    now = _now(now)
    lines = con.execute(
        """SELECT r.*, p.title, p.branch, p.base_branch FROM reviews r
           JOIN phases p ON p.id = r.phase_id
           WHERE r.verdict IS NULL AND (r.status='PENDING' OR r.claim_until < ?)
           ORDER BY r.id""",
        (now,),
    ).fetchall()
    phases = {f["id"]: f for f in _phases(con)}
    modes = {i: _get(f, "review_mode", "agent") for i, f in phases.items()}

    def comparison(phase_id: str, base: str) -> dict[str, str]:
        parent = phases.get(_get(phases[phase_id], "stack_on") or "")
        if parent is None or parent["merged_sha"] or parent["dropped_at"] is not None:
            return {"compare_with": base}
        return {"compare_with": parent["branch"], "stacked_on": parent["id"]}

    return [
        {"review": r["id"], "phase": r["phase_id"], "title": r["title"],
         "implemented_by": r["implemented_by"], "branch": r["branch"],
         "base_branch": r["base_branch"], "head_sha": r["head_sha"], "summary": r["summary"],
         "tests": r["tests"], "files": json.loads(r["changed_files"]), "stat": r["stat"],
         "criticality": _criticality(r["criticality"]),
         "evidence": json.loads(_get(r, "evidence") or "{}"),
         "reviewer": modes[r["phase_id"]], **comparison(r["phase_id"], r["base_branch"])}
        for r in lines
    ]  # fmt: skip


def claimable_reviews(
    con: sqlite3.Connection,
    agent: str | None = None,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> list[dict[str, Any]]:
    """`list_pending` minus what `claim_review` would refuse: what a wait for reviews wakes up
    for. A `review = "human"` phase is the owner's; with `agent`, its own phases and (under
    `review_other_family`) those of its family are left out too. Waking an agent for a review it
    cannot take only makes it try, be refused and wait again."""
    family = agent_family(agent) if agent and _cfg(config).review_other_family else None

    def may(r: dict[str, Any]) -> bool:
        if r["reviewer"] == "human":
            return agent == OWNER
        if agent is None:
            return True
        author = r["implemented_by"]
        return author != agent and (family is None or family != agent_family(author))

    return [r for r in list_pending(con, now) if may(r)]


def claim_review(
    con: sqlite3.Connection,
    agent: str,
    review_id: int,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> None:
    """Claims the review atomically; refuses when the reviewer is the author and, with
    `review_other_family`, when both are of the same agent family (the same model reviewing
    itself keeps the author's blind spots). A phase with `review = "human"` is claimed by the
    owner only (`bifrost claim --agent owner`, at a terminal)."""
    now = _now(now)
    with transaction(con):
        r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if r is None:
            raise BifrostError(f"review {review_id} does not exist", code="REVIEW_NOT_FOUND")
        if r["implemented_by"] == agent:
            raise BifrostError(
                "the reviewer cannot be the phase's author", code="REVIEWER_IS_AUTHOR"
            )
        if _phase(con, r["phase_id"])["review_mode"] == "human" and agent != OWNER:
            raise BifrostError(
                f"phase '{r['phase_id']}' is reviewed by a person (review = \"human\"): the owner "
                f"claims it with `bifrost claim {review_id} --agent {OWNER}`",
                code="REVIEW_HUMAN_ONLY",
            )
        family = agent_family(agent)
        if (
            _cfg(config).review_other_family
            and family is not None
            and family == agent_family(r["implemented_by"])
        ):
            raise BifrostError(
                f"{agent} and the author {r['implemented_by']} are both '{family}': this "
                "repository asks for a reviewer of another agent family (review_other_family)",
                code="REVIEWER_SAME_FAMILY",
            )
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
    if _git(repo, "merge-base", "--is-ancestor", head_sha, ref, check=False).returncode != 0:
        raise BifrostError(
            f"{head_sha[:8]} is not an ancestor of {ref}: the merge was not verified",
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
            con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (r["head_sha"], f["id"]))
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
               findings, created_at)
               VALUES (?,?,?,?,?,?,?,?,?, 'DONE', ?, 'changes_requested', ?, ?, ?)""",
            (phase_id, r["implemented_by"], r["head_sha"], r["summary"], r["tests"],
             r["changed_files"], r["commits"], r["stat"], r["criticality"], SYSTEM_REVIEWER,
             notes, json.dumps(findings), now),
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


def inbox(
    con: sqlite3.Connection, agent: str, now: float | None = None, *, renew: bool = True
) -> list[dict[str, Any]]:
    """Verdicts not yet read. Reading does not remove them: only `ack` does (the message does not
    vanish if the session drops midway). `renew=False` reads without touching the agent's claim
    (whoever waits from outside, like `bifrost wait`, must not keep another agent's phases
    alive)."""
    if renew:
        _renew(con, agent, _now(now))
    lines = con.execute(
        "SELECT * FROM reviews WHERE implemented_by=? AND verdict IS NOT NULL AND acked=0"
        " ORDER BY id",
        (agent,),
    ).fetchall()
    return [
        {"review": r["id"], "phase": r["phase_id"], "verdict": r["verdict"], "notes": r["notes"],
         "findings": _read_findings(r["findings"])}
        for r in lines
    ]  # fmt: skip


def ack(con: sqlite3.Connection, agent: str, review_id: int) -> None:
    n = con.execute(
        "UPDATE reviews SET acked=1 WHERE id=? AND implemented_by=? AND verdict IS NOT NULL",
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
    long it has gone without a commit (`idle_minutes`) and whether that is past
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
    if (f["plan_review"] or cfg.plan_review) and st in ACTIVE_STATUSES:
        extras["plan"] = plan_state(con, f["id"]) or "missing"
    if f["review_mode"] != "agent":
        extras["review"] = f["review_mode"]
    if f["stack_on"]:
        extras["stacked_on"] = f["stack_on"]
        parent = _stack_branch(con, f)
        if parent is not None and repo is not None and st in ACTIVE_STATUSES:
            behind = _git(
                repo, "merge-base", "--is-ancestor", f"refs/heads/{parent}",
                f"refs/heads/{f['branch']}", check=False,
            ).returncode  # fmt: skip
            extras["parent_moved"] = behind == 1  # 1 = not an ancestor; other codes = no such ref
    return extras


def blocking(
    con: sqlite3.Connection, now: float | None = None, *, config: Config | None = None
) -> dict[str, Any]:
    """Where the queue is held. `phases`: each phase other phases wait for, with those it holds
    and the minutes since it was first started (None: nobody started it), the one holding most
    first. `paths`: each `touches` pattern two or more live phases contend for."""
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
    wanted: dict[str, list[str]] = {}
    for f in live:
        for pattern in _contended(f["touches"], cfg.shared_paths):
            wanted.setdefault(pattern, [])
    for pattern, ids in wanted.items():
        ids += [
            f["id"]
            for f in live
            if _overlaps([pattern], _contended(f["touches"], cfg.shared_paths))
        ]
    paths = [{"path": k, "phases": v} for k, v in sorted(wanted.items()) if len(v) > 1]
    paths.sort(key=lambda x: (-len(x["phases"]), x["path"]))
    return {"phases": phases, "paths": paths}


def phase_card(
    con: sqlite3.Connection,
    phase_id: str,
    now: float | None = None,
    *,
    config: Config | None = None,
) -> dict[str, Any]:
    """A phase's card (pure read): what was registered, the derived status and the dependencies
    still open. A phase that does not exist is refused like in any other operation. `config` is
    the repository's: without it the status ignores `returned_expiry_minutes`."""
    now = _now(now)
    f = _phase(con, phase_id)
    return {
        "id": f["id"], "plan": f["plan"], "phase": f["phase"], "title": f["title"],
        "instructions": f["instructions"], "branch": f["branch"], "base_branch": f["base_branch"],
        "lane": f["lane"], "touches": json.loads(f["touches"]), "priority": f["priority"],
        "critical": bool(f["critical"]), "agent": f["claimed_by"],
        "status": phase_status(con, phase_id, now, config=config),
        "blocked_by": _pending_blockers(con, phase_id, now),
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
    never expires. Refused while a review is open or approved (the verdict belongs to the author),
    and for a phase nobody started (OPEN: the agent just runs start_phase)."""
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
        if f["claimed_by"] == name:
            raise BifrostError(
                f"phase '{phase_id}' is already with {name}", code="PHASE_ALREADY_WITH_AGENT"
            )
        con.execute(
            "UPDATE phases SET claimed_by=?, lease_until=?, started=1 WHERE id=?",
            (name, now + PHASE_LEASE_S, phase_id),
        )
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


def mark_merged(
    con: sqlite3.Connection, repo: Path, phase_id: str, sha: str, *, fetch: bool = True
) -> None:
    """Marks the phase as merged (phases that entered the base before bifrost existed). The SHA only
    counts if it is an ancestor of the phase's base: the same test as `submit_review(merged)`."""
    f = _phase(con, phase_id)
    _verify_merge(repo, f["base_branch"], sha, fetch)
    with transaction(con):
        con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, phase_id))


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
     "stack_on", "plan_review", "review",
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
            mark_merged(con, repo, f["id"], f["merged_sha"], fetch=fetch)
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
    now: float | None = None,
) -> str:
    """Opens an agent session (the MCP server calls this on startup) and returns its id."""
    now = _now(now)
    with transaction(con):
        return _insert_session(con, agent, pid=pid, cwd=cwd, client=client, now=now)


def _insert_session(
    con: sqlite3.Connection,
    agent: str,
    *,
    pid: int,
    cwd: str | None,
    client: str | None,
    now: float,
) -> str:
    """Inserts the session and its event. The caller must already hold the write lock."""
    session = uuid.uuid4().hex[:12]
    con.execute(
        "INSERT INTO agents (session, agent, pid, cwd, client, started_at, last_seen)"
        " VALUES (?,?,?,?,?,?,?)",
        (session, agent, pid, cwd, client, now, now),
    )
    _event(con, "agent_connected", agent, session, now, pid=pid, client=client)
    return session


_FAMILY = re.compile(r"(?P<base>.+)-(?P<n>\d+)")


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
    now: float | None = None,
) -> tuple[str, str]:
    """Opens a session in the family `base` under the lowest free number (`base-1`, `base-2`...)
    and returns `(name, session id)`. Sessions of the family that were lost (no heartbeat, dead
    process) are closed first, so their number is free at once. The whole decision happens under
    the write lock: two concurrent connections never get the same name."""
    now = _now(now)
    with transaction(con):
        busy: set[int] = set()
        for r in con.execute("SELECT * FROM agents WHERE ended_at IS NULL").fetchall():
            if not _in_slot(r["agent"], base):
                continue
            if _lost(r, now, SESSION_EXPIRED_S, verify_pid=True):
                _close_lost(con, r, now)
                continue
            busy.add(int(r["agent"].rsplit("-", 1)[1]))
        n = 1
        while n in busy:
            n += 1
        name = f"{base}-{n}"
        session = _insert_session(con, name, pid=pid, cwd=cwd, client=client, now=now)
    return name, session


def agent_heartbeat(con: sqlite3.Connection, session: str, now: float | None = None) -> None:
    """Session heartbeat. While the agent's MCP server keeps beating, the phases it claimed stay
    its own: someone who spends more than 30 min implementing, without calling any tool, cannot be
    taken as gone. If the session drops, the heartbeats stop and the claim expires."""
    now = _now(now)
    r = con.execute(
        "SELECT agent FROM agents WHERE session=? AND ended_at IS NULL", (session,)
    ).fetchone()
    if r is None:
        return
    con.execute("UPDATE agents SET last_seen=? WHERE session=?", (now, session))
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1 AND merged_sha IS NULL",
        (now + PHASE_LEASE_S, r["agent"]),
    )


def agent_touch(con: sqlite3.Connection, agent: str, now: float | None = None) -> None:
    """Every tool call also counts as a sign of life from the agent."""
    con.execute(
        "UPDATE agents SET last_seen=? WHERE agent=? AND ended_at IS NULL", (_now(now), agent)
    )


def agent_disconnect(con: sqlite3.Connection, session: str, now: float | None = None) -> None:
    now = _now(now)
    with transaction(con):
        r = con.execute(
            "SELECT agent FROM agents WHERE session=? AND ended_at IS NULL", (session,)
        ).fetchone()
        if r is None:
            return
        con.execute("UPDATE agents SET ended_at=? WHERE session=?", (now, session))
        _event(con, "agent_disconnected", r["agent"], session, now)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lost(r: sqlite3.Row, now: float, expired_s: float, verify_pid: bool) -> bool:
    """No heartbeat for `expired_s`, or the process is gone."""
    return r["last_seen"] < now - expired_s or (verify_pid and not _pid_alive(r["pid"]))


def _close_lost(con: sqlite3.Connection, r: sqlite3.Row, now: float) -> None:
    """Closes a lost session as of its last sign of life. The caller must hold the write lock."""
    con.execute(
        "UPDATE agents SET ended_at=? WHERE session=? AND ended_at IS NULL",
        (r["last_seen"], r["session"]),
    )
    _event(con, "agent_lost", r["agent"], r["session"], now, pid=r["pid"])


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
                _close_lost(con, r, now)
            continue
        online.append(
            {"agent": r["agent"], "session": r["session"], "pid": r["pid"], "cwd": r["cwd"],
             "client": r["client"], "connected_for_s": int(now - r["started_at"]),
             "last_seen_ago_s": int(now - r["last_seen"])}
        )  # fmt: skip
    return online
