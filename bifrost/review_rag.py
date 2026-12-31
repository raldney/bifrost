"""Local in-house RAG for review findings, verdicts and phase notes (SQLite FTS5 + BM25).

Stdlib only, zero external APIs or model downloads. Maintains a rebuildable sidecar index
(`review_rag.db` next to `state.db`, or in-memory when `state.db` is `:memory:`) that syncs
incrementally via a lightweight fingerprint check and retrieves only the top-K most relevant
chunks within a strict character/token budget.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bifrost import globs
from bifrost.errors import BifrostError

SCHEMA_VERSION = 1
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
DEFAULT_MAX_CHARS = 1600  # ~400 tokens
_SNIPPET_CHARS = 240
_TOKEN_RE = re.compile(r"\w+")
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "into", "not", "are", "was", "have",
        "has", "had", "but", "all", "can", "use", "only", "when", "then", "also", "more", "some",
        "para", "com", "que", "uma", "por", "dos", "das", "nao", "não", "mais", "como", "isso",
        "esta", "este", "pelo", "pela", "sobre", "entre", "cada", "sem", "faca", "faça",
    }
)
_SEVERITY_BOOST = {"BLOCKER": 3.0, "MAJOR": 1.5, "MINOR": 0.5}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS docs (
    doc_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    phase_id TEXT NOT NULL,
    review_id INTEGER NOT NULL,
    author TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    verdict TEXT NOT NULL,
    severity TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_no INTEGER NOT NULL,
    acked INTEGER NOT NULL,
    created_at REAL NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    doc_id UNINDEXED,
    phase_id,
    file_path,
    title,
    body,
    tokenize='unicode61 remove_diacritics 2'
);
"""


@dataclass(frozen=True)
class RagQuery:
    query: str = ""
    phase_id: str | None = None
    file: str | None = None
    touches: tuple[str, ...] = ()
    agent: str | None = None
    severity: str | None = None
    exclude_phase: str | None = None
    limit: int = DEFAULT_LIMIT
    max_chars: int = DEFAULT_MAX_CHARS


def clip(text: str, limit: int = _SNIPPET_CHARS) -> str:
    clean = " ".join(text.split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _state_db_file(con: sqlite3.Connection) -> Path | None:
    try:
        rows = con.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        name = row["name"] if isinstance(row, sqlite3.Row) else row[1]
        raw = row["file"] if isinstance(row, sqlite3.Row) else row[2]
        if name == "main" and raw:
            return Path(str(raw))
    return None


def _rag_db_path(con: sqlite3.Connection) -> Path | None:
    db = _state_db_file(con)
    return None if db is None else db.with_name("review_rag.db")


def _open_rag(path: Path | None) -> sqlite3.Connection:
    if path is None:
        rag = sqlite3.connect(":memory:")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        os.close(os.open(path, flags, 0o600))
        rag = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        rag.execute("PRAGMA busy_timeout = 5000")
        rag.execute("PRAGMA journal_mode = WAL")
    rag.row_factory = sqlite3.Row
    _ensure_schema(rag)
    return rag


def _ensure_schema(rag: sqlite3.Connection) -> None:
    version = int(rag.execute("PRAGMA user_version").fetchone()[0])
    if version != SCHEMA_VERSION:
        rag.executescript(
            "DROP TABLE IF EXISTS docs_fts; DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS meta;"
        )
        rag.executescript(_SCHEMA)
        rag.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    else:
        rag.executescript(_SCHEMA)


def _has_reviews_table(con: sqlite3.Connection) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviews'"
    ).fetchone()
    return row is not None


def _brain_notes_for_repo(repo: Path | None) -> list[dict[str, Any]]:
    if repo is None:
        return []
    try:
        from bifrost import brain
        from bifrost.brain import config as brain_config
        from bifrost.brain import index as brain_index

        cfg = brain_config.load_config()
        if cfg.vault_path is None:
            return []
        vault = brain_config.check_vault_path(cfg.vault_path, repo)
        if not vault.is_dir():
            return []
        slug = brain.resolve_project(repo, cfg).slug
        hits = brain_index.search(
            vault, brain_index.SearchQuery(project=slug, limit=brain_index.MAX_LIMIT), time.time()
        )
        return [
            {
                "id": h.id,
                "kind": h.kind,
                "phase": h.phase,
                "author": h.author,
                "created_ts": h.created_ts,
                "title": h.title,
                "body": h.body,
            }
            for h in hits
        ]
    except (BifrostError, OSError, sqlite3.Error, ValueError):
        return []


