"""TUI Brain tab: unit tests for `load.load_brain` and Pilot tests for `Mimir · brain`."""

from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, Input, MarkdownViewer, Static, TabbedContent

from bifrost import brain, overview
from bifrost.brain import config as brain_config
from bifrost.tui import load, themes
from bifrost.tui.app import BifrostApp
from tests.test_brain import make_repo, write_user_config

NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)


def _project(repo: Path, tmp_path: Path) -> overview.Project:
    return overview.Project(
        id=f"{repo.name}-1a2b3c4d",
        name=repo.name,
        db=tmp_path / "state.db",
        has_db=False,
        repo=repo,
    )


def _seed_vault(tmp_path: Path) -> tuple[Path, Path, Path]:
    vault = tmp_path / "vault"
    brain.init_vault(vault)
    alpha = make_repo(tmp_path / "alpha")
    beta = make_repo(tmp_path / "beta")
    brain.journal_note(
        alpha,
        brain.NoteDraft("decision", "Use LRU cache", "Keep memory local", ("cache",)),
        now=NOW,
    )
    brain.journal_note(
        alpha,
        brain.NoteDraft("pitfall", "Pyright needs all-extras", "Install server extra", ("uv",)),
        now=NOW,
    )
    brain.journal_note(
        beta,
        brain.NoteDraft("meeting", "Beta roadmap", "Ship Q2", ()),
        now=NOW,
    )
    return vault, alpha, beta


# ---------------------------------------------------------------- load_brain unit tests


def test_load_brain_unconfigured() -> None:
    read = load.load_brain(None)
    assert read.state == "unconfigured" and read.notes == ()


def test_load_brain_missing_vault(tmp_path: Path) -> None:
    write_user_config(f'[brain]\nvault_path = "{tmp_path / "missing"}"\n')
    read = load.load_brain(None)
    assert read.state == "missing"


def test_load_brain_project_scoped_and_all_projects(tmp_path: Path) -> None:
    _, alpha, _ = _seed_vault(tmp_path)
    proj = _project(alpha, tmp_path)
    scoped = load.load_brain(proj)
    assert scoped.state == "ok" and scoped.scope == "alpha"
    assert {h.project for h in scoped.notes} == {"alpha"} and len(scoped.notes) == 2

    all_read = load.load_brain(proj, all_projects=True)
    assert all_read.state == "ok" and all_read.scope == "all"
    assert {h.project for h in all_read.notes} == {"alpha", "beta"}


def test_load_brain_fts_query_and_kind_filter(tmp_path: Path) -> None:
    _, alpha, _ = _seed_vault(tmp_path)
    proj = _project(alpha, tmp_path)
    hits = load.load_brain(proj, query="LRU")
    assert [h.title for h in hits.notes] == ["Use LRU cache"]
    pitfalls = load.load_brain(proj, kind="pitfall")
    assert [h.title for h in pitfalls.notes] == ["Pyright needs all-extras"]


def test_load_brain_force_reindex_picks_up_manual_file(tmp_path: Path) -> None:
    vault, alpha, _ = _seed_vault(tmp_path)
    proj = _project(alpha, tmp_path)
    (vault / "projects" / "alpha" / "manual.md").write_text(
        "---\ntitle: Manual note\nkind: note\n---\nHand-written\n", encoding="utf-8"
    )
    read = load.load_brain(proj, force_reindex=True)
    assert any(h.title == "Manual note" for h in read.notes)


# ---------------------------------------------------------------- Pilot TUI tests


def _app(tmp_path: Path, appearance: themes.Appearance) -> BifrostApp:
    return BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=appearance,
        poll_interval=3600.0,
    )


def test_brain_tab_labels_nordic_and_neutral(tmp_path: Path) -> None:
    async def go() -> None:
        nordic = themes.Appearance(theme=themes.NORDIC, ascii_only=False, forced=False)
        app = _app(tmp_path, nordic)
        async with app.run_test() as pilot:
            await pilot.pause()
            tabs = app.query_one(TabbedContent)
            assert "Mimir" in str(tabs.get_tab("brain").label)
            await pilot.press("t")
            await pilot.pause()
            assert str(tabs.get_tab("brain").label) == "Brain"

    anyio.run(go)


