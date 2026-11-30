"""The Docs tab, driven with Pilot on a temporary state root and a temporary repository with
documents. Skipped without the `tui` extra, like `test_tui_app.py`."""

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.widgets import DataTable, MarkdownViewer, Static, TabbedContent, Tree

from bifrost import core, overview
from bifrost.tui import norse
from bifrost.tui.actions import REPO_UNKNOWN
from bifrost.tui.app import BifrostApp
from bifrost.tui.screens import PhaseScreen
from bifrost.tui.themes import NEUTRAL, NORDIC, Appearance
from tests.conftest import settle_workers

PROJECT = "alpha-1a2b3c4d"
UNIT_PATH = "docs/plans/unidades/ut-1.md"
UNIT_BODY = "Corpo da unidade um.\n"


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_repo(root: Path) -> Path:
    write(root / "docs/plans/roadmap.md", "# Roteiro\n\nPlano geral.\n")
    write(
        root / UNIT_PATH,
        '+++\nid = "pjc-1.4"\ntitle = "Unidade um"\nstatus = "active"\ndono = "time-a"\n+++\n'
        + UNIT_BODY,
    )
    write(root / "docs/specs/area/SPEC-a.md", "# Especificação A\n")
    return root


def make_state(state_root: Path, repo: Path, *, with_phase: bool = True) -> None:
    folder = state_root / PROJECT
    folder.mkdir(parents=True)
    con = core.open_db(folder / "state.db")
    try:
        if with_phase:
            core.upsert_phase(
                con, "pjc-1.4", plan="pjc", phase="1.4", slug="ut-1", title="Unidade um",
                instructions="instrucoes", base_branch="main", lane=None, priority=2,
                touches=[], plan_path=str(repo / UNIT_PATH),
            )  # fmt: skip
    finally:
        con.close()


def write_registry(path: Path, repo: Path | str) -> None:
    write(path, f'[projects.{PROJECT}]\npath = "{repo}"\n')