def _source_fingerprint(
    con: sqlite3.Connection, brain_notes: Sequence[dict[str, Any]]
) -> str:
    h = hashlib.sha1()
    if _has_reviews_table(con):
        row = con.execute(
            "SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(acked), 0),"
            " COALESCE(SUM(LENGTH(COALESCE(notes, '')) + LENGTH(COALESCE(findings, ''))), 0),"
            " COALESCE(GROUP_CONCAT(COALESCE(verdict, '')), '') FROM reviews"
        ).fetchone()
        h.update(repr(tuple(row)).encode())
    h.update(
        repr([(n["id"], n["phase"], n["title"], len(n["body"])) for n in brain_notes]).encode()
    )
    return h.hexdigest()


def _extract_docs(
    con: sqlite3.Connection, brain_notes: Sequence[dict[str, Any]]
) -> list[tuple[Any, ...]]:
    from bifrost import core

    rows_out: list[tuple[Any, ...]] = []
    if _has_reviews_table(con):
        reviews = con.execute(
            "SELECT * FROM reviews WHERE verdict IS NOT NULL AND verdict<>'superseded' ORDER BY id"
        ).fetchall()
        for r in reviews:
            rid = int(r["id"])
            phase_id = str(r["phase_id"])
            author = str(r["implemented_by"] or "")
            reviewer = str(r["claimed_by"] or "")
            verdict = str(r["verdict"] or "")
            acked = int(bool(r["acked"]))
            created_at = float(r["created_at"] or 0.0)
            notes = str(r["notes"] or "").strip()
            summary = str(r["summary"] or "").strip()
            findings = core._read_findings(r["findings"])  # pyright: ignore[reportPrivateUsage]
            if notes or summary:
                rows_out.append(
                    (
                        f"review:{rid}",
                        "review",
                        phase_id,
                        rid,
                        author,
                        reviewer,
                        verdict,
                        "",
                        "",
                        0,
                        acked,
                        created_at,
                        f"{phase_id} #{rid} ({verdict})",
                        notes or summary,
                    )
                )
            for idx, finding in enumerate(findings):
                sev = core.finding_severity(finding)
                fpath = str(finding.get("file", "") or "")
                line_raw = finding.get("line", 0)
                line_no = int(line_raw) if isinstance(line_raw, int) else 0
                prob = str(finding.get("problem", "") or "").strip()
                exp = str(finding.get("expected", "") or "").strip()
                body = f"{prob} -> {exp}" if exp else prob
                rows_out.append(
                    (
                        f"finding:{rid}:{idx}",
                        "finding",
                        phase_id,
                        rid,
                        author,
                        reviewer,
                        verdict,
                        sev,
                        fpath,
                        line_no,
                        acked,
                        created_at,
                        f"[{sev}] {fpath}:{line_no}" if fpath else f"[{sev}] {phase_id}",
                        body,
                    )
                )
    for note in brain_notes:
        rows_out.append(
            (
                f"note:{note['id']}",
                "note",
                str(note["phase"] or ""),
                0,
                str(note["author"] or ""),
                "",
                str(note["kind"] or "note"),
                "",
                "",
                0,
                1,
                float(note["created_ts"] or 0.0),
                f"[{note['kind']}] {note['title']}",
                str(note["body"] or ""),
            )
        )
    return rows_out


