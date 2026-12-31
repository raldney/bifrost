"""brain-2: standalone FTS5 index, incremental reindex, recall, supersedes, rate limit, dedup."""

import hashlib
import os
import sqlite3
import subprocess
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bifrost import brain
from bifrost.brain import config as brain_config
from bifrost.brain import git as brain_git
from bifrost.brain import index as brain_index
from bifrost.brain.index import SearchQuery
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git

T0 = datetime(2026, 11, 25, 20, 0, 0)
T0_TS = T0.replace(tzinfo=UTC).timestamp()


def note_text(
    title: str, body: str = "corpo", *, nid: str = "aaaa1111", project: str = "alpha", **over: str
) -> str:
    meta: dict[str, brain.Value] = {
        "id": nid,
        "title": title,
        "project": project,
        "kind": "decision",
        "status": "active",
        "date": "2026-11-25",
        "created": "2026-11-25T20:00:00",
        "author": "agent-a",
        "tags": [],
    }
    meta.update(over)
    return f"{brain.dump_frontmatter(meta)}\n# {title}\n\n{body}\n"


def put(vault: Path, rel: str, text: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def find(vault: Path, query: str, project: str | None = "alpha", **kw: object) -> list[str]:
    q = SearchQuery(query, project, **kw)  # type: ignore[arg-type]
    return [h.path for h in brain_index.search(vault, q, T0_TS)]


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    path = tmp_path / "vault"
    brain.init_vault(path)
    return path


def db_rows(vault: Path, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(vault / ".brain" / "index.db") as conn:
        return conn.execute(sql).fetchall()


# ---------------------------------------------------------------- search and sanitization


def test_diacritic_insensitive_search_both_directions(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("Decisão sobre cache"))
    brain_index.reindex(vault, T0_TS)
    assert find(vault, "decisao") == ["projects/alpha/a.md"]
    assert find(vault, "decisão") == ["projects/alpha/a.md"]


@pytest.mark.parametrize("query", ["ut-04", "C++", "no-ff", "a:b", '"unmatched', "it's \"", "***"])
def test_punctuation_queries_never_raise(vault: Path, query: str) -> None:
    put(vault, "projects/alpha/a.md", note_text("ut-04 no-ff C++ a:b"))
    brain_index.reindex(vault, T0_TS)
    brain_index.search(vault, SearchQuery(query, "alpha"), T0_TS)


def test_punctuated_token_matches_its_parts(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("regra no-ff obrigatória"))
    brain_index.reindex(vault, T0_TS)
    assert find(vault, "no-ff") == ["projects/alpha/a.md"]


def test_project_and_kind_are_sql_filters_not_match_terms(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache redis", nid="a1"))
    put(vault, "projects/beta/b.md", note_text("cache redis", nid="b1", project="beta"))
    put(vault, "projects/alpha/c.md", note_text("cache lru", nid="c1", kind="pitfall"))
    brain_index.reindex(vault, T0_TS)
    assert find(vault, "cache") == ["projects/alpha/a.md", "projects/alpha/c.md"] or set(
        find(vault, "cache")
    ) == {"projects/alpha/a.md", "projects/alpha/c.md"}
    assert find(vault, "cache", kind="pitfall") == ["projects/alpha/c.md"]
    assert set(find(vault, "cache", project=None)) == {
        "projects/alpha/a.md",
        "projects/beta/b.md",
        "projects/alpha/c.md",
    }


def test_empty_query_lists_recent_notes_newest_first(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("velha", nid="o1", created="2026-11-20T10:00:00"))
    put(vault, "projects/alpha/new.md", note_text("nova", nid="n1", created="2026-11-25T10:00:00"))
    brain_index.reindex(vault, T0_TS)
    assert find(vault, "") == ["projects/alpha/new.md", "projects/alpha/old.md"]


def test_limit_is_clamped_to_1_20(vault: Path) -> None:
    for i in range(25):
        put(vault, f"projects/alpha/n{i}.md", note_text("cache", nid=f"id{i:02d}"))
    brain_index.reindex(vault, T0_TS)
    assert len(find(vault, "cache", limit=500)) == 20
    assert len(find(vault, "cache", limit=0)) == 1


# ---------------------------------------------------------------- duplicates, rename, delete


def test_duplicate_id_keeps_both_paths_and_does_not_thrash(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = note_text("cache", nid="dup00001")
    put(vault, "projects/alpha/a.md", text)
    put(vault, "projects/alpha/copy.md", text)
    first = brain_index.reindex(vault, T0_TS)
    assert first.indexed == 2
    assert sorted(find(vault, "cache")) == ["projects/alpha/a.md", "projects/alpha/copy.md"]
    second = brain_index.reindex(vault, T0_TS + 1)
    assert (second.indexed, second.unchanged) == (0, 2)
    assert brain_index.diagnostics(vault).duplicate_ids == {
        "dup00001": ["projects/alpha/a.md", "projects/alpha/copy.md"]
    }


def test_rename_and_delete_sync_and_fts_integrity(vault: Path) -> None:
    a = put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    put(vault, "projects/alpha/b.md", note_text("pitfall", nid="b1"))
    brain_index.reindex(vault, T0_TS)
    a.rename(vault / "projects/alpha/renamed.md")
    (vault / "projects/alpha/b.md").unlink()
    stats = brain_index.reindex(vault, T0_TS + 10)
    assert stats.removed == 2
    assert find(vault, "cache") == ["projects/alpha/renamed.md"]
    assert find(vault, "pitfall") == []
    assert db_rows(vault, "SELECT path FROM notes") == [("projects/alpha/renamed.md",)]
    assert db_rows(vault, "SELECT path FROM notes_fts") == [("projects/alpha/renamed.md",)]
    with sqlite3.connect(vault / ".brain" / "index.db") as conn:
        conn.execute("INSERT INTO notes_fts(notes_fts) VALUES('integrity-check')")


def test_edit_of_a_note_reindexes_and_replaces_fts_row(vault: Path) -> None:
    path = put(vault, "projects/alpha/a.md", note_text("cache", "antigo", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    path.write_text(note_text("cache", "novissimo conteudo", nid="a1"), encoding="utf-8")
    brain_index.reindex(vault, T0_TS + 10)
    assert find(vault, "novissimo") == ["projects/alpha/a.md"]
    assert find(vault, "antigo") == []
    assert db_rows(vault, "SELECT count(*) FROM notes_fts") == [(1,)]


def test_unchanged_file_is_not_read_again(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache"))
    brain_index.reindex(vault, T0_TS)

    def boom(path: Path) -> str:
        raise AssertionError(f"re-read {path}")

    monkeypatch.setattr(brain_index, "read_nofollow", boom)
    assert brain_index.reindex(vault, T0_TS + 1).unchanged == 1


# ---------------------------------------------------------------- what gets indexed


def test_human_notes_without_frontmatter_or_id_are_indexed(vault: Path) -> None:
    put(vault, "projects/alpha/ideias.md", "# Minhas ideias\n\nusar sqlite\n")
    put(vault, "inbox/solto.md", "texto livre sem titulo\n")
    brain_index.reindex(vault, T0_TS)
    rows = db_rows(vault, "SELECT path, id, project, kind, title, source FROM notes ORDER BY path")
    sha = lambda rel: hashlib.sha1(rel.encode()).hexdigest()[:8]  # noqa: E731
    assert rows == [
        ("inbox/solto.md", sha("inbox/solto.md"), "inbox", "note", "solto", "human"),
        (
            "projects/alpha/ideias.md",
            sha("projects/alpha/ideias.md"),
            "alpha",
            "note",
            "Minhas ideias",
            "human",
        ),
    ]
    assert find(vault, "sqlite") == ["projects/alpha/ideias.md"]


def test_project_comes_from_path_not_from_forged_frontmatter(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", project="beta"))
    brain_index.reindex(vault, T0_TS)
    assert db_rows(vault, "SELECT project FROM notes") == [("alpha",)]


def test_symlinks_folder_notes_tmp_and_big_files_are_skipped(vault: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(note_text("segredo externo", nid="ext"), encoding="utf-8")
    other = tmp_path / "otherdir"
    other.mkdir()
    (other / "x.md").write_text(note_text("em dir link", nid="lnk"), encoding="utf-8")
    put(vault, "projects/alpha/ok.md", note_text("ok", nid="ok"))
    (vault / "projects/alpha/link.md").symlink_to(outside)
    (vault / "projects/linked").symlink_to(other)
    put(vault, "projects/alpha/alpha.md", "# alpha\n")
    put(vault, "projects/alpha/.tmp.1.abcd", note_text("tmp", nid="tmp"))
    put(vault, "projects/alpha/.tmp.2.md", note_text("tmp2", nid="tmp2"))
    put(vault, "projects/alpha/big.md", "x" * (1024 * 1024 + 1))
    put(vault, "projects/alpha/edge.md", "y" * (1024 * 1024))
    stats = brain_index.reindex(vault, T0_TS)
    paths = {r[0] for r in db_rows(vault, "SELECT path FROM notes")}
    assert paths == {"projects/alpha/ok.md", "projects/alpha/edge.md"}
    assert (stats.indexed, stats.skipped) == (2, 0)


def test_symlinked_index_db_is_refused(vault: Path, tmp_path: Path) -> None:
    (vault / ".brain" / "index.db").symlink_to(tmp_path / "elsewhere.db")
    with pytest.raises(BifrostError) as exc:
        brain_index.reindex(vault, T0_TS)
    assert exc.value.code == "BRAIN_PATH_UNSAFE"


def test_index_db_is_created_private_with_wal(vault: Path) -> None:
    brain_index.reindex(vault, T0_TS)
    db = vault / ".brain" / "index.db"
    assert db.stat().st_mode & 0o777 == 0o600
    assert db_rows(vault, "PRAGMA journal_mode") == [("wal",)]


# ---------------------------------------------------------------- effective status


def test_newer_active_note_makes_older_superseded_without_touching_it(vault: Path) -> None:
    old = put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    before = old.read_bytes()
    put(
        vault,
        "projects/alpha/new.md",
        note_text("cache v2", nid="new00001", supersedes_id="old00001"),
    )
    brain_index.reindex(vault, T0_TS)
    status = {
        h.id: h.status
        for h in brain_index.search(vault, SearchQuery("cache", "alpha", status=None), T0_TS)
    }
    assert status == {"old00001": "superseded", "new00001": "active"}
    assert old.read_bytes() == before


def test_superseded_by_a_note_in_another_project_does_not_count(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    put(
        vault,
        "projects/beta/new.md",
        note_text("cache v2", nid="new00001", project="beta", supersedes_id="old00001"),
    )
    brain_index.reindex(vault, T0_TS)
    hit = brain_index.get_note(vault, "old00001", "alpha", T0_TS)
    assert hit is not None and hit.status == "active"


def test_own_status_superseded_is_reported(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("cache", nid="o1", status="superseded"))
    brain_index.reindex(vault, T0_TS)
    hit = brain_index.get_note(vault, "o1", "alpha", T0_TS)
    assert hit is not None and hit.status == "superseded"


def test_inactive_superseder_does_not_supersede(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    put(
        vault,
        "projects/alpha/new.md",
        note_text("cache v2", nid="new00001", status="draft", supersedes_id="old00001"),
    )
    brain_index.reindex(vault, T0_TS)
    hit = brain_index.get_note(vault, "old00001", "alpha", T0_TS)
    assert hit is not None and hit.status == "active"


# ---------------------------------------------------------------- reindex gate (5 s) and lock


def test_search_reindexes_only_after_5_seconds(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("primeiro", nid="a1"))
    assert find(vault, "primeiro") == ["projects/alpha/a.md"]  # first call indexes (no meta yet)
    put(vault, "projects/alpha/b.md", note_text("segundo", nid="b1"))
    q = SearchQuery("segundo", "alpha")
    assert brain_index.search(vault, q, T0_TS + 4.99) == []
    assert [h.id for h in brain_index.search(vault, q, T0_TS + 5.0)] == ["b1"]


def test_gate_is_measured_from_the_last_reindex(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("primeiro", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    put(vault, "projects/alpha/b.md", note_text("segundo", nid="b1"))
    brain_index.search(vault, SearchQuery("x", "alpha"), T0_TS + 5.0)  # reindexes, resets clock
    put(vault, "projects/alpha/c.md", note_text("terceiro", nid="c1"))
    assert brain_index.search(vault, SearchQuery("terceiro", "alpha"), T0_TS + 9.0) == []


def test_search_skips_reindex_while_a_writer_holds_the_lock(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("primeiro", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    put(vault, "projects/alpha/b.md", note_text("segundo", nid="b1"))
    q = SearchQuery("segundo", "alpha")
    with brain_git.vault_lock(vault):
        assert brain_index.search(vault, q, T0_TS + 60) == []
    assert [h.id for h in brain_index.search(vault, q, T0_TS + 61)] == ["b1"]


# ---------------------------------------------------------------- corrupt database recovery


def corrupt(vault: Path) -> None:
    db = vault / ".brain" / "index.db"
    db.write_bytes(os.urandom(8192))
    for suffix in ("-wal", "-shm"):
        (vault / ".brain" / f"index.db{suffix}").unlink(missing_ok=True)


def test_corrupt_index_is_rebuilt_with_zero_data_loss(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    put(vault, "inbox/h.md", "humano cache\n")
    brain_index.reindex(vault, T0_TS)
    before = db_rows(vault, "SELECT path, id, title, body FROM notes ORDER BY path")
    corrupt(vault)
    assert find(vault, "cache", project=None) == ["projects/alpha/a.md", "inbox/h.md"] or set(
        find(vault, "cache", project=None)
    ) == {"projects/alpha/a.md", "inbox/h.md"}
    assert db_rows(vault, "SELECT path, id, title, body FROM notes ORDER BY path") == before
    assert not (vault / ".brain" / "index.db.tmp").exists()
    assert (vault / ".brain" / "index.db").stat().st_mode & 0o777 == 0o600


def test_corrupt_recovery_holds_the_exclusive_vault_lock(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    corrupt(vault)
    taken: list[bool] = []
    real = brain_git.vault_lock

    def spy(v: Path, timeout_s: float = brain_git.LOCK_TIMEOUT_S):  # type: ignore[no-untyped-def]
        taken.append(True)
        return real(v, timeout_s)

    monkeypatch.setattr(brain_git, "vault_lock", spy)
    assert find(vault, "cache") == ["projects/alpha/a.md"]
    assert taken == [True]


def test_recovery_ignores_a_stale_wal_file(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    (vault / ".brain" / "index.db").write_bytes(os.urandom(8192))
    (vault / ".brain" / "index.db-wal").write_bytes(os.urandom(4096))
    assert find(vault, "cache") == ["projects/alpha/a.md"]
    assert db_rows(vault, "PRAGMA integrity_check") == [("ok",)]


def test_rebuild_discards_leftover_wal_and_shm_of_the_old_database(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    brain_dir = vault / ".brain"
    (brain_dir / "index.db-wal").write_bytes(b"stale wal")
    (brain_dir / "index.db-shm").write_bytes(b"stale shm")
    brain_index._rebuild(vault, locked=False, now_ts=T0_TS)  # pyright: ignore[reportPrivateUsage]
    assert not (brain_dir / "index.db-wal").exists()
    assert not (brain_dir / "index.db-shm").exists()
    assert find(vault, "cache") == ["projects/alpha/a.md"]


def test_lock_contention_is_not_mistaken_for_corruption(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain_index.reindex(vault, T0_TS)
    rebuilt: list[bool] = []
    monkeypatch.setattr(brain_index, "_rebuild", lambda *a, **k: rebuilt.append(True))

    def busy(conn: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError):
        brain_index.with_index(vault, busy, T0_TS)
    assert rebuilt == []


def test_real_corruption_error_triggers_exactly_one_rebuild(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    calls: list[int] = []

    def flaky(conn: sqlite3.Connection) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.DatabaseError("database disk image is malformed")
        return int(conn.execute("SELECT count(*) FROM notes").fetchone()[0])

    assert brain_index.with_index(vault, flaky, T0_TS) == 1
    assert len(calls) == 2


# ---------------------------------------------------------------- recent titles and digest


def test_recent_titles_are_active_newest_first_and_project_scoped(vault: Path) -> None:
    put(vault, "projects/alpha/1.md", note_text("um", nid="i1", created="2026-11-20T10:00:00"))
    put(vault, "projects/alpha/2.md", note_text("dois", nid="i2", created="2026-11-21T10:00:00"))
    put(
        vault,
        "projects/alpha/3.md",
        note_text("tres", nid="i3", created="2026-11-22T10:00:00", supersedes_id="i1"),
    )
    put(vault, "projects/beta/4.md", note_text("quatro", nid="i4", project="beta"))
    assert brain_index.recent_titles(vault, "alpha", 5, T0_TS) == ["tres", "dois"]
    assert brain_index.recent_titles(vault, "alpha", 1, T0_TS) == ["tres"]


def test_digest_window_is_in_days_and_chronological(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("velha", nid="a1", created="2026-11-10T10:00:00"))
    put(vault, "projects/alpha/b.md", note_text("meio", nid="b1", created="2026-11-17T10:00:00"))
    put(vault, "projects/alpha/c.md", note_text("nova", nid="c1", created="2026-11-24T10:00:00"))
    hits = brain_index.digest(vault, "alpha", 7, T0_TS)
    assert [h.title for h in hits] == ["nova"]
    put(vault, "projects/alpha/d.md", note_text("borda", nid="d1", created="2026-11-18T20:00:00"))
    brain_index.reindex(vault, T0_TS)
    assert [h.title for h in brain_index.digest(vault, "alpha", 7, T0_TS)] == ["borda", "nova"]
    assert [h.title for h in brain_index.digest(vault, "alpha", 10, T0_TS)] == [
        "meio",
        "borda",
        "nova",
    ]


# ---------------------------------------------------------------- diagnostics


def test_diagnostics_clean_vault(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    git(vault, "add", "-A")
    git(vault, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    brain_index.reindex(vault, T0_TS)
    diag = brain_index.diagnostics(vault)
    assert (diag.duplicate_ids, diag.untracked, diag.index_readable) == ({}, [], True)


def test_diagnostics_reports_untracked_md_files(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    brain_index.reindex(vault, T0_TS)
    assert brain_index.diagnostics(vault).untracked == ["projects/alpha/a.md"]


def test_diagnostics_reports_unreadable_index_without_repairing_it(vault: Path) -> None:
    brain_index.reindex(vault, T0_TS)
    corrupt(vault)
    diag = brain_index.diagnostics(vault)
    assert diag.index_readable is False and diag.index_error
    assert (vault / ".brain" / "index.db").stat().st_size == 8192


def test_diagnostics_missing_index_is_reported(vault: Path) -> None:
    diag = brain_index.diagnostics(vault)
    assert diag.index_readable is False


# ---------------------------------------------------------------- domain API: repo + config


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git(path, "config", "user.email", "t@t")
    git(path, "config", "user.name", "t")
    commit_file(path, "README.md", "base\n", "base")
    return path


def configure(vault: Path, *, cross: bool = False) -> None:
    path = brain_config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f'[brain]\nvault_path = "{vault}"\nauto_commit = false\n'
        f"allow_cross_project_recall = {str(cross).lower()}\n"
    )


@pytest.fixture
def world(tmp_path: Path, vault: Path) -> tuple[Path, Path, Path]:
    """(vault, repo alpha, repo beta) with the user config pointing to the vault."""
    configure(vault)
    return vault, make_repo(tmp_path / "alpha"), make_repo(tmp_path / "beta")


def draft(title: str = "Use LRU cache", body: str = "Because.", **over: object) -> brain.NoteDraft:
    base: dict[str, object] = {"kind": "decision", "title": title, "body": body, "author": "ag"}
    base.update(over)
    return brain.NoteDraft(**base)  # type: ignore[arg-type]


def code_of(exc: pytest.ExceptionInfo[BifrostError]) -> str:
    return exc.value.code


def seed_beta(vault: Path, beta: Path) -> brain.NoteResult:
    return brain.journal_note(beta, draft("segredo da beta", "so a beta ve"), now=T0)


def test_recall_note_id_is_scoped_to_the_current_project(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    note = seed_beta(vault, beta)
    with pytest.raises(BifrostError) as exc:
        brain.recall(alpha, brain.RecallQuery(note_id=note.note_id), now=T0)
    assert code_of(exc) == "BRAIN_NOTE_NOT_FOUND"
    found = brain.recall(beta, brain.RecallQuery(note_id=note.note_id), now=T0)
    assert found.note is not None and found.note.id == note.note_id
    assert found.cross_project is False


def test_unknown_and_out_of_scope_ids_are_indistinguishable(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    note = seed_beta(vault, beta)
    messages: list[str] = []
    for nid in (note.note_id, "nope0000"):
        with pytest.raises(BifrostError) as exc:
            brain.recall(alpha, brain.RecallQuery(note_id=nid), now=T0)
        messages.append(f"{exc.value.code}")
    assert messages == ["BRAIN_NOTE_NOT_FOUND", "BRAIN_NOTE_NOT_FOUND"]


def test_all_projects_fails_closed_unless_opted_in(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    note = seed_beta(vault, beta)
    for q in (
        brain.RecallQuery(note_id=note.note_id, all_projects=True),
        brain.RecallQuery("segredo", all_projects=True),
    ):
        with pytest.raises(BifrostError) as exc:
            brain.recall(alpha, q, now=T0)
        assert code_of(exc) == "BRAIN_CROSS_PROJECT_DISABLED"


def test_opt_in_alone_does_not_open_note_id_across_projects(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    configure(vault, cross=True)
    note = seed_beta(vault, beta)
    with pytest.raises(BifrostError) as exc:
        brain.recall(alpha, brain.RecallQuery(note_id=note.note_id), now=T0)
    assert code_of(exc) == "BRAIN_NOTE_NOT_FOUND"


def test_opt_in_plus_all_projects_reads_across_projects(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    configure(vault, cross=True)
    note = seed_beta(vault, beta)
    got = brain.recall(alpha, brain.RecallQuery(note_id=note.note_id, all_projects=True), now=T0)
    assert got.note is not None and got.cross_project is True
    hits = brain.recall(alpha, brain.RecallQuery("segredo", all_projects=True), now=T0)
    assert [h.id for h in hits.hits] == [note.note_id] and hits.cross_project is True


def test_search_is_scoped_to_the_current_project(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    seed_beta(vault, beta)
    mine = brain.journal_note(alpha, draft("cache da alpha"), now=T0)
    got = brain.recall(alpha, brain.RecallQuery("cache"), now=T0 + timedelta(seconds=10))
    assert [h.id for h in got.hits] == [mine.note_id]
    assert brain.recall(alpha, brain.RecallQuery("segredo"), now=T0).hits == ()


def test_recall_kind_filter(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    brain.journal_note(alpha, draft("cache um", kind="pitfall"), now=T0)
    brain.journal_note(alpha, draft("cache dois", kind="decision"), now=T0)
    got = brain.recall(alpha, brain.RecallQuery("cache", kind="pitfall"), now=T0)
    assert [h.title for h in got.hits] == ["cache um"]


def test_prime_titles_and_digest_use_current_project(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    seed_beta(vault, beta)
    brain.journal_note(alpha, draft("minha decisao"), now=T0)
    assert brain.recent_titles(alpha, 5, now=T0) == ["minha decisao"]
    assert [h.title for h in brain.digest(alpha, 7, now=T0)] == ["minha decisao"]
    with pytest.raises(BifrostError) as exc:
        brain.digest(alpha, 7, "beta", now=T0)
    assert code_of(exc) == "BRAIN_CROSS_PROJECT_DISABLED"


# ---------------------------------------------------------------- rate limit and dedup


def write(repo: Path, i: int, when: datetime, author: str = "ag") -> brain.NoteResult:
    return brain.journal_note(repo, draft(f"titulo {i}", f"corpo {i}", author=author), now=when)


def test_eleventh_write_within_a_minute_is_rate_limited(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    for i in range(10):
        write(alpha, i, T0 + timedelta(seconds=i))
    with pytest.raises(BifrostError) as exc:
        write(alpha, 10, T0 + timedelta(seconds=10))
    assert code_of(exc) == "BRAIN_RATE_LIMITED"
    assert len(list((world[0] / "projects" / "alpha").glob("2026-*.md"))) == 10


def test_minute_window_boundary(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    for i in range(10):
        write(alpha, i, T0)
    with pytest.raises(BifrostError):
        write(alpha, 10, T0 + timedelta(seconds=59, milliseconds=900))
    write(alpha, 11, T0 + timedelta(seconds=60))


def test_rate_limit_is_per_author(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    for i in range(10):
        write(alpha, i, T0)
    write(alpha, 10, T0, author="other")


def test_hourly_limit_of_50(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    for i in range(50):
        write(alpha, i, T0 + timedelta(seconds=61 * i))
    with pytest.raises(BifrostError) as exc:
        write(alpha, 50, T0 + timedelta(seconds=61 * 50 - 100))
    assert code_of(exc) == "BRAIN_RATE_LIMITED"
    write(alpha, 51, T0 + timedelta(seconds=3600 + 1))


def test_identical_write_within_five_minutes_deduplicates(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    first = brain.journal_note(alpha, draft(), now=T0)
    again = brain.journal_note(alpha, draft(), now=T0 + timedelta(seconds=299))
    assert again.deduplicated and again.path == first.path and again.note_id == first.note_id
    assert not first.deduplicated
    assert len(list((vault / "projects" / "alpha").glob("2026-*.md"))) == 1


def test_identical_write_after_five_minutes_is_a_new_note(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    first = brain.journal_note(alpha, draft(), now=T0)
    later = brain.journal_note(alpha, draft(), now=T0 + timedelta(seconds=300))
    assert not later.deduplicated and later.path != first.path


def test_dedup_needs_same_title_and_same_body(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    first = brain.journal_note(alpha, draft("t", "b"), now=T0)
    assert brain.journal_note(alpha, draft("t", "outro"), now=T0).path != first.path
    assert brain.journal_note(alpha, draft("outro", "b"), now=T0).path != first.path


def test_dedup_does_not_cross_projects(world: tuple[Path, Path, Path]) -> None:
    _, alpha, beta = world
    a = brain.journal_note(alpha, draft(), now=T0)
    b = brain.journal_note(beta, draft(), now=T0)
    assert a.path != b.path and not b.deduplicated


def test_dedup_does_not_consume_rate_budget(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    for _ in range(30):
        brain.journal_note(alpha, draft(), now=T0)
    for i in range(9):
        write(alpha, i, T0)


# ---------------------------------------------------------------- supersedes


def test_supersedes_marks_old_note_and_never_edits_it(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    old = brain.journal_note(alpha, draft("cache v1"), now=T0)
    old_file = vault / old.path
    before = old_file.read_bytes()
    new = brain.journal_note(
        alpha, draft("cache v2", "novo", supersedes=old.note_id), now=T0 + timedelta(seconds=1)
    )
    assert old_file.read_bytes() == before
    got = brain.recall(alpha, brain.RecallQuery("cache"), now=T0 + timedelta(seconds=2))
    assert {h.id: h.status for h in got.hits} == {new.note_id: "active"}
    assert f'supersedes_id: "{old.note_id}"' in (vault / new.path).read_text() or (
        f"supersedes_id: {old.note_id}" in (vault / new.path).read_text()
    )


def test_supersedes_unknown_id_is_rejected_and_writes_nothing(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, _ = world
    with pytest.raises(BifrostError) as exc:
        brain.journal_note(alpha, draft(supersedes="zzzz0000"), now=T0)
    assert code_of(exc) == "BRAIN_SUPERSEDES_NOT_FOUND"
    assert not list((vault / "projects").glob("alpha/2026-*.md"))


def test_supersedes_target_from_another_project_is_rejected(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    other = seed_beta(vault, beta)
    with pytest.raises(BifrostError) as exc:
        brain.journal_note(alpha, draft(supersedes=other.note_id), now=T0)
    assert code_of(exc) == "BRAIN_SUPERSEDES_NOT_FOUND"


# ---------------------------------------------------------------- write path keeps the index fresh


def test_journal_note_is_immediately_searchable_and_listed_in_index(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, _ = world
    res = brain.journal_note(alpha, draft("decisão nova"), now=T0)
    rows = db_rows(vault, "SELECT id, path, author, project FROM notes")
    assert rows == [(res.note_id, res.path.as_posix(), "ag", "alpha")]
    assert db_rows(vault, "SELECT count(*) FROM notes_fts") == [(1,)]


def test_concurrent_writers_respect_the_limit(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    results: list[str] = []

    def go(i: int) -> None:
        try:
            write(alpha, i, T0)
            results.append("ok")
        except BifrostError as e:
            results.append(e.code)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(14)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 10
    assert results.count("BRAIN_RATE_LIMITED") == 4


def test_reindex_wrapper_and_diagnostics_exposed_in_brain(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    put(vault, "projects/alpha/h.md", "# humano\n")
    assert brain.reindex(alpha, now=T0).indexed == 1
    assert brain.diagnostics(vault).index_readable is True


# ---------------------------------------------------------------- review 4 fixes


@pytest.fixture
def twins(tmp_path: Path, vault: Path) -> tuple[Path, Path, brain.NoteResult]:
    """Two different repos with the same folder name; /a/app owns the slug and has a note."""
    configure(vault)
    owner, intruder = make_repo(tmp_path / "a" / "app"), make_repo(tmp_path / "b" / "app")
    return owner, intruder, brain.journal_note(owner, draft("privado", "so do dono"), now=T0)


def test_untrusted_same_name_repo_cannot_read_bound_project(
    twins: tuple[Path, Path, brain.NoteResult],
) -> None:
    owner, intruder, note = twins
    calls = (
        lambda: brain.recall(intruder, brain.RecallQuery("privado"), now=T0),
        lambda: brain.recall(intruder, brain.RecallQuery(note_id=note.note_id), now=T0),
        lambda: brain.recent_titles(intruder, 5, now=T0),
        lambda: brain.digest(intruder, 7, now=T0),
    )
    for call in calls:
        with pytest.raises(BifrostError) as exc:
            call()
        assert code_of(exc) == "BRAIN_PROJECT_COLLISION"
    assert brain.recent_titles(owner, 5, now=T0) == ["privado"]


def test_explicit_mapping_still_reads_bound_slug(
    twins: tuple[Path, Path, brain.NoteResult], vault: Path
) -> None:
    _, intruder, _ = twins
    path = brain_config.user_config_path()
    path.write_text(path.read_text() + f'\n[brain.projects]\n"{intruder.resolve()}" = "app"\n')
    assert brain.recent_titles(intruder, 5, now=T0) == ["privado"]


def test_read_of_unbound_project_creates_no_binding_file(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    assert brain.recall(alpha, now=T0).hits == ()
    brain.recent_titles(alpha, 5, now=T0)
    brain.digest(alpha, 7, now=T0)
    assert not (vault / ".brain" / "projects.json").exists()


def test_index_digest_without_project_spans_all_projects(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("um", nid="a1", created="2026-11-24T10:00:00"))
    put(vault, "projects/beta/b.md", note_text("dois", nid="b1", created="2026-11-24T11:00:00"))
    brain_index.reindex(vault, T0_TS)
    assert [h.title for h in brain_index.digest(vault, None, 7, T0_TS)] == ["um", "dois"]
    assert [h.title for h in brain_index.digest(vault, "beta", 7, T0_TS)] == ["dois"]


def test_digest_across_projects_requires_cross_project_opt_in(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    seed_beta(vault, beta)
    brain.journal_note(alpha, draft("minha"), now=T0)
    with pytest.raises(BifrostError) as exc:
        brain.digest(alpha, 7, all_projects=True, now=T0)
    assert code_of(exc) == "BRAIN_CROSS_PROJECT_DISABLED"
    configure(vault, cross=True)
    assert len(brain.digest(alpha, 7, all_projects=True, now=T0)) == 2


def test_recall_rejects_unknown_kind(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    with pytest.raises(BifrostError) as exc:
        brain.recall(alpha, brain.RecallQuery("x", kind="bogus"), now=T0)
    assert code_of(exc) == "BRAIN_INVALID_KIND"


def test_integrity_error_does_not_trigger_rebuild(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    brain_index.reindex(vault, T0_TS)
    rebuilt: list[bool] = []
    monkeypatch.setattr(brain_index, "_rebuild", lambda *a, **k: rebuilt.append(True))

    def violate(conn: sqlite3.Connection) -> None:
        raise sqlite3.IntegrityError("UNIQUE constraint failed")

    with pytest.raises(sqlite3.IntegrityError):
        brain_index.with_index(vault, violate, T0_TS)
    assert rebuilt == []


# ---------------------------------------------------------------- brain-6: schema, status, clock


def _stale_db(vault: Path, *, stamp: int) -> None:
    """Old layout: `supersedes_id` gone; `stamp` is the user_version left behind."""
    with closing(sqlite3.connect(vault / ".brain" / "index.db")) as conn:
        conn.execute("ALTER TABLE notes DROP COLUMN supersedes_id")
        conn.execute(f"PRAGMA user_version = {stamp}")
        conn.commit()


def _two_cache_notes(vault: Path) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache a", nid="a1"))
    put(vault, "projects/alpha/b.md", note_text("cache b", nid="b1"))
    brain_index.reindex(vault, T0_TS)


def _spy_rebuild(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    real = brain_index._rebuild  # pyright: ignore[reportPrivateUsage]
    calls: list[bool] = []

    def spy(*args: object, **kwargs: object) -> None:
        calls.append(True)
        real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(brain_index, "_rebuild", spy)
    return calls


def test_previous_schema_version_is_rebuilt_without_losing_notes(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_cache_notes(vault)
    before = db_rows(vault, "SELECT path, id, title, body FROM notes ORDER BY path")
    _stale_db(vault, stamp=0)
    calls = _spy_rebuild(monkeypatch)
    assert sorted(find(vault, "cache")) == ["projects/alpha/a.md", "projects/alpha/b.md"]
    assert calls == [True]
    assert db_rows(vault, "SELECT path, id, title, body FROM notes ORDER BY path") == before
    assert db_rows(vault, "PRAGMA user_version") == [(brain_index.SCHEMA_VERSION,)]


def test_stale_columns_under_current_version_are_rebuilt(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_cache_notes(vault)
    _stale_db(vault, stamp=brain_index.SCHEMA_VERSION)
    calls = _spy_rebuild(monkeypatch)
    assert sorted(find(vault, "cache")) == ["projects/alpha/a.md", "projects/alpha/b.md"]
    assert calls == [True]


def test_fresh_index_is_stamped_and_not_rebuilt(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache a", nid="a1"))
    calls = _spy_rebuild(monkeypatch)
    brain_index.reindex(vault, T0_TS)
    assert find(vault, "cache") == ["projects/alpha/a.md"]
    assert calls == []
    assert db_rows(vault, "PRAGMA user_version") == [(brain_index.SCHEMA_VERSION,)]


def _superseded_pair(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    put(
        vault,
        "projects/alpha/new.md",
        note_text("cache v2", nid="new00001", supersedes_id="old00001"),
    )
    brain_index.reindex(vault, T0_TS)


def test_default_search_and_digest_hide_superseded_notes(vault: Path) -> None:
    _superseded_pair(vault)
    assert find(vault, "cache") == ["projects/alpha/new.md"]
    assert find(vault, "") == ["projects/alpha/new.md"]
    assert [h.id for h in brain_index.digest(vault, "alpha", 7, T0_TS)] == ["new00001"]


def test_all_status_returns_superseded_with_its_status(vault: Path) -> None:
    _superseded_pair(vault)
    hits = brain_index.search(vault, SearchQuery("cache", "alpha", status=None), T0_TS)
    assert {h.id: h.status for h in hits} == {"old00001": "superseded", "new00001": "active"}


def test_naive_and_offset_created_keep_their_epoch(vault: Path) -> None:
    put(
        vault,
        "projects/alpha/naive.md",
        note_text("cache n", nid="n1", created="2026-11-25T20:00:00"),
    )
    put(
        vault,
        "projects/alpha/aware.md",
        note_text("cache o", nid="o1", created="2026-11-25T20:00:00-03:00"),
    )
    brain_index.reindex(vault, T0_TS)
    ts = {h.id: h.created_ts for h in brain_index.search(vault, SearchQuery("", "alpha"), T0_TS)}
    assert ts == {"n1": T0_TS, "o1": T0_TS + 3 * 3600}


def test_status_filter_keeps_cross_project_isolation(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, beta = world
    configure(vault, cross=True)
    old = brain.journal_note(beta, draft("cache beta v1"), now=T0)
    new = brain.journal_note(
        beta, draft("cache beta v2", supersedes_id=old.note_id), now=T0 + timedelta(minutes=1)
    )
    later = T0 + timedelta(minutes=2)
    assert brain.recall(alpha, brain.RecallQuery("cache"), now=later).hits == ()
    scoped = brain.recall(beta, brain.RecallQuery("cache"), now=later)
    assert [h.id for h in scoped.hits] == [new.note_id]
    widened = brain.recall(alpha, brain.RecallQuery("cache", all_projects=True), now=later)
    assert [h.id for h in widened.hits] == [new.note_id]


# ---------------------------------------------------------------- archived (brain-7)


def _archived_pair(vault: Path, *, archiver_status: str = "active", project: str = "alpha") -> None:
    put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    put(
        vault,
        f"projects/{project}/arq.md",
        note_text(
            "arquivada", nid="arq00001", project=project, archives_id="old00001",
            status=archiver_status,
        ),
    )  # fmt: skip
    brain_index.reindex(vault, T0_TS)


def test_active_archive_note_makes_old_one_archived_and_hides_it(vault: Path) -> None:
    before = put(vault, "projects/alpha/old.md", note_text("cache v1", nid="old00001"))
    _archived_pair(vault)
    raw = before.read_bytes()
    assert find(vault, "cache") == []
    hits = brain_index.search(vault, SearchQuery("cache", "alpha", status=None), T0_TS)
    assert {h.id: h.status for h in hits} == {"old00001": "archived"}
    assert before.read_bytes() == raw


def test_archived_is_reported_by_all_status_and_get_note(vault: Path) -> None:
    _archived_pair(vault)
    hit = brain_index.get_note(vault, "old00001", "alpha", T0_TS)
    assert hit is not None and hit.status == "archived"


def test_inactive_archiver_does_not_archive(vault: Path) -> None:
    _archived_pair(vault, archiver_status="draft")
    hit = brain_index.get_note(vault, "old00001", "alpha", T0_TS)
    assert hit is not None and hit.status == "active"


def test_archive_from_another_project_does_not_count(vault: Path) -> None:
    _archived_pair(vault, project="beta")
    hit = brain_index.get_note(vault, "old00001", "alpha", T0_TS)
    assert hit is not None and hit.status == "active"


def test_own_status_archived_is_reported(vault: Path) -> None:
    put(vault, "projects/alpha/old.md", note_text("cache", nid="o1", status="archived"))
    brain_index.reindex(vault, T0_TS)
    hit = brain_index.get_note(vault, "o1", "alpha", T0_TS)
    assert hit is not None and hit.status == "archived"


# ---------------------------------------------------------------- CLI retirement (brain-7)


def test_supersede_note_writes_a_new_note_and_leaves_the_old_bytes(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, _ = world
    old = brain.journal_note(alpha, draft("cache v1"), now=T0)
    new = brain.journal_note(alpha, draft("cache v2"), now=T0 + timedelta(seconds=1))
    old_file = vault / old.path
    before = old_file.read_bytes()
    result = brain.supersede_note(alpha, old.note_id, new.note_id, now=T0 + timedelta(seconds=2))
    assert old_file.read_bytes() == before
    marker = vault / result.path
    assert f"supersedes_id: {old.note_id}" in marker.read_text() or (
        f'supersedes_id: "{old.note_id}"' in marker.read_text()
    )
    hits = brain_index.search(
        vault, SearchQuery("cache", "alpha", status=None), T0.replace(tzinfo=UTC).timestamp() + 9
    )
    assert {h.id: h.status for h in hits}[old.note_id] == "superseded"
    assert old.path not in find(vault, "cache v1")


def test_supersede_note_by_must_be_an_existing_active_note_of_the_project(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    old = brain.journal_note(alpha, draft("cache v1"), now=T0)
    other = seed_beta(vault, beta)
    with pytest.raises(BifrostError) as unknown:
        brain.supersede_note(alpha, old.note_id, "zzzz0000", now=T0)
    with pytest.raises(BifrostError) as cross:
        brain.supersede_note(alpha, old.note_id, other.note_id, now=T0)
    with pytest.raises(BifrostError) as itself:
        brain.supersede_note(alpha, old.note_id, old.note_id, now=T0)
    assert code_of(unknown) == "BRAIN_NOTE_NOT_FOUND"
    assert code_of(cross) == "BRAIN_NOTE_NOT_FOUND"
    assert code_of(itself) == "BRAIN_INVALID_INPUT"
    assert len(list((vault / "projects" / "alpha").glob("2026-*.md"))) == 1


def test_supersede_unknown_old_id_writes_nothing(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    brain.journal_note(alpha, draft("cache v1"), now=T0)
    with pytest.raises(BifrostError) as exc:
        brain.supersede_note(alpha, "zzzz0000", "zzzz1111", now=T0)
    assert code_of(exc) == "BRAIN_NOTE_NOT_FOUND"
    assert len(list((vault / "projects" / "alpha").glob("2026-*.md"))) == 1


def test_archive_note_hides_the_old_note_and_never_edits_it(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, _ = world
    old = brain.journal_note(alpha, draft("cache v1"), now=T0)
    old_file = vault / old.path
    before = old_file.read_bytes()
    result = brain.archive_note(
        alpha, old.note_id, reason="saiu de uso", now=T0 + timedelta(seconds=1)
    )
    assert old_file.read_bytes() == before
    assert "archives_id" in (vault / result.path).read_text()
    assert old.path not in find(vault, "cache v1")
    hits = brain_index.search(
        vault, SearchQuery("cache", "alpha", status=None), T0.replace(tzinfo=UTC).timestamp() + 9
    )
    assert {h.id: h.status for h in hits}[old.note_id] == "archived"


def test_archive_note_unknown_or_foreign_id_is_refused_and_writes_nothing(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, beta = world
    other = seed_beta(vault, beta)
    for bad in ("zzzz0000", other.note_id):
        with pytest.raises(BifrostError) as exc:
            brain.archive_note(alpha, bad, now=T0)
        assert code_of(exc) == "BRAIN_NOTE_NOT_FOUND"
    assert not list((vault / "projects" / "alpha").glob("2026-*.md"))


def test_archive_reason_with_a_secret_is_refused_and_writes_nothing(
    world: tuple[Path, Path, Path],
) -> None:
    vault, alpha, _ = world
    old = brain.journal_note(alpha, draft("cache v1"), now=T0)
    with pytest.raises(BifrostError) as exc:
        brain.archive_note(alpha, old.note_id, reason="token=abcdefghijklmnop1234", now=T0)
    assert code_of(exc) == "BRAIN_SECRET_DETECTED"
    assert len(list((vault / "projects" / "alpha").glob("2026-*.md"))) == 1


# ---------------------------------------------------------------- brain-8: doctor data


def test_oversized_lists_only_markdown_over_the_limit(vault: Path) -> None:
    put(vault, "projects/alpha/big.md", "x" * (brain_index.MAX_FILE_BYTES + 1))
    put(vault, "projects/alpha/edge.md", "y" * brain_index.MAX_FILE_BYTES)
    assert brain_index.diagnostics(vault).oversized == ["projects/alpha/big.md"]


def test_broken_wikilink_is_reported_and_known_targets_are_not(vault: Path) -> None:
    put(vault, "projects/alpha/alpha.md", "# alpha\n")
    put(vault, "projects/alpha/a.md", note_text("cache", "veja [[ghost]] e [[alpha]]", nid="a1"))
    assert brain_index.diagnostics(vault).broken_links == ["projects/alpha/a.md -> [[ghost]]"]


def test_wikilink_resolves_by_id_file_name_alias_with_pipe_and_heading(vault: Path) -> None:
    put(vault, "projects/alpha/b.md", note_text("Outra", "x", nid="bbbb2222"))
    alias = brain.dump_frontmatter(
        {"id": "cccc3333", "title": "Gama", "aliases": ["Apelido Gama"], "project": "alpha"}
    )
    put(vault, "projects/alpha/c.md", f"{alias}\n# Gama\n\ncorpo\n")
    put(
        vault,
        "projects/alpha/a.md",
        note_text("cache", "[[bbbb2222]] [[b|texto]] [[b#secao]] [[Apelido Gama]]", nid="a1"),
    )
    assert brain_index.diagnostics(vault).broken_links == []


def test_restore_drill_rebuilds_the_same_counts_from_markdown_only(
    vault: Path, tmp_path: Path
) -> None:
    put(vault, "projects/alpha/a.md", note_text("cache", nid="a1"))
    put(vault, "projects/alpha/b.md", note_text("fila", nid="b2"))
    put(vault, "inbox/2026-11-25-ideia-c3.md", note_text("ideia", nid="c3", project="inbox"))
    git(vault, "add", "-A")
    git(vault, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "vault")
    before = brain_index.reindex(vault, T0_TS)
    before_rows = db_rows(vault, "SELECT count(*) FROM notes")
    restored = tmp_path / "restored"
    git(tmp_path, "clone", "-q", str(vault), str(restored))
    assert not (restored / ".brain").exists()
    after = brain_index.reindex(restored, T0_TS)
    assert before.indexed == after.indexed == 3
    assert db_rows(restored, "SELECT count(*) FROM notes") == before_rows == [(3,)]
    assert db_rows(restored, "SELECT count(*) FROM notes_fts") == [(3,)]


# ── brain-10: tag / date / status filters, snippets, offset ───────────────────────────


def put_note(vault: Path, rel: str, title: str, nid: str, **over: Any) -> None:
    meta: dict[str, brain.Value] = {
        "id": nid, "title": title, "project": "alpha", "kind": "decision", "status": "active",
        "date": "2026-11-25", "created": "2026-11-25T20:00:00", "author": "agent-a", "tags": [],
    }  # fmt: skip
    body = str(over.pop("body", "corpo"))
    meta.update({k: list(v) if isinstance(v, tuple) else v for k, v in over.items()})
    meta["date"] = str(meta["created"])[:10]
    put(vault, rel, f"{brain.dump_frontmatter(meta)}\n# {title}\n\n{body}\n")


def hits_of(vault: Path, q: SearchQuery) -> list[brain_index.Hit]:
    return brain_index.search(vault, q, T0_TS)


def test_tag_filter_matches_the_exact_tag(vault: Path) -> None:
    put_note(vault, "projects/alpha/a.md", "uma", nid="a0000001", tags=("cache",))
    put_note(vault, "projects/alpha/b.md", "duas", nid="b0000002", tags=("cachex",))
    put_note(vault, "projects/alpha/c.md", "tres", nid="c0000003", tags=("x", "cache"))
    put_note(vault, "projects/alpha/d.md", "quatro", nid="d0000004")
    q = SearchQuery(project="alpha", tag="cache")
    assert sorted(h.path for h in hits_of(vault, q)) == [
        "projects/alpha/a.md",
        "projects/alpha/c.md",
    ]


def test_since_is_inclusive_and_until_is_exclusive(vault: Path) -> None:
    put_note(vault, "projects/alpha/a.md", "uma", nid="a0000001")  # created == T0
    since_in = SearchQuery(project="alpha", since=T0_TS)
    since_out = SearchQuery(project="alpha", since=T0_TS + 1)
    until_in = SearchQuery(project="alpha", until=T0_TS + 1)
    until_out = SearchQuery(project="alpha", until=T0_TS)
    assert [h.id for h in hits_of(vault, since_in)] == ["a0000001"]
    assert hits_of(vault, since_out) == []
    assert [h.id for h in hits_of(vault, until_in)] == ["a0000001"]
    assert hits_of(vault, until_out) == []


def test_tag_status_and_date_combine(vault: Path) -> None:
    put_note(vault, "projects/alpha/a.md", "ativa", nid="a0000001", tags=("cache",))
    put_note(
        vault, "projects/alpha/b.md", "velha", nid="b0000002", tags=("cache",),
        status="superseded",
    )  # fmt: skip
    put_note(
        vault, "projects/alpha/c.md", "antiga", nid="c0000003", tags=("cache",),
        created="2026-01-01T10:00:00",
    )  # fmt: skip
    combined = SearchQuery(project="alpha", tag="cache", since=T0_TS - 86400)
    assert [h.id for h in hits_of(vault, combined)] == ["a0000001"]
    superseded = SearchQuery(project="alpha", tag="cache", status="superseded")
    assert [h.id for h in hits_of(vault, superseded)] == ["b0000002"]


def test_fts_snippet_wraps_the_matched_term(vault: Path) -> None:
    put_note(vault, "projects/alpha/a.md", "escolha", nid="a0000001", body="Use the CACHE here")
    got = hits_of(vault, SearchQuery("cache", "alpha"))
    assert [h.snippet for h in got] == ["Use the [CACHE] here"]


def test_snippet_without_query_is_the_start_of_the_body(vault: Path) -> None:
    long_body = "palavra " * 60
    put_note(vault, "projects/alpha/a.md", "longa", nid="a0000001", body=long_body)
    (hit,) = hits_of(vault, SearchQuery(project="alpha"))
    assert len(hit.body) > brain_index.SNIPPET_CHARS
    assert hit.snippet == hit.body[: brain_index.SNIPPET_CHARS]


def test_offset_pages_past_the_first_window(vault: Path) -> None:
    for i in range(25):
        put_note(
            vault, f"projects/alpha/n{i:02d}.md", f"nota {i}", nid=f"{i:08x}",
            created=f"2026-11-25T20:{i:02d}:00",
        )  # fmt: skip
    first = hits_of(vault, SearchQuery(project="alpha", limit=20))
    second = hits_of(vault, SearchQuery(project="alpha", limit=20, offset=20))
    assert len(first) == 20 and len(second) == 5
    assert {h.id for h in first}.isdisjoint({h.id for h in second})


def test_filtered_recall_never_returns_another_projects_notes_or_snippets(
    world: tuple[Path, Path, Path],
) -> None:
    _vault, alpha, beta = world
    brain.journal_note(beta, draft("segredo beta", "segredo da beta", tags=("cache",)), now=T0)
    mine = brain.journal_note(
        alpha, draft("cache alpha", "cache da alpha", tags=("cache",)), now=T0
    )
    later = T0 + timedelta(seconds=10)
    leaked = brain.recall(alpha, brain.RecallQuery("segredo", tag="cache", status="any"), now=later)
    assert leaked.hits == ()
    got = brain.recall(alpha, brain.RecallQuery("cache", tag="cache"), now=later)
    assert [h.id for h in got.hits] == [mine.note_id]
    assert all("segredo" not in h.snippet for h in got.hits)


def test_invalid_filters_fail_closed_with_a_named_code(world: tuple[Path, Path, Path]) -> None:
    _vault, alpha, _ = world
    brain.journal_note(alpha, draft("cache um", tags=("cache",)), now=T0)
    cases = [
        (brain.RecallQuery("cache", since="2026-13-01"), "BRAIN_INVALID_DATE"),
        (brain.RecallQuery("cache", until="25/11/2026"), "BRAIN_INVALID_DATE"),
        (brain.RecallQuery("cache", since="2026-12-01", until="2026-11-01"), "BRAIN_INVALID_DATE"),
        (brain.RecallQuery("cache", status="deleted"), "BRAIN_INVALID_STATUS"),
        (brain.RecallQuery("cache", offset=-1), "BRAIN_INVALID_INPUT"),
    ]
    for query, code in cases:
        with pytest.raises(BifrostError) as exc:
            brain.recall(alpha, query, now=T0 + timedelta(seconds=10))
        assert code_of(exc) == code


def test_local_day_bounds_are_inclusive_on_both_ends(world: tuple[Path, Path, Path]) -> None:
    _, alpha, _ = world
    brain.journal_note(alpha, draft("cache dia", tags=("cache",)), now=T0)
    day = T0.replace(tzinfo=UTC).astimezone().date().isoformat()
    after = (T0.replace(tzinfo=UTC).astimezone().date() + timedelta(days=1)).isoformat()
    later = T0 + timedelta(seconds=10)
    same_day = brain.recall(alpha, brain.RecallQuery("cache", since=day, until=day), now=later)
    assert [h.title for h in same_day.hits] == ["cache dia"]
    next_day = brain.recall(alpha, brain.RecallQuery("cache", since=after), now=later)
    assert next_day.hits == ()


def test_status_any_lists_every_status(world: tuple[Path, Path, Path]) -> None:
    vault, alpha, _ = world
    put_note(vault, "projects/alpha/old.md", "cache velha", nid="old00001", status="superseded")
    later = T0 + timedelta(seconds=10)
    assert brain.recall(alpha, brain.RecallQuery("cache"), now=later).hits == ()
    got = brain.recall(alpha, brain.RecallQuery("cache", status="any"), now=later)
    assert [h.id for h in got.hits] == ["old00001"]
