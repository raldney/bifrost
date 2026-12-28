"""What the phase detail says about the gate: the evidence kept with the last review and the
`stalled` note, from the read model to the screen. The screen test skips without the `tui` extra.
"""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.tui import format as fmt
from tests.conftest import phase, settle_workers

AGENT = "gemini-1"
FAR_FUTURE = 9_999_999_999.0
LATE_COLUMNS = {
    "phases": ("checks", "pr_url", "pr_sha", "stacked_on"),
    "reviews": ("evidence",),
}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state" / "alpha-1a2b3c4d" / "state.db"
    con = core.open_db(path)
    try:
        phase(con, "p-1")
    finally:
        con.close()
    return path


def _project(db: Path, repo: Path | None = None) -> overview.Project:
    return overview.Project(id=db.parent.name, name="alpha", db=db, has_db=True, repo=repo)


def _raw(db: Path, *statements: str) -> None:
    """Plain SQL on the file: `core.open_db` would migrate it."""
    con = sqlite3.connect(db)
    try:
        for statement in statements:
            con.execute(statement)
        con.commit()
    finally:
        con.close()


def _review(db: Path, evidence: str | None) -> None:
    con = core.open_db(db)
    try:
        con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, evidence, created_at)"
            " VALUES ('p-1', ?, 'abc123', 'the summary', 'ok', '[]', 1, ?, 1.0)",
            (AGENT, evidence),
        )
    finally:
        con.close()


def _start(db: Path, repo: Path) -> float:
    """Starts p-1 with a lease that never ends. Returns when it started."""
    con = core.open_db(db)
    try:
        core.start_phase(con, repo, AGENT, "p-1", fetch=False)
        con.execute("UPDATE phases SET lease_until=?", (FAR_FUTURE,))
        ts = con.execute("SELECT MAX(ts) FROM events WHERE kind='phase_started'").fetchone()[0]
        return float(ts)
    finally:
        con.close()


def _evidence_of(db: Path) -> tuple[str, ...]:
    last = overview.phase_detail(_project(db), "p-1").last_review
    assert last is not None
    return last.evidence


def _check(command: str, exit_code: int = 0) -> dict[str, object]:
    return {"command": command, "exit_code": exit_code, "seconds": 1.2, "tail": "the output"}


# ── evidence ──────────────────────────────────────────────────────────────────────────────────


def test_evidence_has_one_line_per_command_with_its_exit_code(db: Path) -> None:
    checks = [_check("pytest -q"), _check("ruff check", 3)]
    _review(db, json.dumps({"checks": checks, "removed_tests": ["tests/test_a.py"]}))

    assert _evidence_of(db) == (
        "check exit 0 (1.2s): pytest -q",
        "check exit 3 (1.2s): ruff check",
        "removed test: tests/test_a.py",
    )


def test_a_command_or_a_path_with_line_breaks_stays_on_one_line(db: Path) -> None:
    evidence = {"checks": [_check("pytest\n  -q")], "removed_tests": ["tests/a\nb.py"]}
    _review(db, json.dumps(evidence))

    assert _evidence_of(db) == ("check exit 0 (1.2s): pytest -q", "removed test: tests/a b.py")


@pytest.mark.parametrize(
    "stored", [None, "", "{}", "[]", "null", "{cut", '{"checks": 1, "removed_tests": {}}']
)
def test_a_review_with_no_readable_evidence_has_no_lines(db: Path, stored: str | None) -> None:
    _review(db, stored)

    assert _evidence_of(db) == ()


def test_the_detail_text_lists_the_evidence_under_its_own_heading(db: Path) -> None:
    _review(db, json.dumps({"checks": [_check("pytest -q")]}))

    text = fmt.detail_text(overview.phase_detail(_project(db), "p-1"), ascii_only=True)

    assert text.endswith("\nevidence:\n  check exit 0 (1.2s): pytest -q")


def test_the_detail_text_without_evidence_has_no_heading_for_it(db: Path) -> None:
    _review(db, None)

    text = fmt.detail_text(overview.phase_detail(_project(db), "p-1"), ascii_only=True)

    assert "evidence" not in text


# ── stalled ───────────────────────────────────────────────────────────────────────────────────


def test_a_phase_is_noted_as_stalled_only_from_the_limit_on(db: Path, repo: Path) -> None:
    started = _start(db, repo)
    project = _project(db, repo)

    before = overview.phase_detail(project, "p-1", now=started + 119 * 60 + 30)
    after = overview.phase_detail(project, "p-1", now=started + 120 * 60 + 30)

    assert before.notes == ()
    assert after.notes == ("stalled: 120 min with no commit",)
    lines = fmt.detail_text(after, ascii_only=True).splitlines()
    assert "stalled: 120 min with no commit" in lines


def test_the_stalled_note_follows_the_limit_of_the_repository(db: Path, repo: Path) -> None:
    started = _start(db, repo)
    config = repo / ".bifrost" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("stalled_after_minutes = 5\n")

    detail = overview.phase_detail(_project(db, repo), "p-1", now=started + 6 * 60 + 30)

    assert detail.notes == ("stalled: 6 min with no commit",)


def test_without_a_known_repository_nothing_is_noted(db: Path, repo: Path) -> None:
    started = _start(db, repo)

    assert overview.phase_detail(_project(db), "p-1", now=started + 90_000).notes == ()


# ── a database written before the columns existed ─────────────────────────────────────────────


def test_an_old_database_opens_with_nothing_extra(db: Path, repo: Path) -> None:
    started = _start(db, repo)
    _review(db, json.dumps({"checks": [_check("pytest -q")]}))
    # decided and superseded: the phase is still in progress and has a last review to show
    _raw(
        db,
        "UPDATE reviews SET verdict='superseded'",
        *(
            f"ALTER TABLE {table} DROP COLUMN {column}"
            for table, columns in LATE_COLUMNS.items()
            for column in columns
        ),
    )

    detail = overview.phase_detail(_project(db, repo), "p-1", now=started + 90_000)

    assert detail.status == "IN_PROGRESS"
    assert detail.notes == ()
    assert detail.last_review is not None
    assert detail.last_review.summary == "the summary"
    assert detail.last_review.evidence == ()


def test_a_database_without_events_opens_with_no_note(db: Path, repo: Path) -> None:
    started = _start(db, repo)
    _raw(db, "DROP TABLE events")

    assert overview.phase_detail(_project(db, repo), "p-1", now=started + 90_000).notes == ()


# ── the screen ────────────────────────────────────────────────────────────────────────────────


def test_the_screen_shows_the_evidence_as_written_not_as_markup(db: Path) -> None:
    pytest.importorskip("textual")
    from textual.app import App
    from textual.widgets import Static

    from bifrost.tui import themes
    from bifrost.tui.screens import PhaseScreen

    command = "run [red]x[/red] [/]"
    removed = "tests/[bold]t[/bold].py"
    _review(db, json.dumps({"checks": [_check(command)], "removed_tests": [removed]}))

    async def scenario() -> str:
        app: App[None] = App()
        async with app.run_test(size=(100, 40)) as pilot:
            screen = PhaseScreen(_project(db), "p-1", theme=themes.NEUTRAL, ascii_only=True)
            await app.push_screen(screen)
            await settle_workers(app, pilot)
            return str(screen.query_one("#detail-text", Static).render())

    body = asyncio.run(scenario())

    assert f"check exit 0 (1.2s): {command}" in body
    assert f"removed test: {removed}" in body
