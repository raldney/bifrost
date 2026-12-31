"""Read-only view of the bifrost projects on this machine. Shared by the TUI and the web panel.

Projects
  A project is a folder `<state_root>/<id>/` that holds `state.db` (one database per repository,
  see `core.state_path`). The default state root is `core.state_root()`. The folder name is
  the project id; its name is the id without the 8-hex hash suffix.
  The database does not store the repository path. `discover` recovers it from `phases.worktree`
  (`<repo>/.claude/worktrees/<branch>`), or else from `agents.cwd` (walking up to a folder with
  `.git`). A recovered path is used only if it exists; otherwise `repo` is None and git actions
  must stay disabled.

Registry (optional TOML; default `~/.config/bifrost/projects.toml`; a missing file is fine)

    [projects.sindipay-1a2b3c4d]        # the folder name: sets or overrides the repository path
    path = "/home/me/code/sindipay"

    [projects.extrator]                 # no folder yet: a project without a database
    path = "/home/me/code/extrator"

  `path` is required and must be a string; a path that does not exist is ignored (the recovered one
  is used instead). An entry without a database is shown as "not initialized" and nothing is ever
  created for it. An invalid file raises `BifrostError` with code `REGISTRY_INVALID`.

Reads
  Every read opens `file:<db>?mode=ro` (`open_read_only`). Nothing here calls `core.open_db`,
  creates a directory or a file, or writes a row. The core functions reused (`phase_status`,
  `list_pending`, `events_since`) are pure reads. A database that lacks a table or a column a read
  needs gives that read's empty result, never an error.
"""

import json
import re
import sqlite3
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, TypeIs

from bifrost import config as config_module
from bifrost import core, frontmatter, memory
from bifrost.errors import BifrostError

_HASH_SUFFIX = re.compile(r"-[0-9a-f]{8}$")
_WORKTREES = "/.claude/worktrees/"

_QUEUE_PHASE_COLUMNS = frozenset(
    {"id", "title", "priority", "lane", "branch", "claimed_by", "started", "merged_sha",
     "dropped_at", "lease_until"}
)  # fmt: skip
_REVIEW_COLUMNS = frozenset({"id", "phase_id", "verdict"})
_PENDING_PHASE_COLUMNS = frozenset(
    {"id", "title", "branch", "base_branch", "merged_sha", "dropped_at"}
)
_PENDING_REVIEW_COLUMNS = frozenset(
    {"id", "phase_id", "verdict", "status", "claim_until", "implemented_by", "head_sha",
     "summary", "tests", "changed_files", "stat", "criticality"}
)  # fmt: skip
_AGENT_COLUMNS = frozenset(
    {"session", "agent", "pid", "client", "cwd", "started_at", "last_seen", "ended_at"}
)
_EVENT_COLUMNS = frozenset({"id", "ts", "kind", "agent", "ref", "data"})
_VERDICT_COLUMNS = frozenset({"id", "phase_id", "verdict", "implemented_by", "findings"})
_DETAIL_REVIEW_COLUMNS = frozenset(
    {"id", "verdict", "implemented_by", "summary", "findings", "phase_id"}
)
# What `core.status` reads that a database written by an older version may lack.
_STATUS_COLUMNS = {"phases": {"pr_url"}, "events": {"kind", "ref", "ts"}}


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    db: Path
    has_db: bool
    repo: Path | None


@dataclass(frozen=True)
class QueueItem:
    id: str
    title: str
    priority: int
    lane: str | None
    status: str
    agent: str | None
    branch: str
    pr_url: str | None = None
    stacked_on: str | None = None
    implementers: tuple[str, ...] = ()
    reviewers: tuple[str, ...] = ()


@dataclass(frozen=True)
class Stamp:
    """One event of a phase: when it happened, and the review it concerns (when it has one)."""

    ts: float
    review: int | None = None
    verdict: str | None = None


@dataclass(frozen=True)
class QueueFacts:
    """What the queue's order reads beyond the rows (`format.order_queue`). The newest event of
    each kind per phase (and per review, for decisions), and the blocking edges as (blocker,
    blocked). Empty where the database has no such table: the order then falls back to ids."""

    requested: dict[str, Stamp] = field(default_factory=dict[str, Stamp])  # latest request
    decided: dict[tuple[str, int], Stamp] = field(default_factory=dict[tuple[str, int], Stamp])
    started: dict[str, Stamp] = field(default_factory=dict[str, Stamp])
    merge_confirmed: dict[str, Stamp] = field(default_factory=dict[str, Stamp])
    blocks: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class PendingReview:
    review: int
    phase: str
    title: str
    implemented_by: str
    branch: str
    head_sha: str
    summary: str
    criticality: str


