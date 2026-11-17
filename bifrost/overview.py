"""Read-only view of the bifrost projects on this machine. Shared by the TUI and the web panel.

Projects
  A project is a folder `<state_root>/<id>/` that holds `state.db` (one database per repository,
  see `core.state_path`). The default state root is `~/.local/state/bifrost`. The folder name is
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

import re
import sqlite3
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeIs

from bifrost import core
from bifrost.errors import BifrostError

_HASH_SUFFIX = re.compile(r"-[0-9a-f]{8}$")
_WORKTREES = "/.claude/worktrees/"

_QUEUE_PHASE_COLUMNS = frozenset(
    {"id", "title", "priority", "lane", "branch", "claimed_by", "started", "merged_sha",
     "dropped_at", "lease_until"}
)  # fmt: skip
_REVIEW_COLUMNS = frozenset({"id", "phase_id", "verdict"})
_PENDING_PHASE_COLUMNS = frozenset({"id", "title", "branch", "base_branch"})
_PENDING_REVIEW_COLUMNS = frozenset(
    {"id", "phase_id", "verdict", "status", "claim_until", "implemented_by", "head_sha",
     "summary", "tests", "changed_files", "stat", "criticality"}
)  # fmt: skip
_AGENT_COLUMNS = frozenset(
    {"session", "agent", "pid", "client", "cwd", "started_at", "last_seen", "ended_at"}
)
_EVENT_COLUMNS = frozenset({"id", "ts", "kind", "agent", "ref", "data"})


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


def _default_state_root() -> Path:
    return Path.home() / ".local" / "state" / "bifrost"


def _default_registry() -> Path:
    return Path.home() / ".config" / "bifrost" / "projects.toml"


# ── discovery ──────────────────────────────────────────────────────────────────────────────────


def discover(state_root: Path | None = None, registry: Path | None = None) -> list[Project]:
    """Every project: each folder with a `state.db`, plus each registry entry (with or without a
    database). Sorted by id."""
    root = _default_state_root() if state_root is None else state_root
    entries = _read_registry(_default_registry() if registry is None else registry)
    ids = set(entries)
    if root.is_dir():
        ids |= {d.name for d in root.iterdir() if (d / "state.db").is_file()}
    return [_project(root, pid, entries.get(pid)) for pid in sorted(ids)]


def _project(root: Path, pid: str, registered: Path | None) -> Project:
    db = root / pid / "state.db"
    has_db = db.is_file()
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
    con = open_read_only(db)
    try:
        candidates = [*_worktree_roots(con), *_cwd_roots(con)]
    finally:
        con.close()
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
        return [
            QueueItem(
                id=row["id"], title=row["title"], priority=row["priority"], lane=row["lane"],
                status=core.phase_status(con, row["id"], now), agent=row["claimed_by"],
                branch=row["branch"],
            )
            for row in rows
        ]  # fmt: skip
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
