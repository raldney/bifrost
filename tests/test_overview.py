"""Project discovery and the read-only read model (`bifrost/overview.py`).

Databases are built with the real writer (`core.open_db`) and closed before each read, the way an
idle project looks on disk. Older schemas are the real schema with tables or columns dropped.
"""

import dataclasses
import os
import sqlite3
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.errors import BifrostError


def _git_repo(base: Path, name: str) -> Path:
    repo = base / name
    (repo / ".git").mkdir(parents=True)
    return repo


def _worktree(repo: Path, branch: str) -> str:
    return str(repo / ".claude" / "worktrees" / branch)


def _db(root: Path, folder: str) -> Path:
    db = root / folder / "state.db"
    core.open_db(db).close()
    return db


def _add_phase(
    db: Path,
    phase_id: str,
    *,
    priority: int = 2,
    lane: str | None = None,
    worktree: str | None = None,
) -> None:
    con = core.open_db(db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id,
            title=f"title {phase_id}", instructions="do it", base_branch="main",
            priority=priority, lane=lane,
        )  # fmt: skip
        if worktree is not None:
            con.execute("UPDATE phases SET worktree=? WHERE id=?", (worktree, phase_id))
    finally:
        con.close()


def _connect_agent(
    db: Path, agent: str, *, cwd: str | None = None, now: float | None = None
) -> str:
    con = core.open_db(db)
    try:
        return core.agent_connect(con, agent, pid=os.getpid(), cwd=cwd, client="test", now=now)
    finally:
        con.close()


def _insert_review(db: Path, phase_id: str, *, verdict: str | None = None) -> int:
    con = core.open_db(db)
    try:
        cur = con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, verdict, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (phase_id, "gemini-1", "abc123", "summary", "pytest ok", '["a.py"]', 1, verdict, 1.0),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid
    finally:
        con.close()


def _discover(root: Path, tmp_path: Path) -> list[overview.Project]:
    return overview.discover(root, tmp_path / "no-registry.toml")


_WAL_SIDECARS = ("-wal", "-shm")


def _tree(path: Path) -> set[Path]:
    """Every path except the WAL sidecars, which SQLite creates beside an existing database even
    for a read-only connection (`connect.py` behaves the same way)."""
    return {p for p in path.rglob("*") if not p.name.endswith(_WAL_SIDECARS)}


def _sidecars(path: Path) -> set[Path]:
    return {p for p in path.rglob("*") if p.name.endswith(_WAL_SIDECARS)}


# ── discovery ──────────────────────────────────────────────────────────────────────────────────


def test_discover_lists_folders_with_a_database_and_names_them(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _db(root, "sindipay-1a2b3c4d")
    _db(root, "ponte-0f0f0f0f")
    (root / "empty-aaaaaaaa").mkdir()  # no database: not a project
    (root / "notes.txt").write_text("x")  # a file at the top level: ignored

    projects = _discover(root, tmp_path)

    assert [p.id for p in projects] == ["ponte-0f0f0f0f", "sindipay-1a2b3c4d"]
    assert [p.name for p in projects] == ["ponte", "sindipay"]
    assert all(p.has_db for p in projects)


def test_discover_creates_nothing_when_the_state_root_is_missing(tmp_path: Path) -> None:
    root = tmp_path / "missing"

    assert _discover(root, tmp_path) == []
    assert not root.exists()


def test_default_state_root_is_under_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME")
    _db(tmp_path / ".local" / "state" / "bifrost", "ponte-0f0f0f0f")

    projects = overview.discover(registry=tmp_path / "no-registry.toml")

    assert [p.id for p in projects] == ["ponte-0f0f0f0f"]


# ── repository path recovery ───────────────────────────────────────────────────────────────────


def test_repo_comes_from_the_worktree_path_without_its_suffix(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path, "sindipay")
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(repo, "feat-auth"))

    [project] = _discover(root, tmp_path)

    assert project.repo == repo


def test_repo_falls_back_to_the_agent_cwd_and_walks_up_to_git(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path, "sindipay")
    deep = repo / "src" / "deep"
    deep.mkdir(parents=True)
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _connect_agent(db, "gemini-1", cwd=str(deep))

    [project] = _discover(root, tmp_path)

    assert project.repo == repo


