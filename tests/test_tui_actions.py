"""T5 reversible actions, without Textual: each action runs the same core call the CLI makes, on
its own connection, and the TUI's previews and checks. Each CLI twin runs on a copy of the same
database, so the two states can be compared row by row. Screens are tested in test_tui_writes.py.
"""

import shlex
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from bifrost import cli, core, overview
from bifrost.config import Config
from bifrost.core import BifrostError
from bifrost.tui import actions
from tests.conftest import commit_file, phase

CHANGES = [{"file": "a.txt", "line": 1, "problem": "falta teste", "expected": "um teste"}]


def rows(db: Path, sql: str) -> list[tuple[Any, ...]]:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return [tuple(r) for r in con.execute(sql)]
    finally:
        con.close()


def reviews(db: Path) -> list[tuple[Any, ...]]:
    return rows(db, "SELECT id, status, verdict, claimed_by, acked FROM reviews ORDER BY id")


def events(db: Path) -> list[tuple[Any, ...]]:
    return rows(db, "SELECT kind, agent, ref FROM events ORDER BY id")


def twin(db: Path, name: str) -> Path:
    """A copy of a closed database: the same state, another file."""
    other = db.parent.parent / name / "state.db"
    other.parent.mkdir(parents=True)
    shutil.copyfile(db, other)
    return other


def seed_review(db: Path, repo: Path, *, author: str = "author-1") -> int:
    """One phase with a review waiting for a reviewer, made with the core's own calls."""
    con = core.open_db(db)
    try:
        phase(con, "p-1")
        data = core.start_phase(con, repo, author, "p-1", fetch=False)
        worktree = Path(data["worktree"])
        commit_file(worktree, "a.txt")
        return int(core.request_review(con, worktree, author, "resumo", "make check: ok")["review"])
    finally:
        con.close()


def seed_verdict(db: Path, repo: Path) -> int:
    """A review of `author-2` answered with changes_requested by `claude-rev`."""
    con = core.open_db(db)
    try:
        phase(con, "p-2")
        data = core.start_phase(con, repo, "author-2", "p-2", fetch=False)
        worktree = Path(data["worktree"])
        commit_file(worktree, "b.txt")
        review = int(core.request_review(con, worktree, "author-2", "r", "ok")["review"])
        core.claim_review(con, "claude-rev", review)
        core.submit_review(
            con, repo, "claude-rev", review, "changes_requested", findings=CHANGES, fetch=False
        )
        return review
    finally:
        con.close()


def seed_phases(db: Path, *ids: str) -> None:
    con = core.open_db(db)
    try:
        for pid in ids:
            phase(con, pid)
    finally:
        con.close()


def units(repo: Path) -> Path:
    folder = repo / "docs" / "plans" / "unidades"
    folder.mkdir(parents=True)
    (folder / "_comum.md").write_text("# Regras\n")
    (folder / "ut-1.md").write_text(
        '+++\nid = "pjc-1"\ntitle = "Base"\nlane = "A"\npriority = 1\n+++\n\n# Ficha 1\n'
    )
    (folder / "ut-2.md").write_text(
        '+++\nid = "pjc-2"\ntitle = "Depois"\ndepends_on = ["pjc-1"]\n'
        'touches = ["src/x.py"]\n+++\n\n# Ficha 2\n'
    )
    return folder


def short_wait(milliseconds: int) -> actions.Opener:
    """An opener that gives up on a locked database after `milliseconds`, instead of 10 s."""

    def open_short(path: Path) -> sqlite3.Connection:
        con = core.open_db(path)
        con.execute(f"PRAGMA busy_timeout = {milliseconds}")
        return con

    return open_short


# ── claim: the CLI writes the same rows ──────────────────────────────────────────────────────


def test_claim_writes_what_the_cli_writes(tmp_path: Path, repo: Path, capsys) -> None:
    db = tmp_path / "a" / "state.db"
    review = seed_review(db, repo)
    other = twin(db, "b")
    before = reviews(db)

    done = actions.claim(db, "claude-rev", review)

    assert cli.main(["--repo", str(repo), "--db", str(other), "claim", str(review),
                     "--agent", "claude-rev"]) == 0  # fmt: skip
    assert reviews(db) == reviews(other) != before
    assert events(db) == events(other)
    assert reviews(db)[0][1:4] == ("CLAIMED", None, "claude-rev")
    assert done.message == f"review {review} claimed by claude-rev"
    assert {"reviews", "queue"} <= done.tabs


def test_claim_refused_by_the_core_writes_nothing(tmp_path: Path, repo: Path) -> None:
    db = tmp_path / "a" / "state.db"
    review = seed_review(db, repo)
    before = reviews(db)

    with pytest.raises(BifrostError) as refused:
        actions.claim(db, "author-1", review)  # the author cannot review its own phase

    assert refused.value.code == "REVIEWER_IS_AUTHOR"
    assert reviews(db) == before


