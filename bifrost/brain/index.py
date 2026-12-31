"""Rebuildable SQLite + standalone contentful FTS5 index of the vault. Stdlib only.

The `.md` files are the source of truth; `.brain/index.db` can be deleted or corrupted at any time
and is rebuilt from them. Naive datetimes and epoch floats are UTC throughout."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

from bifrost.brain import KINDS, Value, parse_frontmatter, read_nofollow, safe_vault_path
from bifrost.brain import git as brain_git
from bifrost.brain.config import SLUG_RE
from bifrost.errors import BifrostError

MAX_FILE_BYTES = 1024 * 1024
SCHEMA_VERSION = 2  # PRAGMA user_version of index.db; bump when the layout changes
ACTIVE_STATUS = "active"
ANY_STATUS = "any"  # filter value: every status (no status clause)
STATUSES = ("active", "superseded", "archived")
SNIPPET_CHARS = 200  # snippet of a note with no query: the start of its body
SNIPPET_TOKENS = 12  # FTS5 snippet() window, in tokens around the match
REINDEX_GATE_S = 5.0
MIN_LIMIT, MAX_LIMIT = 1, 20
SCAN_ROOTS = ("projects", "inbox")
_DB = Path(".brain") / "index.db"
_DB_TMP = Path(".brain") / "index.db.tmp"
_TOKEN_RE = re.compile(r"\w+")
_WIKILINK_RE = re.compile(r"\[\[[^\]\n]*\]\]")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notes(
  path TEXT PRIMARY KEY, id TEXT NOT NULL, project TEXT NOT NULL, kind TEXT NOT NULL,
  status TEXT NOT NULL, date TEXT NOT NULL, created TEXT NOT NULL, created_ts REAL NOT NULL,
  author TEXT NOT NULL, phase TEXT NOT NULL, branch TEXT NOT NULL, source TEXT NOT NULL,
  tags TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, supersedes_id TEXT NOT NULL,
  archives_id TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, sha1 TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS notes_id ON notes(id);
CREATE INDEX IF NOT EXISTS notes_project_created ON notes(project, created_ts);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  path UNINDEXED, title, body, tags, project, tokenize='unicode61 remove_diacritics 2');
"""

_EFFECTIVE_STATUS = """CASE WHEN n.status = 'superseded' OR EXISTS(
  SELECT 1 FROM notes s WHERE s.project = n.project AND s.supersedes_id = n.id
  AND s.supersedes_id != '' AND s.status = 'active' AND s.path != n.path)
  THEN 'superseded' WHEN n.status = 'archived' OR EXISTS(
  SELECT 1 FROM notes a WHERE a.project = n.project AND a.archives_id = n.id
  AND a.archives_id != '' AND a.status = 'active' AND a.path != n.path)
  THEN 'archived' ELSE n.status END"""
_COLUMNS = (
    "n.path, n.id, n.project, n.kind, " + _EFFECTIVE_STATUS + ", n.date, n.created, n.created_ts, "
    "n.author, n.tags, n.title, n.body, n.supersedes_id, n.phase, n.branch"
)


@dataclass(frozen=True)
class Hit:
    path: str
    id: str
    project: str
    kind: str
    status: str
    date: str
    created: str
    created_ts: float
    author: str
    tags: tuple[str, ...]
    title: str
    body: str
    supersedes_id: str
    snippet: str = ""
    phase: str = ""
    branch: str = ""


@dataclass(frozen=True)
class SearchQuery:
    query: str = ""
    project: str | None = None
    kind: str | None = None
    limit: int = 5
    status: str | None = ACTIVE_STATUS  # effective status; None = every status
    tag: str | None = None  # exact match on one of the note's tags
    since: float | None = None  # epoch, inclusive lower bound on created
    until: float | None = None  # epoch, exclusive upper bound on created
    offset: int = 0  # rows to skip, past the MAX_LIMIT window
    phase: str | None = None  # exact match on note phase (Norn id)


@dataclass(frozen=True)
class ReindexStats:
    indexed: int = 0
    removed: int = 0
    unchanged: int = 0
    skipped: int = 0