@dataclass(frozen=True)
class AgentSession:
    agent: str
    session: str
    pid: int
    client: str | None
    cwd: str | None
    started_at: float
    last_seen: float


@dataclass(frozen=True)
class Event:
    id: int
    ts: float
    kind: str
    agent: str | None
    ref: str | None
    data: Mapping[str, Any]


@dataclass(frozen=True)
class Finding:
    severity: str
    where: str
    problem: str
    expected: str = ""


@dataclass(frozen=True)
class Verdict:
    review: int
    phase: str
    verdict: str
    implemented_by: str  # the author: who implemented the phase
    reviewer: str | None  # who decided the review; None when nothing records it
    superseded: bool  # a newer review of the same phase exists (the verdict is not current)
    findings: tuple[Finding, ...]


@dataclass(frozen=True)
class LastReview:
    review: int
    verdict: str | None
    implemented_by: str
    summary: str
    findings: tuple[Finding, ...]
    evidence: tuple[str, ...] = ()  # what the gate saw: one line per check run or test removed
    reviewer: str | None = None
    notes: str = ""


@dataclass(frozen=True)
class PhaseDetail:
    id: str
    title: str
    status: str
    lane: str | None
    branch: str
    base_branch: str
    touches: tuple[str, ...]
    blocked_by: tuple[str, ...]
    agent: str | None
    priority: int
    critical: bool
    instructions: str
    last_review: LastReview | None
    plan_path: str | None = None  # where the unit came from (`plan sync`), as written
    pr_url: str | None = None
    stacked_on: str | None = None
    # what `bifrost status` adds for this phase, one line each: stalled, waiting for an answer,
    # the plan's state, the phase it stacks on, a person as the reviewer
    notes: tuple[str, ...] = ()
    reviews: tuple[LastReview, ...] = ()
    implementers: tuple[str, ...] = ()
    reviewers: tuple[str, ...] = ()


@dataclass(frozen=True)
class MemoryFact:
    id: str
    text: str
    tag: str | None
    author: str | None
    updated_at: float


def _default_state_root() -> Path:
    return core.state_root()


def _legacy_state_root() -> Path:
    return Path.home() / ".local" / "state" / "bifrost"


def _default_registry() -> Path:
    return Path.home() / ".config" / "bifrost" / "projects.toml"


# ── discovery ──────────────────────────────────────────────────────────────────────────────────


def discover(state_root: Path | None = None, registry: Path | None = None) -> list[Project]:
    """Every project: each folder with a `state.db`, plus each registry entry (with or without a
    database). Sorted by id."""
    if state_root is None:
        root = _default_state_root()
        legacy = _legacy_state_root()
        roots = (root,) if root == legacy else (root, legacy)
    else:
        roots = (state_root,)
    entries = _read_registry(_default_registry() if registry is None else registry)
    ids = set(entries)
    for base in roots:
        if base.is_dir():
            ids |= {d.name for d in base.iterdir() if (d / "state.db").is_file()}
    return [_project(roots, pid, entries.get(pid)) for pid in sorted(ids)]


def _project(roots: tuple[Path, ...], pid: str, registered: Path | None) -> Project:
    db = next(
        (base / pid / "state.db" for base in roots if (base / pid / "state.db").is_file()), None
    )
    has_db = db is not None
    if db is None:
        db = roots[0] / pid / "state.db"
    repo = _existing(registered)
    if repo is None and has_db:
        repo = _recover_repo(db)
    return Project(id=pid, name=_HASH_SUFFIX.sub("", pid), db=db, has_db=has_db, repo=repo)


def _existing(path: Path | None) -> Path | None:
    return path if path is not None and path.exists() else None


def _is_table(value: object) -> TypeIs[dict[str, object]]:
    return isinstance(value, dict)


def _read_registry(path: Path) -> dict[str, Path]:
    if not path.is_file():
        return {}
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise BifrostError(f"invalid registry {path}: {exc}", code="REGISTRY_INVALID") from exc
    projects = document.get("projects", {})
    if not _is_table(projects):
        raise BifrostError(
            f"invalid registry {path}: 'projects' must be a table", code="REGISTRY_INVALID"
        )
    entries: dict[str, Path] = {}
    for pid, entry in projects.items():
        raw = entry.get("path") if _is_table(entry) else None
        if not isinstance(raw, str) or not raw:
            raise BifrostError(
                f"invalid registry {path}: [projects.{pid}] needs a non-empty string 'path'",
                code="REGISTRY_INVALID",
            )
        entries[pid] = Path(raw).expanduser()
    return entries