def _sync(
    rag: sqlite3.Connection,
    con: sqlite3.Connection,
    brain_notes: Sequence[dict[str, Any]],
) -> None:
    fp = _source_fingerprint(con, brain_notes)
    stored = rag.execute("SELECT value FROM meta WHERE key='fingerprint'").fetchone()
    if stored is not None and stored["value"] == fp:
        return
    docs = _extract_docs(con, brain_notes)
    rag.execute("BEGIN IMMEDIATE")
    try:
        rag.execute("DELETE FROM docs_fts")
        rag.execute("DELETE FROM docs")
        if docs:
            rag.executemany(f"INSERT INTO docs VALUES ({','.join('?' * 14)})", docs)
            rag.executemany(
                "INSERT INTO docs_fts(doc_id, phase_id, file_path, title, body)"
                " VALUES (?, ?, ?, ?, ?)",
                [(d[0], d[2], d[8], d[12], d[13]) for d in docs],
            )
        rag.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('fingerprint', ?)", (fp,))
        rag.execute("COMMIT")
    except BaseException:
        rag.execute("ROLLBACK")
        raise


def _fts_or_query(text: str, *, max_terms: int = 12) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in _TOKEN_RE.findall(text.lower()):
        if len(raw) < 3 or raw in _STOPWORDS or raw in seen:
            continue
        seen.add(raw)
        tokens.append('"' + raw.replace('"', '""') + '"')
        if len(tokens) >= max_terms:
            break
    return " OR ".join(tokens)


def _file_matches(file_path: str, file_filter: str | None, touches: Sequence[str]) -> bool:
    if not file_path or file_path.startswith("("):
        return False
    if file_filter and file_filter.lower() in file_path.lower():
        return True
    return any(globs.matches(file_path, pat) for pat in touches if pat)


def _filter_clauses(q: RagQuery) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    args: list[Any] = []
    if q.phase_id:
        clauses.append("d.phase_id = ?")
        args.append(q.phase_id)
    if q.exclude_phase:
        clauses.append("d.phase_id <> ?")
        args.append(q.exclude_phase)
    if q.agent:
        clauses.append("(d.author = ? OR d.reviewer = ?)")
        args.extend([q.agent, q.agent])
    if q.severity:
        clauses.append("d.severity = ?")
        args.append(q.severity.upper())
    if q.file:
        clauses.append("LOWER(d.file_path) LIKE ?")
        args.append(f"%{q.file.lower()}%")
    return "".join(f" AND {c}" for c in clauses), args


def _score_row(
    row: sqlite3.Row, bm25_score: float, q: RagQuery, now_ts: float
) -> float:
    # SQLite bm25() is negative (more negative = better match); flip sign so higher = better.
    score = max(0.0, -bm25_score)
    score += _SEVERITY_BOOST.get(str(row["severity"]), 0.0)
    if row["kind"] == "finding":
        score += 1.0
    if not row["acked"]:
        score += 1.5
    if q.phase_id and row["phase_id"] == q.phase_id:
        score += 2.5
    if q.touches and _file_matches(str(row["file_path"]), q.file, q.touches):
        score += 4.0
    age_days = max(0.0, (now_ts - float(row["created_at"] or 0.0)) / 86400.0)
    score += 1.0 / (1.0 + age_days / 14.0)
    return round(score, 3)


def _format_hit(row: sqlite3.Row, score: float) -> dict[str, Any]:
    hit: dict[str, Any] = {
        "doc_id": row["doc_id"],
        "kind": row["kind"],
        "phase": row["phase_id"],
        "review": row["review_id"] or None,
        "verdict": row["verdict"],
        "severity": row["severity"] or None,
        "file": row["file_path"] or None,
        "line": row["line_no"] or None,
        "author": row["author"] or None,
        "reviewer": row["reviewer"] or None,
        "title": clip(str(row["title"]), 90),
        "snippet": clip(str(row["body"]), _SNIPPET_CHARS),
        "score": score,
    }
    return hit