@pytest.fixture
def world(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = make_repo(tmp_path / "repo")
    state_root = tmp_path / "state"
    make_state(state_root, repo)
    registry = tmp_path / "projects.toml"
    write_registry(registry, repo)
    return state_root, registry, repo


def make_app(
    state_root: Path, registry: Path, *, theme: str = NORDIC, forced: bool = False
) -> BifrostApp:
    appearance = Appearance(theme=theme, ascii_only=forced, forced=forced)
    return BifrostApp(
        state_root=state_root, registry=registry, appearance=appearance, project="alpha"
    )


async def settle(app: BifrostApp, pilot: Any) -> None:
    await settle_workers(app, pilot)


async def open_docs(app: BifrostApp, pilot: Any) -> None:
    app.query_one(TabbedContent).active = "docs"
    await settle(app, pilot)


def leaves(app: BifrostApp) -> list[overview.Doc]:
    found: list[overview.Doc] = []

    def walk(node: Any) -> None:
        for child in node.children:
            if child.allow_expand:
                walk(child)
            else:
                found.append(child.data)

    walk(app.query_one("#docs-tree", Tree).root)
    return found


def group_labels(app: BifrostApp) -> list[str]:
    return [str(node.label) for node in app.query_one("#docs-tree", Tree).root.children]


def shown_path(app: BifrostApp) -> str | None:
    tree = app.query_one("#docs-tree", Tree)
    node = tree.cursor_node
    return node.data.path if node is not None and isinstance(node.data, overview.Doc) else None


def viewer_text(app: BifrostApp) -> str:
    return app.query_one("#docs-view", MarkdownViewer).document.source


def state_text(app: BifrostApp) -> str:
    return str(app.query_one("#docs-state", Static).render())


def test_docs_tab_lists_plans_units_and_specs_grouped_with_counts(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> tuple[list[str], list[str]]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            return group_labels(app), [d.path for d in leaves(app)]

    labels, paths = run(scenario)

    assert labels == ["Plans (1)", "Units (1)", "Specs (1)"]
    assert paths == ["docs/plans/roadmap.md", UNIT_PATH, "docs/specs/area/SPEC-a.md"]


def test_selecting_a_document_shows_its_body_and_header(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> tuple[str, str, str | None]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            app.query_one("#docs-tree", Tree).focus()
            while shown_path(app) != UNIT_PATH:
                await pilot.press("down")
            await pilot.press("enter")
            await settle(app, pilot)
            header = str(app.query_one("#docs-meta", Static).render())
            return viewer_text(app), header, shown_path(app)

    body, header, _ = run(scenario)

    assert body == UNIT_BODY  # the front matter is not shown
    assert "docs/plans/unidades/ut-1.md" in header
    assert "status: active" in header and "owner: time-a" in header


def test_slash_filters_by_title_or_path_and_enter_hands_focus_back_to_the_tree(
    world: tuple[Path, Path, Path],
):
    state_root, registry, _ = world

    async def scenario() -> tuple[list[overview.Doc], bool, str]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"ut")
            await settle(app, pilot)
            await pilot.press("enter")
            await pilot.pause()
            return leaves(app), isinstance(app.focused, Tree), group_labels(app)[0]

    docs, focused_tree, _ = run(scenario)

    assert [d.path for d in docs] == [UNIT_PATH]
    assert focused_tree


def test_escape_clears_the_docs_filter(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> tuple[int, bool]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            await pilot.press("slash")
            await pilot.press(*"zzz")
            await settle(app, pilot)
            hidden_all = len(leaves(app))
            await pilot.press("escape")
            await settle(app, pilot)
            return hidden_all, len(leaves(app))

    filtered, cleared = run(scenario)

    assert filtered == 0
    assert cleared == 3


def test_o_on_the_phase_screen_opens_the_unit_document(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> tuple[str | None, str, bool]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(app, pilot)
            app.query_one("#queue-table", DataTable).focus()
            await pilot.press("enter")
            await pilot.pause()
            opened = isinstance(app.screen, PhaseScreen)
            await pilot.press("o")
            await settle(app, pilot)
            return (
                shown_path(app),
                viewer_text(app),
                opened and not isinstance(app.screen, PhaseScreen),
            )

    path, body, closed = run(scenario)

    assert closed
    assert path == UNIT_PATH
    assert body == UNIT_BODY


def test_f_on_a_unit_jumps_to_its_phase_in_the_queue(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> tuple[str, str | None]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            app.query_one("#docs-tree", Tree).focus()
            while shown_path(app) != UNIT_PATH:
                await pilot.press("down")
            await pilot.press("enter")
            await settle(app, pilot)
            await pilot.press("f")
            await settle(app, pilot)
            table = app.query_one("#queue-table", DataTable)
            row = table.ordered_rows[table.cursor_row]
            return app.query_one(TabbedContent).active, str(row.key.value)

    tab, phase = run(scenario)

    assert tab == "queue"
    assert phase == "pjc-1.4"


def test_f_on_a_document_without_a_phase_refuses_and_stays(world: tuple[Path, Path, Path]):
    state_root, registry, _ = world

    async def scenario() -> str:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            app.query_one("#docs-tree", Tree).focus()
            await pilot.press("enter")  # the first node: a plan with no phase
            await settle(app, pilot)
            await pilot.press("f")
            await settle(app, pilot)
            return app.query_one(TabbedContent).active

    assert run(scenario) == "docs"


def test_sixty_by_sixteen_stacks_tree_over_viewer_and_everything_is_reachable(
    world: tuple[Path, Path, Path],
):
    state_root, registry, _ = world

    async def scenario() -> tuple[bool, bool, bool, str]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(60, 16)) as pilot:
            await open_docs(app, pilot)
            tree = app.query_one("#docs-tree", Tree)
            viewer = app.query_one("#docs-view", MarkdownViewer)
            stacked = tree.region.y < viewer.region.y and tree.region.width == viewer.region.width
            visible = tree.region.height > 0 and viewer.region.height > 0
            tree.focus()
            while shown_path(app) != UNIT_PATH:
                await pilot.press("down")
            await pilot.press("enter")
            await settle(app, pilot)
            return stacked, visible, app.screen.has_class("-too-small"), viewer_text(app)

    stacked, visible, too_small, body = run(scenario)

    assert stacked and visible
    assert not too_small
    assert body == UNIT_BODY


def test_nordic_tab_and_frame_carry_the_rune_and_neutral_carries_none(
    world: tuple[Path, Path, Path],
):
    state_root, registry, _ = world

    async def scenario(theme: str, forced: bool) -> tuple[str, str]:
        app = make_app(state_root, registry, theme=theme, forced=forced)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            label = str(app.query_one(TabbedContent).get_tab("docs").label)
            frame = str(app.query_one("#docs-pane").border_title)
            return label, frame

    assert run(lambda: scenario(NORDIC, False)) == (
        "Eddas · docs",
        f"{norse.RUNES['docs']} Eddas · docs",
    )
    label, frame = run(lambda: scenario(NEUTRAL, True))
    assert (label, frame) == ("Docs", "Docs")
    assert not any(char in frame for char in norse.effect_glyphs())


def test_r_reloads_the_documents_from_disk(world: tuple[Path, Path, Path]):
    state_root, registry, repo = world

    async def scenario() -> tuple[int, int]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            before = len(leaves(app))
            write(repo / "docs/plans/novo.md", "# Novo\n")
            app.query_one("#docs-tree", Tree).focus()
            await pilot.press("r")
            await settle(app, pilot)
            return before, len(leaves(app))

    assert run(scenario) == (3, 4)


def test_repo_unknown_says_why_and_lists_nothing(tmp_path: Path, world: tuple[Path, Path, Path]):
    state_root, registry, _ = world
    write_registry(registry, tmp_path / "nao-existe")

    async def scenario() -> tuple[int, str]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            return len(leaves(app)), state_text(app)

    count, text = run(scenario)

    assert count == 0
    assert text == REPO_UNKNOWN


def test_a_repository_without_documents_says_which_globs_it_searched(tmp_path: Path):
    repo = tmp_path / "vazio"
    repo.mkdir()
    state_root = tmp_path / "state"
    make_state(state_root, repo, with_phase=False)
    registry = tmp_path / "projects.toml"
    write_registry(registry, repo)

    async def scenario() -> str:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            return state_text(app)

    text = run(scenario)

    assert text.startswith("no documents found in ")
    assert "docs/plans/*.md" in text


def test_a_document_over_one_megabyte_shows_a_message_not_a_crash(
    tmp_path: Path, world: tuple[Path, Path, Path]
):
    _, _, repo = world
    write(repo / "docs/plans/grande.md", "# Grande\n" + "x" * (1024 * 1024))
    state_root = tmp_path / "state2"
    make_state(state_root, repo)
    registry = tmp_path / "projects2.toml"
    write_registry(registry, repo)

    async def scenario() -> tuple[str, str]:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            app.query_one("#docs-tree", Tree).focus()
            while shown_path(app) != "docs/plans/grande.md":
                await pilot.press("down")
            await pilot.press("enter")
            await settle(app, pilot)
            return state_text(app), viewer_text(app)

    text, body = run(scenario)

    assert "over 1 MB" in text
    assert body == ""


def test_the_docs_tab_writes_nothing_in_the_repository(world: tuple[Path, Path, Path]):
    state_root, registry, repo = world
    before = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))

    async def scenario() -> None:
        app = make_app(state_root, registry)
        async with app.run_test(size=(100, 30)) as pilot:
            await open_docs(app, pilot)
            app.query_one("#docs-tree", Tree).focus()
            await pilot.press("enter")
            await settle(app, pilot)

    run(scenario)

    assert sorted(str(p.relative_to(repo)) for p in repo.rglob("*")) == before
    assert not (repo / ".bifrost").exists()