def test_brain_tab_lists_notes_filters_and_creates_note(tmp_path: Path) -> None:
    async def go() -> None:
        vault, alpha, _ = _seed_vault(tmp_path)
        write_user_config(f'[brain]\nvault_path = "{vault}"\n')
        app = _app(tmp_path, themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=True))
        app.selected = _project(alpha, tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            app.query_one(TabbedContent).active = "brain"
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = app.query_one("#brain-table", DataTable)
            assert table.row_count == 2
            doc_src = app.query_one("#brain-view", MarkdownViewer).document.source
            assert "Use LRU cache" in doc_src or "Pyright" in doc_src

            # Cycle kind (`i`) -> decision
            await pilot.press("i")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert table.row_count == 1
            assert "kind: decision" in str(app.query_one("#brain-state", Static).render())

            # Toggle all-projects (`v`)
            await pilot.press("v")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "scope: all" in str(app.query_one("#brain-state", Static).render())

            # Search (`/`) + esc clear
            await pilot.press("slash")
            await pilot.pause()
            assert app.query_one("#brain-filter", Input).display is True
            await pilot.press("escape")
            await pilot.pause()
            assert app.query_one("#brain-filter", Input).display is False

            # New note modal (`n`)
            await pilot.press("n")
            await pilot.pause()
            app.screen.query_one("#note-title", Input).value = "TUI captured decision"
            app.screen.query_one("#note-body", Input).value = "Captured via modal"
            await pilot.press("ctrl+s")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert any(
                "tui-captured-decision" in p.name
                for p in (vault / "projects" / "alpha").glob("2026-*.md")
            )

    anyio.run(go)


def test_brain_tab_narrow_floor_60x16_renders_cleanly(tmp_path: Path) -> None:
    async def go() -> None:
        _seed_vault(tmp_path)
        app = _app(tmp_path, themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=True))
        async with app.run_test(size=(60, 16)) as pilot:
            app.query_one(TabbedContent).active = "brain"
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.has_class("-narrow")
            assert brain_config.load_config().vault_path is not None

    anyio.run(go)


def test_n_on_queue_and_phase_screen_attaches_notes_to_norn(tmp_path: Path) -> None:
    from bifrost import core
    from bifrost.tui.brain_modal import NewNoteScreen
    from bifrost.tui.screens import PhaseScreen
    from tests.conftest import phase, settle_workers

    vault = tmp_path / "vault"
    brain.init_vault(vault)
    write_user_config(f'[brain]\nvault_path = "{vault}"\n')

    repo = make_repo(tmp_path / "slicer")
    state_root = tmp_path / "state"
    proj_dir = state_root / "slicer-11223344"
    proj_dir.mkdir(parents=True)
    db = proj_dir / "state.db"
    con = core.open_db(db)
    try:
        phase(con, "ut-1", priority=1)
        phase(con, "ut-2", priority=2)
    finally:
        con.close()

    registry = tmp_path / "projects.toml"
    registry.write_text(f'[projects.slicer-11223344]\npath = "{repo}"\n', encoding="utf-8")

    async def go() -> None:
        app = BifrostApp(
            state_root=state_root,
            registry=registry,
            appearance=themes.Appearance(theme=themes.NEUTRAL, ascii_only=True, forced=True),
            poll_interval=3600.0,
        )
        async with app.run_test(size=(120, 35)) as pilot:
            await settle_workers(app, pilot)

            # Stay on the default Queue tab (cursor is on ut-1) and press `n`
            assert app.query_one(TabbedContent).active == "queue"
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, NewNoteScreen)
            modal_title = str(app.screen.query_one("#note-dialog-title", Static).render())
            assert "ut-1" in modal_title
            app.screen.query_one("#note-title", Input).value = "Watch retries"
            app.screen.query_one("#note-body", Input).value = "Preserve idempotency key"
            app.screen.query_one("#note-tags", Input).value = "worker"
            await pilot.press("ctrl+s")
            await settle_workers(app, pilot)

            proj = app.selected
            assert proj is not None
            ut1_notes = load.phase_brain_notes(proj, "ut-1")
            ut2_notes = load.phase_brain_notes(proj, "ut-2")
            assert len(ut1_notes) == 1
            assert ut1_notes[0].phase == "ut-1"
            assert "ut-1" in ut1_notes[0].branch
            assert ut1_notes[0].title == "Watch retries"
            assert ut2_notes == ()

            # Open ut-1 PhaseScreen and verify the note is displayed
            app._open_phase("ut-1")  # pyright: ignore[reportPrivateUsage]
            await settle_workers(app, pilot)
            assert isinstance(app.screen, PhaseScreen)
            detail_before = str(app.screen.query_one("#detail-text", Static).render())
            assert "notes (1):" in detail_before
            assert "Watch retries" in detail_before
            assert "Preserve idempotency key" in detail_before

            # Press `n` inside PhaseScreen to add a second note for ut-1
            await pilot.press("n")
            await pilot.pause()
            assert isinstance(app.screen, NewNoteScreen)
            app.screen.query_one("#note-title", Input).value = "Second note"
            app.screen.query_one("#note-body", Input).value = "Added inside phase screen"
            await pilot.press("ctrl+s")
            await settle_workers(app, pilot)

            assert isinstance(app.screen, PhaseScreen)
            detail_after = str(app.screen.query_one("#detail-text", Static).render())
            assert "notes (2):" in detail_after
            assert "Second note" in detail_after

            # Verify Brain tab also shows the phase badge and metadata
            await pilot.press("escape")
            await pilot.pause()
            app.query_one(TabbedContent).active = "brain"
            await settle_workers(app, pilot)
            meta = str(app.query_one("#brain-meta", Static).render())
            assert "phase: ut-1" in meta

    anyio.run(go)