def test_worktree_is_preferred_over_the_agent_cwd(tmp_path: Path) -> None:
    from_worktree = _git_repo(tmp_path, "from-worktree")
    from_cwd = _git_repo(tmp_path, "from-cwd")
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(from_worktree, "feat-a"))
    _connect_agent(db, "gemini-1", cwd=str(from_cwd))

    [project] = _discover(root, tmp_path)

    assert project.repo == from_worktree


def test_repo_is_none_when_the_recovered_path_no_longer_exists(tmp_path: Path) -> None:
    gone = tmp_path / "gone"
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(gone, "feat-a"))

    [project] = _discover(root, tmp_path)

    assert project.repo is None


def test_agent_cwd_without_a_git_ancestor_gives_no_repo(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _connect_agent(db, "gemini-1", cwd=str(loose))

    [project] = _discover(root, tmp_path)

    assert project.repo is None


# ── registry ───────────────────────────────────────────────────────────────────────────────────


def test_registry_path_overrides_the_recovered_one(tmp_path: Path) -> None:
    recovered = _git_repo(tmp_path, "old-place")
    real = _git_repo(tmp_path, "new-place")
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(recovered, "feat-a"))
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.sindipay-1a2b3c4d]\npath = "{real.as_posix()}"\n')

    [project] = overview.discover(root, registry)

    assert project.repo == real


def test_registry_path_that_does_not_exist_is_ignored(tmp_path: Path) -> None:
    recovered = _git_repo(tmp_path, "old-place")
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(recovered, "feat-a"))
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.sindipay-1a2b3c4d]\npath = "{tmp_path / "gone"}"\n')

    [project] = overview.discover(root, registry)

    assert project.repo == recovered


def test_registry_adds_a_project_without_a_database_and_creates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    repo = _git_repo(tmp_path, "extrator")
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.extrator]\npath = "{repo.as_posix()}"\n')

    [project] = overview.discover(root, registry)

    assert project.id == "extrator"
    assert project.has_db is False
    assert project.repo == repo
    assert not (root / "extrator").exists()


def test_invalid_registry_is_refused_with_a_code(tmp_path: Path) -> None:
    registry = tmp_path / "projects.toml"
    registry.write_text("[projects.x\n")

    with pytest.raises(BifrostError) as refused:
        overview.discover(tmp_path / "state", registry)

    assert refused.value.code == "REGISTRY_INVALID"


# ── read-only ──────────────────────────────────────────────────────────────────────────────────


def test_reads_never_create_or_change_files(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path, "sindipay")
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", worktree=_worktree(repo, "feat-a"))
    _insert_review(db, "p-001")
    _connect_agent(db, "gemini-1", cwd=str(repo), now=1000.0)
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.extrator]\npath = "{tmp_path.as_posix()}"\n')
    before = _tree(tmp_path)

    for project in overview.discover(root, registry):
        overview.queue(project)
        overview.pending_reviews(project)
        overview.agents(project)
        overview.events_after(project, 0)

    assert _tree(tmp_path) == before
    assert all(p.with_name("state.db") in before for p in _sidecars(tmp_path))


def test_a_write_through_the_read_connection_fails(tmp_path: Path) -> None:
    db = _db(tmp_path / "state", "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")

    con = overview.open_read_only(db)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            con.execute("UPDATE phases SET title='changed'")
    finally:
        con.close()


def test_read_model_objects_are_frozen(tmp_path: Path) -> None:
    root = tmp_path / "state"
    _db(root, "sindipay-1a2b3c4d")
    [project] = _discover(root, tmp_path)

    with pytest.raises(dataclasses.FrozenInstanceError):
        project.name = "changed"


# ── queue ──────────────────────────────────────────────────────────────────────────────────────