def _recover_repo(db: Path) -> Path | None:
    """A database that is not SQLite (or cannot be read) has no recoverable repository: its project
    is still listed, and its reads report the error."""
    try:
        con = open_read_only(db)
        try:
            candidates = [*_worktree_roots(con), *_cwd_roots(con)]
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return next((p for p in candidates if p.exists()), None)


def _worktree_roots(con: sqlite3.Connection) -> list[Path]:
    if not _has(con, "phases", {"id", "worktree"}):
        return []
    roots: list[Path] = []
    for (text,) in con.execute(
        "SELECT worktree FROM phases WHERE worktree IS NOT NULL ORDER BY id"
    ):
        head, sep, _ = str(text).partition(_WORKTREES)
        if sep and head:
            roots.append(Path(head))
    return roots


def _cwd_roots(con: sqlite3.Connection) -> list[Path]:
    if not _has(con, "agents", {"cwd", "last_seen"}):
        return []
    roots: list[Path] = []
    rows = con.execute(
        "SELECT cwd FROM agents WHERE cwd IS NOT NULL AND cwd != '' ORDER BY last_seen DESC"
    )
    for (text,) in rows:
        root = _git_root(Path(str(text)))
        if root is not None:
            roots.append(root)
    return roots


def _git_root(start: Path) -> Path | None:
    return next((p for p in (start, *start.parents) if (p / ".git").exists()), None)


# ── read-only access ───────────────────────────────────────────────────────────────────────────


def open_read_only(db: Path) -> sqlite3.Connection:
    """The only way this module opens a database: `mode=ro`, rows as `sqlite3.Row`."""
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})")}


def _has(con: sqlite3.Connection, table: str, columns: Iterable[str]) -> bool:
    return set(columns) <= _columns(con, table)


# ── read model ─────────────────────────────────────────────────────────────────────────────────


def _config(project: Project) -> config_module.Config | None:
    """The repository's configuration, when the project's repository is known: the statuses
    shown here then follow it (`returned_expiry_minutes`) like `bifrost status` does."""
    return config_module.load_or_default(project.repo) if project.repo else None


def queue(project: Project, now: float | None = None) -> list[QueueItem]:
    """Phases in the core's order (priority, then id); status from `core.phase_status`."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not (
            _has(con, "phases", _QUEUE_PHASE_COLUMNS) and _has(con, "reviews", _REVIEW_COLUMNS)
        ):
            return []
        rows = con.execute("SELECT * FROM phases ORDER BY priority, id").fetchall()
        cfg = _config(project)
        cols = _columns(con, "phases")
        has_pr = "pr_url" in cols
        has_stack = "stacked_on" in cols
        has_impl = "implementers" in cols
        has_rev = "reviewers" in cols
        return [
            QueueItem(
                id=row["id"], title=row["title"], priority=row["priority"], lane=row["lane"],
                status=core.phase_status(con, row["id"], now, config=cfg),
                agent=row["claimed_by"],
                branch=row["branch"],
                pr_url=row["pr_url"] if has_pr else None,
                stacked_on=row["stacked_on"] if has_stack else None,
                implementers=tuple(json.loads(row["implementers"] or "[]")) if has_impl else (),
                reviewers=tuple(json.loads(row["reviewers"] or "[]")) if has_rev else (),
            )
            for row in rows
        ]  # fmt: skip
    finally:
        con.close()


# The newest event per phase and kind, and per phase and review for decisions: one scan of the log.
_FACT_ROWS_SQL = """
SELECT e.ref, e.kind, e.ts, json_extract(e.data, '$.review') AS review,
       json_extract(e.data, '$.verdict') AS verdict