def test_a_locked_database_raises_and_then_a_retry_succeeds(tmp_path: Path, repo: Path) -> None:
    db = tmp_path / "a" / "state.db"
    review = seed_review(db, repo)
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            actions.claim(db, "claude-rev", review, opener=short_wait(100))
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert reviews(db)[0][1] == "PENDING"

    actions.claim(db, "claude-rev", review)

    assert reviews(db)[0][1:4] == ("CLAIMED", None, "claude-rev")


# ── grant: the CLI writes the same rows ──────────────────────────────────────────────────────


def test_grant_round_writes_what_the_cli_writes(tmp_path: Path, repo: Path, capsys) -> None:
    db = tmp_path / "a" / "state.db"
    seed_phases(db, "p-1")
    other = twin(db, "b")

    done = actions.grant(db, repo, "p-1", 2, opener=core.open_db)

    assert cli.main(["--repo", str(repo), "--db", str(other), "grant-round", "p-1",
                     "--n", "2"]) == 0  # fmt: skip
    assert rows(db, "SELECT id, extra_rounds FROM phases") == rows(
        other, "SELECT id, extra_rounds FROM phases"
    ) == [("p-1", 2)]  # fmt: skip
    assert done.message == "phase p-1: cap is now 5 returns"  # max_rounds 3 + 2 granted
    assert done.tabs == frozenset({"queue"})


def test_grant_of_an_unknown_phase_writes_nothing(tmp_path: Path, repo: Path) -> None:
    db = tmp_path / "a" / "state.db"
    seed_phases(db, "p-1")

    with pytest.raises(BifrostError):
        actions.grant(db, repo, "nope", 1, opener=core.open_db)

    assert rows(db, "SELECT id, extra_rounds FROM phases") == [("p-1", 0)]


# ── ack: the author acknowledges its own verdict ─────────────────────────────────────────────


def test_ack_marks_the_verdict_read_for_its_author_only(tmp_path: Path, repo: Path) -> None:
    db = tmp_path / "a" / "state.db"
    review = seed_verdict(db, repo)

    with pytest.raises(BifrostError) as refused:
        actions.ack(db, "someone-else", review)
    assert refused.value.code == "NO_VERDICT_TO_ACK"
    assert reviews(db)[0][4] == 0

    done = actions.ack(db, "author-2", review)

    assert reviews(db)[0][4] == 1
    assert done.message == f"verdict on review {review} acknowledged for author-2"
    con = core.open_db(db)
    try:
        assert core.inbox(con, "author-2", renew=False) == []
    finally:
        con.close()


# ── plan sync: the CLI writes the same queue ─────────────────────────────────────────────────


def test_plan_sync_writes_what_the_cli_writes(tmp_path: Path, repo: Path, capsys) -> None:
    folder = units(repo)
    db = tmp_path / "a" / "state.db"
    core.open_db(db).close()
    other = twin(db, "b")

    done = actions.plan_sync(db, repo, folder, "integ", opener=core.open_db)

    assert cli.main(["--repo", str(repo), "--db", str(other), "plan", "sync", str(folder),
                     "--base-branch", "integ"]) == 0  # fmt: skip
    columns = (
        "SELECT id, title, lane, priority, base_branch, touches, instructions, plan_path"
        " FROM phases ORDER BY id"
    )
    assert rows(db, columns) == rows(other, columns)
    assert rows(db, "SELECT from_id, to_id FROM edges") == [("pjc-1", "pjc-2")]
    assert [r[0] for r in rows(db, "SELECT id FROM phases ORDER BY id")] == ["pjc-1", "pjc-2"]
    assert done.message == "plan sync: 2 phases; new 2, updated 0"
    assert done.tabs == frozenset(
        {"queue", "reviews", "agents", "memory", "events"}
    )  # the whole queue may have changed


def test_plan_sync_without_units_writes_nothing(tmp_path: Path, repo: Path) -> None:
    empty = repo / "vazio"
    empty.mkdir()
    db = tmp_path / "a" / "state.db"

    with pytest.raises(BifrostError, match="no ut-"):
        actions.plan_sync(db, repo, empty, "integ", opener=core.open_db)

    assert not db.exists() or rows(db, "SELECT COUNT(*) FROM phases") == [(0,)]


# ── previews: the exact effect and the CLI line ──────────────────────────────────────────────


def test_claim_preview_names_the_review_the_agent_and_the_cli_line(tmp_path: Path) -> None:
    db, repo = tmp_path / "s" / "state.db", tmp_path / "my repo"

    preview = actions.claim_preview(db, repo, 5, "p-1", "rev 1")

    assert preview.command == shlex.join(
        ["bifrost", "--repo", str(repo), "--db", str(db), "claim", "5", "--agent", "rev 1"]
    )
    assert "review 5" in preview.effect and "p-1" in preview.effect and "rev 1" in preview.effect