def _collect_candidates(
    rag: sqlite3.Connection, q: RagQuery
) -> list[tuple[sqlite3.Row, float]]:
    where, args = _filter_clauses(q)
    fts_expr = _fts_or_query(q.query)
    candidates: list[tuple[sqlite3.Row, float]] = []
    seen_ids: set[str] = set()
    if fts_expr:
        sql = (
            "SELECT d.*, bm25(docs_fts) AS rank FROM docs_fts f"
            " JOIN docs d ON d.doc_id = f.doc_id"
            f" WHERE docs_fts MATCH ?{where}"
            " ORDER BY rank LIMIT 60"
        )
        for row in rag.execute(sql, [fts_expr, *args]).fetchall():
            seen_ids.add(str(row["doc_id"]))
            candidates.append((row, float(row["rank"])))
    if not fts_expr or q.touches:
        sql_all = (
            f"SELECT d.* FROM docs d WHERE 1=1{where}"
            " ORDER BY d.created_at DESC, d.review_id DESC LIMIT 80"
        )
        for row in rag.execute(sql_all, args).fetchall():
            did = str(row["doc_id"])
            if did in seen_ids:
                continue
            if fts_expr and not _file_matches(str(row["file_path"]), q.file, q.touches):
                continue
            seen_ids.add(did)
            candidates.append((row, 0.0))
    return candidates


def _apply_budget(
    scored: list[tuple[float, sqlite3.Row]], *, limit: int, budget: int
) -> tuple[list[dict[str, Any]], bool]:
    hits: list[dict[str, Any]] = []
    used = 0
    truncated = False
    for score, row in scored:
        if len(hits) >= limit:
            truncated = len(scored) > len(hits)
            break
        entry = _format_hit(row, score)
        cost = len(json.dumps(entry, ensure_ascii=False))
        if hits and used + cost > budget:
            truncated = True
            break
        hits.append(entry)
        used += cost
    return hits, truncated


def search(
    con: sqlite3.Connection,
    q: RagQuery,
    *,
    repo: Path | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Local RAG retrieval over review findings, verdicts and project notes with strict token
    budgeting (`max_chars`)."""
    now_ts = time.time() if now is None else now
    limit = max(1, min(q.limit, MAX_LIMIT))
    budget = max(200, q.max_chars)
    brain_notes = _brain_notes_for_repo(repo)
    rag_path = _rag_db_path(con)
    try:
        rag = _open_rag(rag_path)
    except (OSError, sqlite3.Error):
        rag = _open_rag(None)
    try:
        _sync(rag, con, brain_notes)
        candidates = _collect_candidates(rag, q)
        scored = [(_score_row(row, rank, q, now_ts), row) for row, rank in candidates]
        scored.sort(key=lambda pair: (-pair[0], -float(pair[1]["created_at"] or 0.0)))
        hits, truncated = _apply_budget(scored, limit=limit, budget=budget)
        return {
            "query": q.query,
            "total_matches": len(scored),
            "truncated": truncated,
            "hits": hits,
        }
    finally:
        with contextlib.suppress(sqlite3.Error):
            rag.close()


def lessons_for_phase(
    con: sqlite3.Connection,
    phase_id: str,
    title: str,
    instructions: str,
    touches: Sequence[str],
    *,
    repo: Path | None = None,
    limit: int = 3,
    max_chars: int = 900,
) -> list[dict[str, Any]]:
    """Retrieve the top-K past review lessons (findings / notes) relevant to `phase_id`'s
    touched files and topic, excluding `phase_id` itself (which already gets `prior_reviews`)."""
    # Filter out catch-all globs like `**` so they don't match every unrelated file in the repo.
    specific_touches = tuple(p for p in touches if p and p not in ("**", "*"))
    topic = f"{title} {instructions[:240]}".strip()
    if not specific_touches and not _fts_or_query(topic):
        return []
    result = search(
        con,
        RagQuery(
            query=topic,
            touches=specific_touches,
            exclude_phase=phase_id,
            limit=limit,
            max_chars=max_chars,
        ),
        repo=repo,
    )
    out: list[dict[str, Any]] = []
    for hit in result["hits"]:
        # Surface actual lessons (findings or notes), not generic approval summaries
        if hit["kind"] == "review" and hit["verdict"] in ("approved", "merged"):
            continue
        out.append(
            {
                "kind": hit["kind"],
                "phase": hit["phase"],
                "severity": hit["severity"],
                "file": hit["file"],
                "title": hit["title"],
                "snippet": hit["snippet"],
            }
        )
    return out