FROM events e WHERE e.id IN (
    SELECT MAX(id) FROM events WHERE kind IN ('phase_started', 'merge_confirmed')
        GROUP BY ref, kind
    UNION
    SELECT MAX(id) FROM events WHERE kind = 'review_requested' GROUP BY ref
    UNION
    SELECT MAX(id) FROM events WHERE kind = 'review_decided'
        GROUP BY ref, json_extract(data, '$.review')
)
"""


def queue_facts(project: Project) -> QueueFacts:
    """The facts behind the queue's order: two read-only queries (the newest events, the edges).
    Nothing is written; a database without the tables gives the empty facts."""
    if not project.has_db:
        return QueueFacts()
    con = open_read_only(project.db)
    try:
        facts = _event_facts(con) if _has(con, "events", _EVENT_COLUMNS) else QueueFacts()
        if _has(con, "edges", {"from_id", "to_id", "relation"}):
            edges = con.execute(
                "SELECT from_id, to_id FROM edges WHERE relation='blocks' ORDER BY from_id, to_id"
            ).fetchall()
            facts = replace(facts, blocks=tuple((str(e[0]), str(e[1])) for e in edges))
    finally:
        con.close()
    return facts


def _event_facts(con: sqlite3.Connection) -> QueueFacts:
    requested: dict[str, Stamp] = {}
    decided: dict[tuple[str, int], Stamp] = {}
    started: dict[str, Stamp] = {}
    confirmed: dict[str, Stamp] = {}
    for row in con.execute(_FACT_ROWS_SQL):
        if row["ref"] is None:
            continue
        phase, kind = str(row["ref"]), str(row["kind"])
        stamp = Stamp(
            ts=float(row["ts"]),
            review=None if row["review"] is None else int(row["review"]),
            verdict=None if row["verdict"] is None else str(row["verdict"]),
        )  # fmt: skip
        if kind == "review_requested":
            requested[phase] = stamp
        elif kind == "phase_started":
            started[phase] = stamp
        elif kind == "merge_confirmed":
            confirmed[phase] = stamp
        elif kind == "review_decided" and stamp.review is not None:
            decided[(phase, stamp.review)] = stamp
    return QueueFacts(requested=requested, decided=decided, started=started,
                      merge_confirmed=confirmed)  # fmt: skip


@dataclass(frozen=True)
class AgentStat:
    agent: str
    phases: int
    merged: int
    reviews: int
    approved: int
    returned: int
    blocked: int
    returns_per_phase: float
    blockers: int
    majors: int


def agent_stats(project: Project) -> tuple[AgentStat, ...]:
    """Per-agent stats (`core.stats`) in read-only mode. Empty when uninitialized."""
    if not project.has_db:
        return ()
    con = open_read_only(project.db)
    try:
        has_cols = _has(con, "reviews", {"phase_id", "implemented_by", "verdict"}) and _has(
            con, "phases", {"id", "merged_sha"}
        )
        if not has_cols:
            return ()
        raw = core.stats(con)
        return tuple(
            AgentStat(
                agent=name,
                phases=int(row["phases"]),
                merged=int(row["merged"]),
                reviews=int(row["reviews"]),
                approved=int(row["approved"]),
                returned=int(row["returned"]),
                blocked=int(row["blocked"]),
                returns_per_phase=float(row["returns_per_phase"]),
                blockers=int(row["findings"]["BLOCKER"]),
                majors=int(row["findings"]["MAJOR"]),
            )
            for name, row in raw.items()
        )
    finally:
        con.close()


def pending_reviews(project: Project, now: float | None = None) -> list[PendingReview]:
    """Reviews waiting for a reviewer (`core.list_pending`): no verdict, and no live claim."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not (
            _has(con, "reviews", _PENDING_REVIEW_COLUMNS)
            and _has(con, "phases", _PENDING_PHASE_COLUMNS)
        ):
            return []
        return [
            PendingReview(
                review=r["review"], phase=r["phase"], title=r["title"],
                implemented_by=r["implemented_by"], branch=r["branch"], head_sha=r["head_sha"],
                summary=r["summary"], criticality=r["criticality"],
            )
            for r in core.list_pending(con, now)
        ]  # fmt: skip
    finally:
        con.close()


def agents(project: Project) -> list[AgentSession]:
    """Sessions with no `ended_at`, oldest first. Nothing is closed here, even if a heartbeat has
    expired: the writer (`core.agents_online`) owns that change."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not _has(con, "agents", _AGENT_COLUMNS):
            return []
        rows = con.execute(
            "SELECT session, agent, pid, client, cwd, started_at, last_seen FROM agents"
            " WHERE ended_at IS NULL ORDER BY started_at"
        ).fetchall()
        return [
            AgentSession(
                agent=r["agent"], session=r["session"], pid=r["pid"], client=r["client"],
                cwd=r["cwd"], started_at=r["started_at"], last_seen=r["last_seen"],
            )
            for r in rows
        ]  # fmt: skip
    finally:
        con.close()


def events_after(project: Project, last_id: int, limit: int = 100) -> list[Event]:
    """Events with an id greater than `last_id` (exclusive), oldest first, at most `limit`."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not _has(con, "events", _EVENT_COLUMNS):
            return []
        return [
            Event(
                id=e["id"], ts=e["ts"], kind=e["kind"], agent=e["agent"], ref=e["ref"],
                data=e["data"],
            )
            for e in core.events_since(con, last_id, limit)
        ]  # fmt: skip
    finally:
        con.close()


