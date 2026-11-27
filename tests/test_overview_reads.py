"""Read functions the TUI screens need: recent events, memory facts, verdicts, phase detail.

Databases are built with the real writer (`core.open_db`), then read the way the TUI reads them.
Rows the core does not expose as functions are inserted with plain SQL, as test fixtures.
"""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.errors import BifrostError


def _db(root: Path, folder: str = "alpha-1a2b3c4d") -> Path:
    db = root / folder / "state.db"
    core.open_db(db).close()
    return db


def _project(db: Path, repo: Path | None = None) -> overview.Project:
    return overview.Project(
        id=db.parent.name, name=db.parent.name, db=db, has_db=db.is_file(), repo=repo
    )


def _phase(
    db: Path, phase_id: str, *, lane: str | None = None, blocked_by: tuple[str, ...] = ()
) -> None:
    con = core.open_db(db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id,
            title=f"title {phase_id}", instructions=f"do {phase_id}", base_branch="main",
            lane=lane, touches=["b.py", "a.py"], blocked_by=blocked_by,
        )  # fmt: skip
    finally:
        con.close()


def _sql(db: Path, statement: str, params: tuple[object, ...] = ()) -> int | None:
    con = core.open_db(db)
    try:
        cur = con.execute(statement, params)
        return cur.lastrowid
    finally:
        con.close()


def _review(
    db: Path,
    phase_id: str,
    *,
    verdict: str | None,
    findings: list[dict[str, object]] | None,
    by: str = "gemini-1",
) -> int:
    rid = _sql(
        db,
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, verdict, findings, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            phase_id,
            by,
            "abc123",
            f"summary {phase_id}",
            "pytest ok",
            '["a.py"]',
            1,
            verdict,
            None if findings is None else json.dumps(findings),
            1.0,
        ),
    )
    assert rid is not None
    return rid


def _event(db: Path, kind: str, ref: str) -> None:
    _sql(
        db,
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (1.0, kind, "codex-1", ref, "{}"),
    )


def _tree(path: Path) -> dict[str, bytes]:
    """Every file except the WAL sidecars, which SQLite creates beside an existing database even
    for a read-only connection (the same rule as in `test_overview.py`)."""
    return {
        str(p.relative_to(path)): p.read_bytes()
        for p in path.rglob("*")
        if p.is_file() and not p.name.endswith(("-wal", "-shm"))
    }


# ── recent events ─────────────────────────────────────────────────────────────────────────────


def test_recent_events_is_the_tail_of_the_log_oldest_first(tmp_path: Path) -> None:
    db = _db(tmp_path)
    for n in range(1, 6):
        _event(db, f"kind-{n}", f"ref-{n}")

    tail = overview.recent_events(_project(db), limit=2)

    assert [(e.id, e.kind) for e in tail] == [(4, "kind-4"), (5, "kind-5")]