def test_queue_derives_status_and_orders_by_priority_then_id(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", priority=2)
    _add_phase(db, "p-002", priority=1, lane="api")
    _add_phase(db, "p-003", priority=1)
    con = core.open_db(db)
    con.execute("UPDATE phases SET merged_sha='abc', started=1 WHERE id='p-003'")
    con.execute(
        "UPDATE phases SET started=1, claimed_by='codex-1', lease_until=1500.0 WHERE id='p-001'"
    )
    con.close()
    [project] = _discover(root, tmp_path)

    items = overview.queue(project, now=1000.0)

    assert [(i.id, i.status, i.priority, i.lane, i.agent) for i in items] == [
        ("p-002", "OPEN", 1, "api", None),
        ("p-003", "MERGED", 1, None, None),
        ("p-001", "IN_PROGRESS", 2, None, "codex-1"),
    ]


def test_queue_statuses_match_core_status(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001", priority=1)
    _add_phase(db, "p-002", priority=2)
    _insert_review(db, "p-002", verdict="changes_requested")
    [project] = _discover(root, tmp_path)

    con = core.open_db(db)
    expected = [(p["id"], p["status"]) for p in core.status(con, now=1000.0)["phases"]]
    con.close()

    assert [(i.id, i.status) for i in overview.queue(project, now=1000.0)] == expected


def test_expired_lease_shows_as_abandoned(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    con = core.open_db(db)
    con.execute("UPDATE phases SET started=1, lease_until=999.0 WHERE id='p-001'")
    con.close()
    [project] = _discover(root, tmp_path)

    assert [i.status for i in overview.queue(project, now=1000.0)] == ["ABANDONED"]


def test_lease_ending_exactly_now_is_still_in_progress(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    con = core.open_db(db)
    con.execute("UPDATE phases SET started=1, lease_until=1000.0 WHERE id='p-001'")
    con.close()
    [project] = _discover(root, tmp_path)

    assert [i.status for i in overview.queue(project, now=1000.0)] == ["IN_PROGRESS"]


# ── pending reviews ────────────────────────────────────────────────────────────────────────────


def test_pending_reviews_lists_only_reviews_without_a_verdict(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    _add_phase(db, "p-002")
    open_review = _insert_review(db, "p-001")
    _insert_review(db, "p-002", verdict="approved")
    [project] = _discover(root, tmp_path)

    pending = overview.pending_reviews(project, now=1000.0)

    assert [(r.review, r.phase, r.title, r.implemented_by) for r in pending] == [
        (open_review, "p-001", "title p-001", "gemini-1")
    ]


def test_review_with_a_live_claim_is_not_pending(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    review = _insert_review(db, "p-001")
    con = core.open_db(db)
    con.execute(
        "UPDATE reviews SET status='CLAIMED', claimed_by='claude-1', claim_until=1000.0 WHERE id=?",
        (review,),
    )
    con.close()
    [project] = _discover(root, tmp_path)

    assert overview.pending_reviews(project, now=1000.0) == []


def test_review_with_an_expired_claim_is_pending_again(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    review = _insert_review(db, "p-001")
    con = core.open_db(db)
    con.execute(
        "UPDATE reviews SET status='CLAIMED', claimed_by='claude-1', claim_until=999.9 WHERE id=?",
        (review,),
    )
    con.close()
    [project] = _discover(root, tmp_path)

    assert [r.review for r in overview.pending_reviews(project, now=1000.0)] == [review]


# ── agents ─────────────────────────────────────────────────────────────────────────────────────


def test_agents_lists_open_sessions_with_their_last_heartbeat(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    gemini = _connect_agent(db, "gemini-1", now=1000.0)
    codex = _connect_agent(db, "codex-1", now=1000.0)
    con = core.open_db(db)
    core.agent_disconnect(con, codex, now=1005.0)
    core.agent_heartbeat(con, gemini, now=1030.0)
    con.close()
    [project] = _discover(root, tmp_path)

    sessions = overview.agents(project)

    assert [(a.agent, a.session, a.last_seen) for a in sessions] == [("gemini-1", gemini, 1030.0)]


def test_agents_does_not_close_a_session_it_finds_expired(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    session = _connect_agent(db, "gemini-1", now=1000.0)
    [project] = _discover(root, tmp_path)

    assert [a.session for a in overview.agents(project)] == [session]
    raw = sqlite3.connect(db)
    try:
        open_rows = raw.execute("SELECT count(*) FROM agents WHERE ended_at IS NULL").fetchone()
    finally:
        raw.close()
    assert open_rows == (1,)


# ── events ─────────────────────────────────────────────────────────────────────────────────────


def test_events_after_returns_only_newer_events_in_id_order(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _connect_agent(db, "gemini-1", now=1000.0)
    _connect_agent(db, "codex-1", now=1001.0)
    _connect_agent(db, "claude-1", now=1002.0)
    [project] = _discover(root, tmp_path)

    everything = overview.events_after(project, 0)
    after_first = overview.events_after(project, 1)

    assert [e.agent for e in everything] == ["gemini-1", "codex-1", "claude-1"]
    assert [e.id for e in everything] == sorted(e.id for e in everything)
    assert [e.id for e in after_first] == [everything[1].id, everything[2].id]
    assert all(e.kind == "agent_connected" for e in everything)


def test_events_after_the_last_id_is_empty_and_limit_caps_the_batch(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _connect_agent(db, "gemini-1", now=1000.0)
    _connect_agent(db, "codex-1", now=1001.0)
    _connect_agent(db, "claude-1", now=1002.0)
    [project] = _discover(root, tmp_path)
    last = overview.events_after(project, 0)[-1].id

    assert overview.events_after(project, last) == []
    assert len(overview.events_after(project, 0, limit=2)) == 2


# ── older schemas and projects without a database ──────────────────────────────────────────────


def test_database_without_reviews_agents_or_events_reads_as_empty(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    con = core.open_db(db)
    con.executescript("DROP TABLE reviews; DROP TABLE agents; DROP TABLE events;")
    con.close()

    [project] = _discover(root, tmp_path)

    assert overview.queue(project) == []
    assert overview.pending_reviews(project) == []
    assert overview.agents(project) == []
    assert overview.events_after(project, 0) == []


def test_database_missing_only_agents_and_events_still_reads_the_queue(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    con = core.open_db(db)
    con.executescript("DROP TABLE agents; DROP TABLE events;")
    con.close()
    [project] = _discover(root, tmp_path)

    assert [i.id for i in overview.queue(project)] == ["p-001"]
    assert overview.agents(project) == []
    assert overview.events_after(project, 0) == []


def test_queue_is_empty_when_a_needed_column_is_missing(tmp_path: Path) -> None:
    root = tmp_path / "state"
    db = _db(root, "sindipay-1a2b3c4d")
    _add_phase(db, "p-001")
    con = core.open_db(db)
    con.execute("ALTER TABLE phases DROP COLUMN lane")
    con.close()
    [project] = _discover(root, tmp_path)

    assert overview.queue(project) == []


def test_project_without_a_database_reads_as_empty_and_creates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "state"
    root.mkdir()
    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.extrator]\npath = "{tmp_path.as_posix()}"\n')
    [project] = overview.discover(root, registry)

    assert overview.queue(project) == []
    assert overview.pending_reviews(project) == []
    assert overview.agents(project) == []
    assert overview.events_after(project, 0) == []
    assert not (root / "extrator").exists()


def test_default_state_root_follows_xdg_state_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    _db(tmp_path / "xdg" / "bifrost", "alpha-0f0f0f0f")

    projects = overview.discover(registry=tmp_path / "no-registry.toml")

    assert [p.id for p in projects] == ["alpha-0f0f0f0f"]


def test_discover_keeps_legacy_projects_when_xdg_state_home_is_set(monkeypatch, tmp_path):
    monkeypatch.setattr(overview.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(overview.core.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    legacy_db = _db(tmp_path / "home" / ".local" / "state" / "bifrost", "old-11111111")
    xdg_db = _db(tmp_path / "xdg" / "bifrost", "new-22222222")

    projects = overview.discover(registry=tmp_path / "no-registry.toml")

    assert [(p.id, p.db) for p in projects] == [
        ("new-22222222", xdg_db),
        ("old-11111111", legacy_db),
    ]