def latest_event_id(project: Project) -> int:
    """The newest event id, 0 when there is none. A poll starts here after a project switch, so the
    history already in the log is not replayed."""
    if not project.has_db:
        return 0
    con = open_read_only(project.db)
    try:
        if not _has(con, "events", _EVENT_COLUMNS):
            return 0
        row = con.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
    finally:
        con.close()
    return int(row[0])


def recent_events(project: Project, limit: int = 50) -> list[Event]:
    """The last `limit` events (the tail of the log), oldest first. `events_after(project, 0)` gives
    the first events, which is the wrong end once the log is longer than one page."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not _has(con, "events", _EVENT_COLUMNS):
            return []
        rows = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        con.close()
    return [
        Event(
            id=r["id"],
            ts=r["ts"],
            kind=r["kind"],
            agent=r["agent"],
            ref=r["ref"],
            data=json.loads(r["data"]),
        )
        for r in reversed(rows)
    ]


def latest_verdicts(project: Project, limit: int = 20) -> list[Verdict]:
    """Reviews that have a verdict, newest first. Pending reviews are `pending_reviews`. A verdict
    is superseded when a newer review of its phase exists, pending or decided."""
    if not project.has_db:
        return []
    con = open_read_only(project.db)
    try:
        if not _has(con, "reviews", _VERDICT_COLUMNS):
            return []
        rows = con.execute(
            "SELECT id, phase_id, verdict, implemented_by, findings, "
            + _reviewer_sql(con)
            + " FROM reviews r WHERE verdict IS NOT NULL AND verdict <> 'superseded'"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        newest = {
            str(r["phase_id"]): int(r["newest"])
            for r in con.execute(
                "SELECT phase_id, MAX(id) AS newest FROM reviews"
                " WHERE verdict IS NULL OR verdict <> 'superseded' GROUP BY phase_id"
            )
        }
    finally:
        con.close()
    return [
        Verdict(
            review=r["id"],
            phase=r["phase_id"],
            verdict=r["verdict"],
            implemented_by=r["implemented_by"],
            reviewer=r["reviewer"],
            superseded=is_superseded(r["id"], r["phase_id"], newest),
            findings=_findings(r["findings"]),
        )
        for r in rows
    ]


def is_superseded(review: int, phase: str, newest: Mapping[str, int]) -> bool:
    """True when `review` is not the newest review of `phase` (`newest` maps phase -> newest id)."""
    return review < newest.get(phase, review)


def _reviewer_sql(con: sqlite3.Connection) -> str:
    """The reviewer of a review: its claim, else the agent of its `review_decided` event (the claim
    is cleared by a supersede or by a claim that expired without a decision)."""
    if not _has(con, "events", {"kind", "agent", "data"}):
        return "r.claimed_by AS reviewer"
    return (
        "COALESCE(r.claimed_by, (SELECT e.agent FROM events e WHERE e.kind='review_decided'"
        " AND json_extract(e.data, '$.review')=r.id ORDER BY e.id DESC LIMIT 1)) AS reviewer"
    )


def phase_detail(project: Project, phase_id: str, now: float | None = None) -> PhaseDetail:
    """One phase for the detail screen: `core.phase_card` (a pure read) plus all its reviews."""
    if not project.has_db:
        raise BifrostError(f"{project.name} is not initialized", code="NOT_INITIALIZED")
    con = open_read_only(project.db)
    try:
        card = core.phase_card(con, phase_id, now, config=_config(project))
        reviews = _phase_reviews(con, phase_id)
        last = reviews[-1] if reviews else None
        plan_path = _plan_path(con, phase_id)
        pr_url, stacked_on = _pr_meta(con, phase_id)
        notes = _status_notes(con, project, phase_id, now)
    finally:
        con.close()
    return PhaseDetail(
        id=card["id"], title=card["title"], status=card["status"], lane=card["lane"],
        branch=card["branch"], base_branch=card["base_branch"],
        touches=tuple(card["touches"]), blocked_by=tuple(card["blocked_by"]),
        agent=card["agent"], priority=card["priority"], critical=card["critical"],
        instructions=card["instructions"], last_review=last, plan_path=plan_path,
        pr_url=pr_url, stacked_on=stacked_on, notes=notes, reviews=reviews,
        implementers=tuple(card.get("implementers", ())),
        reviewers=tuple(card.get("reviewers", ())),
    )  # fmt: skip


def agent_reviews(project: Project, agent: str, *, limit: int = 20) -> dict[str, Any]:
    """Read-only review outcomes for `agent` (authored and reviewed), for the TUI."""
    if not project.has_db:
        raise BifrostError(f"{project.name} is not initialized", code="NOT_INITIALIZED")
    con = open_read_only(project.db)
    try:
        if not _has(con, "reviews", {"id", "phase_id", "implemented_by", "claimed_by", "verdict"}):
            return {
                "agent": agent,
                "stats": {
                    "authored": {
                        "reviews": 0, "approved": 0, "merged": 0, "changes_requested": 0,
                        "blocked": 0, "unacked": 0,
                        "findings": {"BLOCKER": 0, "MAJOR": 0, "MINOR": 0},
                    },
                    "reviewed": {
                        "reviews": 0, "approved": 0, "merged": 0, "changes_requested": 0,
                        "blocked": 0,
                    },
                },
                "authored": [],
                "reviewed": [],
            }
        return core.agent_reviews(con, agent, limit=limit, compact=False)
    finally:
        con.close()


_STATUS_TABLES = {
    "phases": {"stacked_on", "plan_review", "review_mode"},
    "requests": {"kind", "status", "payload"},
    "plans": {"status"},
    "events": {"kind", "ref", "ts"},
}


def _status_notes(
    con: sqlite3.Connection, project: Project, phase_id: str, now: float | None
) -> tuple[str, ...]:
    """The phase's extra facts from `core.status`, as lines. Empty for a database written before
    those columns existed (it is opened read-only here, so nothing migrates it)."""
    if not all(_has(con, table, columns) for table, columns in _STATUS_TABLES.items()):
        return ()
    cfg = _config(project)
    rows = core.status(con, now, repo=project.repo, config=cfg)["phases"]
    row = next((r for r in rows if r["id"] == phase_id), None)
    if row is None:
        return ()
    notes: list[str] = []
    if row.get("stalled"):
        notes.append(f"stalled: {row['idle_minutes']} min with no commit")
    if row.get("needs_answer"):
        asked = con.execute(
            "SELECT id, payload FROM requests WHERE kind='question' AND status='open'"
            " AND phase_id=? ORDER BY id",
            (phase_id,),
        ).fetchall()
        notes += [
            f"needs answer (request {r['id']}): {json.loads(r['payload']).get('question', '')}"
            for r in asked
        ]
    if "plan" in row:
        notes.append(f"plan: {row['plan']}")
    if "stacked_on" in row:
        moved = " (the parent has new commits: merge its branch in)"
        notes.append(f"stacked on: {row['stacked_on']}{moved if row.get('parent_moved') else ''}")
    if "review" in row:
        notes.append(f"reviewer: {row['review']}")
    return tuple(notes)


def _plan_path(con: sqlite3.Connection, phase_id: str) -> str | None:
    """Where the phase's unit came from, as `plan sync` wrote it (a read; the card has no field)."""
    row = con.execute("SELECT plan_path FROM phases WHERE id = ?", (phase_id,)).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _pr_meta(con: sqlite3.Connection, phase_id: str) -> tuple[str | None, str | None]:
    cols = _columns(con, "phases")
    if "pr_url" not in cols and "stacked_on" not in cols:
        return None, None
    pr_col = "pr_url" if "pr_url" in cols else "NULL"
    stack_col = "stacked_on" if "stacked_on" in cols else "NULL"
    row = con.execute(
        f"SELECT {pr_col}, {stack_col} FROM phases WHERE id = ?", (phase_id,)
    ).fetchone()
    if row is None:
        return None, None
    return (
        None if row[0] is None else str(row[0]),
        None if row[1] is None else str(row[1]),
    )