def test_preview_without_a_known_repository_leaves_out_the_repo_flag(tmp_path: Path) -> None:
    db = tmp_path / "s" / "state.db"

    preview = actions.grant_preview(db, None, "p-1", 2)

    assert preview.command == shlex.join(
        ["bifrost", "--db", str(db), "grant-round", "p-1", "--n", "2"]
    )
    assert "p-1" in preview.effect and "2" in preview.effect


def test_ack_preview_says_there_is_no_cli_command(tmp_path: Path) -> None:
    preview = actions.ack_preview(tmp_path / "s.db", "author-2", 7)

    assert "no CLI command" in preview.command
    assert "ack(review_id=7)" in preview.command and "author-2" in preview.command


def test_plan_sync_preview_says_what_is_kept(tmp_path: Path) -> None:
    db, repo = tmp_path / "s.db", tmp_path / "repo"

    preview = actions.plan_sync_preview(db, repo, repo / "units", "main")

    assert preview.command == shlex.join(
        ["bifrost", "--repo", str(repo), "--db", str(db), "plan", "sync",
         str(repo / "units"), "--base-branch", "main"]
    )  # fmt: skip
    assert "stay" in preview.effect and "--prune" in preview.effect


def test_merge_preview_of_a_critical_phase_asks_for_its_id_and_user_ok(tmp_path: Path) -> None:
    db, repo = tmp_path / "s.db", tmp_path / "repo"
    review = {"id": 3, "head_sha": "abcdef0123"}

    normal = actions.merge_preview(db, repo, "a", "t", "integ", review)
    critical = actions.merge_preview(db, repo, "a", "t", "integ", review, critical=True)

    assert normal.typed == "" and "--user-ok" not in normal.command
    assert "critical" not in normal.effect
    assert critical.typed == "a"
    assert critical.command.endswith("merge a --user-ok") and "critical" in critical.effect


def test_pr_preview_of_a_critical_phase_asks_for_its_id_and_user_ok(tmp_path: Path) -> None:
    db, repo = tmp_path / "s.db", tmp_path / "repo"
    review = {"id": 3, "head_sha": "abcdef0123"}

    normal = actions.pr_preview(db, repo, "a", "t", "integ", review)
    critical = actions.pr_preview(db, repo, "a", "t", "integ", review, critical=True)

    assert normal.typed == "" and "--user-ok" not in normal.command
    assert critical.typed == "a" and critical.command.endswith("pr open a --user-ok")


# ── checks and boundaries ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "value"), [("1", 1), ("2", 2), ("10", 10), ("0", None), ("-1", None), ("", None),
                        ("x", None), ("1.5", None), (" 3 ", 3)],
)  # fmt: skip
def test_grant_count_is_a_whole_number_of_at_least_one(text: str, value: int | None) -> None:
    if value is None:
        with pytest.raises(ValueError):
            actions.parse_count(text)
    else:
        assert actions.parse_count(text) == value


def test_units_folder_is_resolved_against_the_repository(tmp_path: Path) -> None:
    repo = tmp_path / "r"

    assert actions.units_path(repo, "docs/x") == repo / "docs" / "x"
    assert actions.units_path(repo, "  /abs/x  ") == Path("/abs/x")
    assert actions.units_path(repo, "~/x") == Path.home() / "x"


def test_default_units_folder_is_the_parent_of_the_first_unit(repo: Path) -> None:
    folder = units(repo)

    assert actions.default_units_dir(repo, Config()) == str(folder)
    assert actions.default_units_dir(repo / "docs", Config()) == ""


def project(tmp_path: Path, *, has_db: bool, repo: Path | None) -> overview.Project:
    return overview.Project(
        id="a-1", name="a", db=tmp_path / "a-1" / "state.db", has_db=has_db, repo=repo
    )


def test_a_project_without_a_database_is_refused_for_every_write(tmp_path: Path) -> None:
    missing = project(tmp_path, has_db=False, repo=tmp_path)

    assert actions.blocker(missing, needs_repo=False) == actions.NOT_INITIALIZED
    assert actions.blocker(missing, needs_repo=True) == actions.NOT_INITIALIZED


def test_a_repository_is_needed_only_when_asked_for(tmp_path: Path) -> None:
    unknown = project(tmp_path, has_db=True, repo=None)

    assert actions.blocker(unknown, needs_repo=True) == actions.REPO_UNKNOWN
    assert actions.blocker(unknown, needs_repo=False) is None
    assert actions.blocker(project(tmp_path, has_db=True, repo=tmp_path), needs_repo=True) is None