def epoch(when: datetime) -> float:
    """UTC epoch of a datetime; naive values are UTC wall-clock."""
    return (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()


# ------------------------------------------------------------------ connection and recovery


def _db_path(vault: Path, rel: Path = _DB) -> Path:
    safe_vault_path(vault, ".brain").mkdir(mode=0o700, exist_ok=True)
    return safe_vault_path(vault, rel)


def _connect(path: Path, *, wal: bool = True) -> sqlite3.Connection:
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    os.close(os.open(path, flags, 0o600))
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute(f"PRAGMA journal_mode = {'WAL' if wal else 'DELETE'}")
        _create_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


class StaleSchema(Exception):
    """The database was written by another schema version; it is rebuilt from the Markdown."""


def _is_corruption(exc: BaseException) -> bool:
    return type(exc) is sqlite3.DatabaseError


def _needs_rebuild(exc: BaseException) -> bool:
    if isinstance(exc, StaleSchema):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        return "no such column" in str(exc) or "no such table" in str(exc)
    return _is_corruption(exc)


def _create_schema(conn: sqlite3.Connection) -> None:
    """A brand-new file is created at the current version; an existing one is left to
    `_require_schema`, which decides whether it must be rebuilt."""
    fresh = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    conn.executescript(_SCHEMA)
    if fresh:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _require_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version != SCHEMA_VERSION:
        raise StaleSchema(f"index schema {version}, expected {SCHEMA_VERSION}")


def _rebuild(vault: Path, *, locked: bool, now_ts: float) -> None:
    """Rebuild into `index.db.tmp` and `os.replace` it, under the exclusive vault lock."""
    db, tmp = _db_path(vault), _db_path(vault, _DB_TMP)
    with nullcontext() if locked else brain_git.vault_lock(vault):
        for stale in (tmp, Path(f"{tmp}-wal"), Path(f"{tmp}-shm")):
            stale.unlink(missing_ok=True)
        with closing(_connect(tmp, wal=False)) as conn:
            _reindex(conn, vault, now_ts)
        for stale in (Path(f"{db}-wal"), Path(f"{db}-shm")):
            stale.unlink(missing_ok=True)
        os.replace(tmp, db)


def with_index[T](
    vault: Path, fn: Callable[[sqlite3.Connection], T], now_ts: float, *, locked: bool = False
) -> T:
    """Run `fn` on the index, rebuilding it once when it is corrupt or stale (another schema
    version, or a query that names a column the file lacks). `locked` states that the caller
    already holds `vault.lock` (flock is per open file, so re-taking it would deadlock)."""
    for attempt in (0, 1):
        try:
            with closing(_connect(_db_path(vault))) as conn:
                _require_schema(conn)
                return fn(conn)
        except (sqlite3.DatabaseError, StaleSchema) as e:
            if attempt or not _needs_rebuild(e):
                raise
            _rebuild(vault, locked=locked, now_ts=now_ts)
    raise AssertionError("unreachable")  # pragma: no cover


# ------------------------------------------------------------------ note parsing


@dataclass(frozen=True)
class _Row:
    values: tuple[Any, ...]
    fts: tuple[str, str, str, str, str]


def _text(meta: dict[str, Any], key: str) -> str:
    value = meta.get(key)
    return value if isinstance(value, str) else ""


def _scope(rel: Path, meta: dict[str, Any]) -> str:
    top, *rest = rel.parts
    if top == "projects" and len(rest) > 1:
        return rest[0]
    claimed = _text(meta, "project")
    return claimed if SLUG_RE.fullmatch(claimed) else top


def _strip_envelope(body: str, title: str) -> str:
    lines = body.strip().split("\n")
    if lines and _WIKILINK_RE.fullmatch(lines[0].strip()):
        lines = lines[1:]
    while lines and not lines[0].strip():
        lines = lines[1:]
    if lines and lines[0].strip() == f"# {title}":
        lines = lines[1:]
    return "\n".join(lines).strip()


def _title(meta: dict[str, Any], body: str, rel: Path) -> str:
    if _text(meta, "title").strip():
        return _text(meta, "title").strip()
    for line in body.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    return rel.stem


def _created_ts(created: str, mtime_ns: int) -> float:
    try:
        return epoch(datetime.fromisoformat(created))
    except ValueError:
        return mtime_ns / 1e9


def _parse(vault: Path, rel: Path, st: os.stat_result) -> _Row:
    path = safe_vault_path(vault, rel)
    props, body_raw = parse_frontmatter(read_nofollow(path))
    meta: dict[str, Any] = dict(props)
    title = _title(meta, body_raw, rel)
    body = _strip_envelope(body_raw, title)
    note_id = _text(meta, "id") or hashlib.sha1(rel.as_posix().encode()).hexdigest()[:8]
    kind = _text(meta, "kind")
    raw_tags = meta.get("tags")
    tags = [str(t) for t in cast(list[Any], raw_tags) if t] if isinstance(raw_tags, list) else []
    created = _text(meta, "created")
    project = _scope(rel, meta)
    values = (
        rel.as_posix(), note_id, project, kind if kind in KINDS else "note",
        _text(meta, "status") or "active", _text(meta, "date"), created,
        _created_ts(created, st.st_mtime_ns), _text(meta, "author"), _text(meta, "phase"),
        _text(meta, "branch"), _text(meta, "source") or "human", json.dumps(tags),
        title, body, _text(meta, "supersedes_id"), _text(meta, "archives_id"),
        st.st_mtime_ns, st.st_size,
        hashlib.sha1(body.encode()).hexdigest(),
    )  # fmt: skip
    return _Row(values, (rel.as_posix(), title, body, " ".join(tags), project))


def _upsert(conn: sqlite3.Connection, row: _Row) -> None:
    path = row.values[0]
    conn.execute("DELETE FROM notes_fts WHERE path = ?", (path,))
    conn.execute(f"INSERT OR REPLACE INTO notes VALUES ({','.join('?' * 20)})", row.values)
    conn.execute(
        "INSERT INTO notes_fts(path, title, body, tags, project) VALUES (?,?,?,?,?)", row.fts
    )


def _delete(conn: sqlite3.Connection, path: str) -> None:
    conn.execute("DELETE FROM notes_fts WHERE path = ?", (path,))
    conn.execute("DELETE FROM notes WHERE path = ?", (path,))


# ------------------------------------------------------------------ reindex


def _is_folder_note(rel: Path) -> bool:
    return rel.parts[0] == "projects" and len(rel.parts) == 3 and rel.stem == rel.parts[1]


def _regular_md(vault: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Every regular `.md` under the scan roots (no symlinks, no `.tmp.` files), any size."""
    for scan in SCAN_ROOTS:
        root = vault / scan
        if root.is_symlink() or not root.is_dir():
            continue
        for dirpath, _dirs, files in os.walk(root, followlinks=False):
            for name in files:
                if not name.endswith(".md") or name.startswith(".tmp."):
                    continue
                full = Path(dirpath) / name
                st = full.lstat()
                if stat.S_ISREG(st.st_mode):
                    yield full.relative_to(vault), st


def _candidates(vault: Path) -> list[tuple[Path, os.stat_result]]:
    return [
        (rel, st)
        for rel, st in _regular_md(vault)
        if st.st_size <= MAX_FILE_BYTES and not _is_folder_note(rel)
    ]


def _reindex(conn: sqlite3.Connection, vault: Path, now_ts: float) -> ReindexStats:
    known = {p: (m, s) for p, m, s in conn.execute("SELECT path, mtime_ns, size FROM notes")}
    seen: set[str] = set()
    indexed = unchanged = skipped = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for rel, st in _candidates(vault):
            key = rel.as_posix()
            if known.get(key) == (st.st_mtime_ns, st.st_size):
                seen.add(key)
                unchanged += 1
                continue
            try:
                _upsert(conn, _parse(vault, rel, st))
            except OSError, UnicodeDecodeError, BifrostError:
                skipped += 1
                continue
            seen.add(key)
            indexed += 1
        gone = [p for p in known if p not in seen]
        for path in gone:
            _delete(conn, path)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('last_reindex_ts', ?)", (repr(now_ts),)
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return ReindexStats(indexed, len(gone), unchanged, skipped)


def reindex(vault: Path, now_ts: float) -> ReindexStats:
    """Incremental sync of the index with the vault, under the exclusive vault lock."""
    with brain_git.vault_lock(vault):
        return with_index(vault, lambda c: _reindex(c, vault, now_ts), now_ts, locked=True)


def _last_reindex(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'last_reindex_ts'").fetchone()
    return float(row[0]) if row else None


def ensure_populated(conn: sqlite3.Connection, vault: Path, now_ts: float) -> None:
    """Index a brand-new (or wiped) database; caller holds `vault.lock`."""
    if _last_reindex(conn) is None:
        _reindex(conn, vault, now_ts)


def _refresh(conn: sqlite3.Connection, vault: Path, now_ts: float) -> None:
    last = _last_reindex(conn)
    if last is not None and now_ts - last < REINDEX_GATE_S:
        return
    with brain_git.try_lock(vault) as got:
        if got:
            _reindex(conn, vault, now_ts)


def _read[T](vault: Path, now_ts: float, fn: Callable[[sqlite3.Connection], T]) -> T:
    def run(conn: sqlite3.Connection) -> T:
        _refresh(conn, vault, now_ts)
        return fn(conn)

    return with_index(vault, run, now_ts)


# ------------------------------------------------------------------ queries


def match_expression(query: str) -> str:
    """Each `\\w+` token quoted, so no user character can reach the FTS5 query grammar."""
    return " ".join('"' + t.replace('"', '""') + '"' for t in _TOKEN_RE.findall(query))


def _head(body: str) -> str:
    return body[:SNIPPET_CHARS]


def _hit(row: tuple[Any, ...], snippet: str | None = None) -> Hit:
    (path, note_id, project, kind, status, date, created, created_ts, author) = row[:9]
    tags: list[str] = json.loads(row[9])
    title, body, supersedes_id, phase, branch = row[10:15]
    shown = _head(body) if snippet is None else snippet
    return Hit(
        path, note_id, project, kind, status, date, created, created_ts, author, tuple(tags),
        title, body, supersedes_id, shown, phase, branch,
    )  # fmt: skip


def _where(q: SearchQuery) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    for column, value in (("project", q.project), ("kind", q.kind), ("phase", q.phase)):
        if value is not None:
            clauses.append(f"n.{column} = ?")
            args.append(value)
    if q.status is not None:
        clauses.append(f"({_EFFECTIVE_STATUS}) = ?")
        args.append(q.status)
    if q.tag is not None:
        clauses.append("EXISTS(SELECT 1 FROM json_each(n.tags) WHERE value = ?)")
        args.append(q.tag)
    if q.since is not None:
        clauses.append("n.created_ts >= ?")
        args.append(q.since)
    if q.until is not None:
        clauses.append("n.created_ts < ?")
        args.append(q.until)
    return "".join(f" AND {c}" for c in clauses), args


def _search_plain(
    conn: sqlite3.Connection, q: SearchQuery, where: str, args: list[Any]
) -> list[Hit]:
    sql = (
        f"SELECT {_COLUMNS} FROM notes n WHERE 1=1{where} "
        "ORDER BY n.created_ts DESC, n.path LIMIT ? OFFSET ?"
    )
    rows = conn.execute(sql, [*args, q.limit, q.offset]).fetchall()
    return [_hit(r) for r in rows]


def _search_fts(conn: sqlite3.Connection, q: SearchQuery, where: str, args: list[Any]) -> list[Hit]:
    match = match_expression(q.query)
    if not match:
        return []
    snip = f"snippet(notes_fts, 2, '[', ']', '…', {SNIPPET_TOKENS})"
    sql = (
        f"SELECT {_COLUMNS}, {snip} FROM notes_fts f JOIN notes n ON n.path = f.path "
        f"WHERE notes_fts MATCH ?{where} ORDER BY bm25(notes_fts), n.created_ts DESC "
        "LIMIT ? OFFSET ?"
    )
    rows = conn.execute(sql, [match, *args, q.limit, q.offset]).fetchall()
    return [_hit(r, r[15]) for r in rows]


def _search(conn: sqlite3.Connection, q: SearchQuery) -> list[Hit]:
    limit = max(MIN_LIMIT, min(q.limit, MAX_LIMIT))
    where, args = _where(q)
    bounded = replace(q, limit=limit)
    if q.query.strip():
        return _search_fts(conn, bounded, where, args)
    return _search_plain(conn, bounded, where, args)


def search_status(value: str) -> str | None:
    """A status filter value -> the SearchQuery status; `any` means no status clause."""
    if value == ANY_STATUS:
        return None
    if value not in STATUSES:
        allowed = ", ".join((*STATUSES, ANY_STATUS))
        raise BifrostError(f"status must be one of {allowed}", code="BRAIN_INVALID_STATUS")
    return value


def _day(text: str) -> date:
    try:
        if not _DAY_RE.fullmatch(text):
            raise ValueError(text)
        return date.fromisoformat(text)
    except ValueError as e:
        raise BifrostError("dates must be YYYY-MM-DD", code="BRAIN_INVALID_DATE") from e


def _local_midnight(day: date) -> float:
    return datetime.combine(day, time.min).astimezone().timestamp()


def day_bounds(since: str | None, until: str | None) -> tuple[float | None, float | None]:
    """Local days as epoch bounds: `since` from its midnight (inclusive), `until` through its
    last moment (the next midnight is the exclusive bound)."""
    first = None if since is None else _day(since)
    last = None if until is None else _day(until)
    if first is not None and last is not None and first > last:
        raise BifrostError("since is after until", code="BRAIN_INVALID_DATE")
    lo = None if first is None else _local_midnight(first)
    hi = None if last is None else _local_midnight(last + timedelta(days=1))
    return lo, hi


def search(vault: Path, q: SearchQuery, now_ts: float) -> list[Hit]:
    if q.offset < 0:
        raise BifrostError("offset must be >= 0", code="BRAIN_INVALID_INPUT")
    return _read(vault, now_ts, lambda c: _search(c, q))


def _get(conn: sqlite3.Connection, note_id: str, project: str | None) -> Hit | None:
    where, args = _where(SearchQuery(project=project, status=None))
    sql = (
        f"SELECT {_COLUMNS} FROM notes n WHERE n.id = ?{where} "
        "ORDER BY n.created_ts, n.path LIMIT 1"
    )
    row = conn.execute(sql, [note_id, *args]).fetchone()
    return _hit(row) if row else None


def get_note(vault: Path, note_id: str, project: str | None, now_ts: float) -> Hit | None:
    return _read(vault, now_ts, lambda c: _get(c, note_id, project))


def find_by_id(conn: sqlite3.Connection, note_id: str, project: str) -> Hit | None:
    return _get(conn, note_id, project)


def recent_titles(vault: Path, project: str, limit: int, now_ts: float) -> list[str]:
    def run(conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            f"SELECT n.title FROM notes n WHERE n.project = ? AND ({_EFFECTIVE_STATUS}) = 'active' "
            "ORDER BY n.created_ts DESC, n.path LIMIT ?",
            (project, max(MIN_LIMIT, limit)),
        ).fetchall()
        return [r[0] for r in rows]

    return _read(vault, now_ts, run)


def digest(vault: Path, project: str | None, days: int, now_ts: float) -> list[Hit]:
    """Notes of the last `days` days, oldest first; `project=None` spans every project."""

    def run(conn: sqlite3.Connection) -> list[Hit]:
        where, args = _where(SearchQuery(project=project))
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM notes n WHERE n.created_ts >= ?{where} "
            "ORDER BY n.created_ts, n.path",
            [now_ts - days * 86400, *args],
        ).fetchall()
        return [_hit(r) for r in rows]

    return _read(vault, now_ts, run)


# ------------------------------------------------------------------ write-path helpers


def find_duplicate(
    conn: sqlite3.Connection, project: str, title: str, body: str, since_ts: float
) -> Hit | None:
    digest_ = hashlib.sha1(body.strip().encode()).hexdigest()
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM notes n WHERE n.project = ? AND n.title = ? AND n.sha1 = ? "
        "AND n.created_ts > ? ORDER BY n.created_ts DESC LIMIT 1",
        (project, title, digest_, since_ts),
    ).fetchone()
    return _hit(row) if row else None


def count_writes(conn: sqlite3.Connection, author: str, since_ts: float) -> int:
    row = conn.execute(
        "SELECT count(*) FROM notes WHERE author = ? AND created_ts > ?", (author, since_ts)
    ).fetchone()
    return int(row[0])


def record_note(conn: sqlite3.Connection, vault: Path, rel: Path) -> None:
    """Upsert one freshly written note (same transaction for `notes` and `notes_fts`)."""
    row = _parse(vault, rel, (vault / rel).lstat())
    conn.execute("BEGIN IMMEDIATE")
    try:
        _upsert(conn, row)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ------------------------------------------------------------------ diagnostics


def _md_files(vault: Path) -> list[str]:
    return sorted(rel.as_posix() for rel, _ in _candidates(vault))


def _untracked(vault: Path) -> list[str]:
    files = _md_files(vault)
    out: list[str] = []
    for i in range(0, len(files), 200):
        out.extend(brain_git.untracked(vault, files[i : i + 200]))
    return out


def _oversized(vault: Path) -> list[str]:
    """Markdown files the index skips because they are over `MAX_FILE_BYTES`."""
    return sorted(rel.as_posix() for rel, st in _regular_md(vault) if st.st_size > MAX_FILE_BYTES)


def _link_target(raw: str) -> str:
    """`[[x|alias]]`, `[[x#heading]]` and `[[ x ]]` all point at note `x`."""
    return raw[2:-2].split("|", 1)[0].split("#", 1)[0].strip().casefold()


def _known_names(vault: Path, meta: dict[str, Value], rel: Path) -> set[str]:
    names = {rel.stem.casefold(), str(meta.get("id", "")).casefold()}
    aliases = meta.get("aliases")
    if isinstance(aliases, list):
        names.update(a.casefold() for a in aliases)
    return names


def _broken_wikilinks(vault: Path) -> list[str]:
    """One pass over the indexed notes: each `[[x]]` must name a file, an id or an alias."""
    names: set[str] = set()
    links: list[tuple[str, str]] = []
    projects = vault / "projects"
    if projects.is_dir():
        names.update(p.name.casefold() for p in projects.iterdir() if p.is_dir())
    for rel, _st in _candidates(vault):
        try:
            meta, body = parse_frontmatter(read_nofollow(vault / rel))
        except OSError, BifrostError:
            continue
        names.update(_known_names(vault, meta, rel))
        links.extend((rel.as_posix(), m) for m in _WIKILINK_RE.findall(body))
    broken = {
        f"{path} -> {raw}"
        for path, raw in links
        if (target := _link_target(raw)) and target not in names
    }
    return sorted(broken)


@dataclass(frozen=True)
class Diagnostics:
    duplicate_ids: dict[str, list[str]]
    untracked: list[str]
    index_readable: bool
    index_error: str = ""
    oversized: list[str] = field(default_factory=list[str])
    broken_links: list[str] = field(default_factory=list[str])


def _duplicates(conn: sqlite3.Connection) -> dict[str, list[str]]:
    dups: dict[str, list[str]] = {}
    sql = (
        "SELECT id, path FROM notes WHERE id IN "
        "(SELECT id FROM notes GROUP BY id HAVING count(*) > 1) ORDER BY id, path"
    )
    for note_id, path in conn.execute(sql):
        dups.setdefault(note_id, []).append(path)
    return dups


def diagnostics(vault: Path) -> Diagnostics:
    """Read-only health report: duplicate ids, git-untracked notes, index readability,
    oversized files the index skips, and wikilinks that resolve to no note."""
    untracked = _untracked(vault)
    oversized = _oversized(vault)
    broken = _broken_wikilinks(vault)
    db = vault / _DB
    try:
        safe_vault_path(vault, _DB)
        if not db.exists():
            return Diagnostics({}, untracked, False, "index.db is missing", oversized, broken)
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5.0)) as conn:
            return Diagnostics(_duplicates(conn), untracked, True, "", oversized, broken)
    except (sqlite3.DatabaseError, BifrostError) as e:
        return Diagnostics({}, untracked, False, str(e), oversized, broken)