def _phase_reviews(con: sqlite3.Connection, phase_id: str) -> tuple[LastReview, ...]:
    if not _has(con, "reviews", _DETAIL_REVIEW_COLUMNS):
        return ()
    cols = _columns(con, "reviews")
    evidence = "r.evidence" if "evidence" in cols else "NULL AS evidence"
    notes = "r.notes" if "notes" in cols else "NULL AS notes"
    reviewer = _reviewer_sql(con) if "claimed_by" in cols else "NULL AS reviewer"
    rows = con.execute(
        f"SELECT r.id, r.verdict, r.implemented_by, r.summary, r.findings, {evidence},"
        f" {notes}, {reviewer} FROM reviews r WHERE r.phase_id=? ORDER BY r.id",
        (phase_id,),
    ).fetchall()
    return tuple(
        LastReview(
            review=r["id"],
            verdict=r["verdict"],
            implemented_by=r["implemented_by"],
            summary=str(r["summary"] or ""),
            findings=_findings(r["findings"]),
            evidence=_evidence(r["evidence"]),
            reviewer=r["reviewer"],
            notes=str(r["notes"] or ""),
        )
        for r in rows
    )


def _evidence(raw: str | None) -> tuple[str, ...]:
    """The review's evidence as lines: each check the gate ran, then each test file the branch
    removed. Evidence that cannot be read gives no line: it must not hide the rest of the phase."""
    try:
        decoded: object = json.loads(raw or "{}")
    except ValueError:
        return ()
    if not _is_table(decoded):
        return ()
    checks, removed = decoded.get("checks"), decoded.get("removed_tests")
    lines = [
        f"check exit {check.get('exit_code')} ({check.get('seconds')}s): {check.get('command')}"
        for check in (checks if _is_list(checks) else [])
        if _is_table(check)
    ]
    lines += [f"removed test: {path}" for path in (removed if _is_list(removed) else [])]
    return tuple(" ".join(line.split()) for line in lines)