def test_recent_events_decodes_the_data_column(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _sql(
        db,
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (2.5, "review_decided", "codex-1", "p-1", '{"verdict": "approved"}'),
    )

    (event,) = overview.recent_events(_project(db))

    assert event.data == {"verdict": "approved"}
    assert event.ts == 2.5


def test_recent_events_of_a_missing_database_is_empty_and_creates_nothing(tmp_path: Path) -> None:
    project = _project(tmp_path / "nowhere" / "state.db")

    assert overview.recent_events(project) == []
    assert not (tmp_path / "nowhere").exists()


# ── memory facts ──────────────────────────────────────────────────────────────────────────────


def _memory_file(repo: Path, lines: list[dict[str, object]], name: str = "memory.jsonl") -> None:
    folder = repo / ".bifrost"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("".join(json.dumps(d) + "\n" for d in lines), encoding="utf-8")


def test_memory_facts_is_empty_when_the_repository_path_is_unknown(tmp_path: Path) -> None:
    assert overview.memory_facts(_project(_db(tmp_path), repo=None)) == []


def test_memory_facts_is_empty_without_a_file_and_creates_nothing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    assert overview.memory_facts(_project(_db(tmp_path), repo=repo)) == []
    assert not (repo / ".bifrost").exists()


def test_memory_facts_hides_tombstones_keeps_the_newest_edit_and_sorts_by_tag(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _memory_file(
        repo,
        [
            {"id": "a1", "text": "old", "tag": "ci", "updated_at": 1.0, "deleted": 0},
            {"id": "a1", "text": "new", "tag": "ci", "updated_at": 2.0, "deleted": 0},
            {"id": "b2", "text": "gone", "tag": "ci", "updated_at": 3.0, "deleted": 1},
            {"id": "c3", "text": "general fact", "tag": None, "updated_at": 4.0, "deleted": 0},
        ],
    )

    facts = overview.memory_facts(_project(_db(tmp_path), repo=repo))

    assert [(f.id, f.text, f.tag) for f in facts] == [
        ("c3", "general fact", None),
        ("a1", "new", "ci"),
    ]


def test_a_newer_tombstone_removes_the_fact(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _memory_file(
        repo,
        [
            {"id": "a1", "text": "kept once", "tag": None, "updated_at": 1.0, "deleted": 0},
            {"id": "a1", "text": "kept once", "tag": None, "updated_at": 9.0, "deleted": 1},
        ],
    )

    assert overview.memory_facts(_project(_db(tmp_path), repo=repo)) == []


def test_memory_facts_falls_back_to_the_legacy_file_name(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _memory_file(
        repo,
        [{"id": "a1", "text": "legado", "tag": None, "updated_at": 1.0, "deleted": 0}],
        name="memoria.jsonl",
    )

    assert [f.text for f in overview.memory_facts(_project(_db(tmp_path), repo=repo))] == ["legado"]


def test_memory_facts_refuses_an_invalid_line_with_a_code(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".bifrost").mkdir(parents=True)
    (repo / ".bifrost" / "memory.jsonl").write_text("{not json\n", encoding="utf-8")

    with pytest.raises(BifrostError) as refused:
        overview.memory_facts(_project(_db(tmp_path), repo=repo))

    assert refused.value.code == "MEMORY_INVALID"


# ── verdicts ──────────────────────────────────────────────────────────────────────────────────


def test_latest_verdicts_are_newest_first_and_skip_pending_reviews(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1")
    _phase(db, "p-2")
    _review(db, "p-1", verdict="approved", findings=None)
    _review(db, "p-2", verdict=None, findings=None)
    returned = _review(
        db,
        "p-2",
        verdict="changes_requested",
        findings=[
            {
                "severity": "BLOCKER",
                "file": "a.py",
                "line": 3,
                "problem": "breaks",
                "expected": "x",
            },
            {"file": "b.py", "line": 9, "problem": "MINOR: naming"},
        ],
    )

    verdicts = overview.latest_verdicts(_project(db))

    assert [v.review for v in verdicts] == [returned, 1]
    assert [v.verdict for v in verdicts] == ["changes_requested", "approved"]
    assert [f.severity for f in verdicts[0].findings] == ["BLOCKER", "MINOR"]
    assert verdicts[0].findings[0].where == "a.py:3"
    assert verdicts[0].findings[0].problem == "breaks"


def test_latest_verdicts_respects_the_limit(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1")
    for _ in range(3):
        _review(db, "p-1", verdict="approved", findings=None)

    assert len(overview.latest_verdicts(_project(db), limit=2)) == 2


def test_a_verdict_names_its_author_and_its_reviewer(tmp_path: Path) -> None:
    """Regression: the BY column showed the author, so 'approved ... claude-2' read as a
    self-approval. The author (implemented_by) and the reviewer (claimed_by) are both kept."""
    db = _db(tmp_path)
    _phase(db, "holerite-h16")
    rid = _review(db, "holerite-h16", verdict="approved", findings=None, by="claude-2")
    _sql(db, "UPDATE reviews SET claimed_by=? WHERE id=?", ("claude-4", rid))

    [verdict] = overview.latest_verdicts(_project(db))

    assert verdict.implemented_by == "claude-2"
    assert verdict.reviewer == "claude-4"


def test_the_reviewer_falls_back_to_the_decision_event_when_the_claim_is_gone(
    tmp_path: Path,
) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1")
    rid = _review(db, "p-1", verdict="approved", findings=None, by="claude-2")
    _sql(
        db,
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (
            1.0,
            "review_decided",
            "claude-4",
            "p-1",
            json.dumps({"review": rid, "verdict": "approved"}),
        ),
    )

    [verdict] = overview.latest_verdicts(_project(db))

    assert verdict.reviewer == "claude-4"


def test_a_verdict_with_no_recorded_reviewer_has_none(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1")
    _review(db, "p-1", verdict="approved", findings=None, by="claude-2")

    [verdict] = overview.latest_verdicts(_project(db))

    assert verdict.reviewer is None


def test_a_verdict_is_superseded_by_a_newer_review_of_its_phase(tmp_path: Path) -> None:
    """Regression: review 111 (approved) stayed live after review 112 (changes requested) of the
    same phase. Only the newest review of each phase is current; a pending newer one counts too."""
    db = _db(tmp_path)
    _phase(db, "p-1")
    _phase(db, "p-2")
    first = _review(db, "p-1", verdict="approved", findings=None)
    second = _review(db, "p-1", verdict="changes_requested", findings=None)
    other = _review(db, "p-2", verdict="approved", findings=None)
    _review(db, "p-2", verdict=None, findings=None)  # pending, and the newest of p-2

    verdicts = {v.review: v.superseded for v in overview.latest_verdicts(_project(db))}

    assert verdicts == {second: False, first: True, other: True}


def test_superseded_is_a_review_older_than_the_newest_of_its_phase() -> None:
    newest = {"p-1": 112, "p-2": 113}

    assert overview.is_superseded(111, "p-1", newest)
    assert not overview.is_superseded(112, "p-1", newest)
    assert not overview.is_superseded(113, "p-2", newest)


# ── phase detail ──────────────────────────────────────────────────────────────────────────────


def test_phase_detail_has_the_card_and_the_last_review(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1", lane="api")
    _phase(db, "p-2", lane="core", blocked_by=["p-1"])
    _review(db, "p-2", verdict="approved", findings=None)
    _review(
        db,
        "p-2",
        verdict="changes_requested",
        findings=[
            {"severity": "MAJOR", "file": "a.py", "line": 1, "problem": "p", "expected": "e"}
        ],
    )

    detail = overview.phase_detail(_project(db), "p-2", now=1000.0)

    assert detail.title == "title p-2"
    assert detail.status == "CHANGES_REQUESTED"
    assert detail.lane == "core"
    assert detail.touches == ("a.py", "b.py")
    assert detail.blocked_by == ("p-1",)
    assert detail.instructions == "do p-2"
    assert detail.last_review is not None
    assert detail.last_review.verdict == "changes_requested"
    assert detail.last_review.implemented_by == "gemini-1"
    assert detail.last_review.summary == "summary p-2"
    assert [f.severity for f in detail.last_review.findings] == ["MAJOR"]


def test_phase_detail_without_a_review_has_no_last_review(tmp_path: Path) -> None:
    db = _db(tmp_path)
    _phase(db, "p-1")

    detail = overview.phase_detail(_project(db), "p-1", now=1000.0)

    assert detail.status == "OPEN"
    assert detail.last_review is None
    assert detail.blocked_by == ()


def test_phase_detail_of_an_unknown_phase_is_refused(tmp_path: Path) -> None:
    db = _db(tmp_path)

    with pytest.raises(BifrostError) as refused:
        overview.phase_detail(_project(db), "p-404")

    assert refused.value.code == "PHASE_NOT_FOUND"


def test_phase_detail_of_an_uninitialized_project_is_refused(tmp_path: Path) -> None:
    project = _project(tmp_path / "nowhere" / "state.db")

    with pytest.raises(BifrostError) as refused:
        overview.phase_detail(project, "p-1")

    assert refused.value.code == "NOT_INITIALIZED"
    assert not (tmp_path / "nowhere").exists()


# ── reads never write, and a corrupt database is an error, not a crash ───────────────────────


def test_the_new_reads_leave_the_database_and_the_repository_untouched(tmp_path: Path) -> None:
    db = _db(tmp_path)
    repo = tmp_path / "repo"
    _phase(db, "p-1")
    _review(db, "p-1", verdict="approved", findings=None)
    _event(db, "phase_started", "p-1")
    _memory_file(repo, [{"id": "a1", "text": "t", "tag": None, "updated_at": 1.0, "deleted": 0}])
    project = _project(db, repo=repo)
    before = _tree(tmp_path)
    digest = hashlib.sha256(db.read_bytes()).hexdigest()

    overview.recent_events(project)
    overview.memory_facts(project)
    overview.latest_verdicts(project)
    overview.phase_detail(project, "p-1", now=1000.0)

    assert _tree(tmp_path) == before
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest


def test_a_corrupt_database_has_no_repo_and_its_reads_raise_a_sqlite_error(tmp_path: Path) -> None:
    folder = tmp_path / "broken-0a1b2c3d"
    folder.mkdir()
    (folder / "state.db").write_bytes(b"this is not a sqlite database" * 40)

    (project,) = overview.discover(tmp_path, tmp_path / "none.toml")

    assert project.repo is None
    with pytest.raises(sqlite3.DatabaseError):
        overview.queue(project)


def test_a_repaired_superseded_review_is_not_listed_and_does_not_supersede_a_verdict(
    tmp_path: Path,
) -> None:
    """core.repair_open_reviews marks an older open review with verdict='superseded'. It is not a
    decision: it is not listed, and it does not make a real approved verdict look superseded."""
    db = _db(tmp_path)
    _phase(db, "p-1")
    approved = _review(db, "p-1", verdict="approved", findings=None)
    _review(db, "p-1", verdict="superseded", findings=None)

    verdicts = overview.latest_verdicts(_project(db))

    assert [v.review for v in verdicts] == [approved]
    assert verdicts[0].superseded is False