def _findings(raw: str | None) -> tuple[Finding, ...]:
    decoded: object = json.loads(raw or "[]")
    if not _is_list(decoded):
        return ()
    return tuple(
        Finding(
            severity=core.finding_severity(a),
            where=f"{a.get('file', '-')}:{a.get('line', '-')}",
            problem=str(a.get("problem", "")),
            expected=str(a.get("expected", "")),
        )
        for a in decoded
        if _is_table(a)
    )


def memory_facts(project: Project) -> list[MemoryFact]:
    """Durable facts from the repository's memory file (`memory.read_path`), read only. Empty when
    the repository path is unknown or there is no file. Tombstones are dropped; for each id the
    newest edit wins (the same rule as `memory.import_jsonl`); sorted by tag, then by edit time."""
    if project.repo is None:
        return []
    path = memory.read_path(project.repo)
    if not path.is_file():
        return []
    newest: dict[str, tuple[MemoryFact, bool]] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        fact, deleted = _memory_line(path, number, line)
        known = newest.get(fact.id)
        if known is None or fact.updated_at > known[0].updated_at:
            newest[fact.id] = (fact, deleted)
    facts = [fact for fact, deleted in newest.values() if not deleted]
    return sorted(facts, key=lambda f: (f.tag or "", f.updated_at))


def _memory_line(path: Path, number: int, line: str) -> tuple[MemoryFact, bool]:
    try:
        raw: object = json.loads(line)
    except json.JSONDecodeError as exc:
        raise _memory_invalid(path, number, exc) from exc
    if not _is_table(raw):
        raise _memory_invalid(path, number, None)
    fid, text, updated = raw.get("id"), raw.get("text"), raw.get("updated_at")
    if not isinstance(fid, str) or not isinstance(text, str) or not _is_number(updated):
        raise _memory_invalid(path, number, None)
    tag, author = raw.get("tag"), raw.get("author")
    fact = MemoryFact(
        id=fid, text=text, tag=tag if isinstance(tag, str) else None,
        author=author if isinstance(author, str) else None, updated_at=float(updated),
    )  # fmt: skip
    return fact, bool(raw.get("deleted"))


def _memory_invalid(path: Path, number: int, cause: Exception | None) -> BifrostError:
    detail = "" if cause is None else f" ({cause})"
    return BifrostError(f"{path.name}:{number}: invalid line{detail}", code="MEMORY_INVALID")


def _is_list(value: object) -> TypeIs[list[object]]:
    return isinstance(value, list)


def _is_number(value: object) -> TypeIs[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


# ── documents (the Docs tab) ───────────────────────────────────────────────────────────────────

DOC_KINDS: tuple[str, ...] = ("plan", "unit", "spec", "decision", "runbook")
MAX_DOC_BYTES = 1024 * 1024  # `read_document` refuses larger files
_HEAD_BYTES = 64 * 1024  # the listing reads only the head: the front matter and the first heading
_HEADING = re.compile(r"^# (.+?)\s*$")
_FENCE = re.compile(r"^(```|~~~)")


@dataclass(frozen=True)
class Doc:
    kind: str
    path: str  # relative to the repository, POSIX separators
    title: str
    status: str | None
    owner: str | None
    updated_at: str | None
    phases: tuple[str, ...]  # the phase ids a unit defines; empty for the other kinds


def documents(project: Project) -> list[Doc]:
    """Every document the `[docs]` globs of the repository find, grouped by kind (`DOC_KINDS`),
    then by path. No repository: empty. An invalid config raises. Reads only: a file that resolves
    outside the repository (a symlink) is not listed."""
    if project.repo is None:
        return []
    repo = project.repo.resolve()
    globs = config_module.load(repo).docs
    patterns = {
        "plan": globs.plans_glob, "unit": globs.units_glob, "spec": globs.specs_glob,
        "decision": globs.decisions_glob, "runbook": globs.runbooks_glob,
    }  # fmt: skip
    listed: list[Doc] = []
    seen: set[Path] = set()
    for kind in DOC_KINDS:
        found: list[Doc] = []
        for pattern in patterns[kind]:
            for file in repo.glob(pattern):
                if not file.is_file() or not file.resolve().is_relative_to(repo):
                    continue
                if file.resolve() in seen:
                    continue
                seen.add(file.resolve())
                found.append(_describe(kind, repo, file))
        listed += sorted(found, key=lambda d: d.path)
    return listed


def _describe(kind: str, repo: Path, file: Path) -> Doc:
    with file.open("rb") as handle:
        head = handle.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    meta, _, body = frontmatter.split_front_matter(head)
    fields = frontmatter.normalize(meta).meta if meta is not None else {}
    unit_id = _text(fields.get("id"))
    return Doc(
        kind=kind,
        path=file.relative_to(repo).as_posix(),
        title=_text(fields.get("title")) or _heading(body) or file.name,
        status=_text(fields.get("status")),
        owner=_text(fields.get("owner")),
        updated_at=_text(fields.get("updated_at")),
        phases=(unit_id,) if kind == "unit" and unit_id else (),
    )


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value or None
    if isinstance(value, date | datetime):
        return value.isoformat()
    return None


def _heading(body: str) -> str | None:
    """The first `# ` heading outside a fenced code block."""
    fenced = False
    for line in body.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        match = None if fenced else _HEADING.match(line)
        if match is not None:
            return match.group(1)
    return None


def read_document(project: Project, path: str) -> str:
    """The body of a document of the repository, without its front matter. Refused with a
    `BifrostError`: no repository (`REPO_UNKNOWN`), a path that resolves outside it
    (`DOC_OUTSIDE_REPO`, `..` and symlinks included), a missing or unreadable file, a file over
    `MAX_DOC_BYTES`, and bytes that are not UTF-8. Reads only."""
    if project.repo is None:
        raise BifrostError(f"{project.name}: repository unknown", code="REPO_UNKNOWN")
    repo = project.repo.resolve()
    target = (repo / path).resolve()
    if not target.is_relative_to(repo):
        raise BifrostError(f"{path} is outside the repository", code="DOC_OUTSIDE_REPO")
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise BifrostError(f"{path} not found", code="DOC_NOT_FOUND") from exc
    if size > MAX_DOC_BYTES:
        raise BifrostError(f"{path} is over 1 MB: not shown", code="DOC_TOO_LARGE")
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise BifrostError(f"{path} cannot be read", code="DOC_UNREADABLE") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BifrostError(f"{path} is not UTF-8 text", code="DOC_NOT_UTF8") from exc
    return frontmatter.split_front_matter(text)[2]


def document_for_phase(project: Project, docs: list[Doc], phase_id: str) -> Doc | None:
    """The document of a phase: the unit that defines its id, else the document its `plan_path`
    names (when that path is a document inside the repository). Reads the phase only."""
    for doc in docs:
        if phase_id in doc.phases:
            return doc
    if project.repo is None or not project.has_db:
        return None
    try:
        plan_path = phase_detail(project, phase_id).plan_path
    except BifrostError, sqlite3.Error:
        return None
    if not plan_path:
        return None
    repo = project.repo.resolve()
    target = (repo / plan_path).resolve()
    if not target.is_relative_to(repo):
        return None
    rel = target.relative_to(repo).as_posix()
    return next((doc for doc in docs if doc.path == rel), None)
