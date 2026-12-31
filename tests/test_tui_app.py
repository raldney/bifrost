"""The Textual app, driven with Pilot on a temporary state root. Skipped without the `tui` extra."""

import asyncio
import re
import sqlite3
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.app import App
from textual.widgets import OptionList, Static, TabbedContent

from bifrost.tui import themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.themes import NEUTRAL, NORDIC, resolve_appearance

RUNE = "ᛒ"
TOO_SMALL = "terminal too small (needs 60x16)"


def make_projects(state_root: Path, *folders: str) -> None:
    for folder in folders:
        (state_root / folder).mkdir(parents=True)
        sqlite3.connect(state_root / folder / "state.db").close()


def make_app(
    tmp_path: Path, *, theme: str = NORDIC, forced: bool = False, project: str | None = None
) -> BifrostApp:
    appearance = themes.Appearance(theme=theme, ascii_only=forced, forced=forced)
    return BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=appearance,
        project=project,
    )


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


def option_names(app: App[None]) -> list[str]:
    options = app.query_one("#projects", OptionList)
    prompts = [str(options.get_option_at_index(i).prompt) for i in range(options.option_count)]
    return [prompt.split()[0] for prompt in prompts]


def tab_label(app: App[None], pane_id: str) -> str:
    return str(app.query_one(TabbedContent).get_tab(pane_id).label)


def test_lists_projects_from_the_state_root_and_creates_nothing(tmp_path: Path):
    make_projects(tmp_path / "state", "alpha-1a2b3c4d", "beta-5e6f7a8b")
    (tmp_path / "state" / "empty-00000000").mkdir()  # no database: not a project
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    async def scenario() -> list[str]:
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            return option_names(app)

    assert run(scenario) == ["alpha", "beta"]
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_project_flag_preselects_the_project(tmp_path: Path):
    make_projects(tmp_path / "state", "alpha-1a2b3c4d", "beta-5e6f7a8b")

    async def scenario() -> int | None:
        app = make_app(tmp_path, project="beta")
        async with app.run_test(size=(100, 30)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            return app.query_one("#projects", OptionList).highlighted

    assert run(scenario) == 1


def test_t_switches_theme_and_labels(tmp_path: Path):
    async def scenario() -> list[tuple[str, str]]:
        app = make_app(tmp_path)
        seen: list[tuple[str, str]] = []
        async with app.run_test(size=(100, 30)) as pilot:
            seen.append((app.theme, tab_label(app, "queue")))
            await pilot.press("t")
            await pilot.pause()
            seen.append((app.theme, tab_label(app, "queue")))
            await pilot.press("t")
            await pilot.pause()
            seen.append((app.theme, tab_label(app, "queue")))
        return seen

    assert run(scenario) == [
        (NORDIC, "Norns · queue"),
        (NEUTRAL, "Queue"),
        (NORDIC, "Norns · queue"),
    ]


def test_rune_shows_in_nordic_and_never_in_neutral(tmp_path: Path):
    async def scenario() -> tuple[str, str]:
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            nordic_frame = app.export_screenshot()
            await pilot.press("t")
            await pilot.pause()
            neutral_frame = app.export_screenshot()
        return nordic_frame, neutral_frame

    nordic_frame, neutral_frame = run(scenario)
    assert RUNE in nordic_frame
    assert RUNE not in neutral_frame


def test_no_color_keeps_neutral_and_ignores_t_and_shows_no_rune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("NO_COLOR", "1")
    appearance = resolve_appearance(flag=NORDIC, env={"NO_COLOR": "1"}, config_theme=None)
    app = BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=appearance,
    )

    async def scenario() -> tuple[str, str, str]:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.press("t")
            await pilot.pause()
            return app.theme, tab_label(app, "queue"), app.export_screenshot()

    theme, label, frame = run(scenario)
    assert theme == NEUTRAL
    assert label == "Queue"
    assert RUNE not in frame


def test_50_by_12_shows_only_the_too_small_message(tmp_path: Path):
    async def scenario() -> tuple[bool, str]:
        app = make_app(tmp_path)
        async with app.run_test(size=(50, 12)) as pilot:
            await pilot.pause()
            message = app.query_one("#too-small", Static)
            return message.region.area > 0, app.query_one("#tabs").region.area == 0

    shown, tabs_hidden = run(scenario)
    assert shown
    assert tabs_hidden


@pytest.mark.parametrize(("size", "small"), [((60, 16), False), ((59, 16), True), ((60, 15), True)])
def test_the_floor_is_60_by_16(tmp_path: Path, size: tuple[int, int], small: bool):
    async def scenario() -> bool:
        app = make_app(tmp_path)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            return app.query_one("#tabs").region.area > 0

    assert run(scenario) is not small


def test_too_small_message_text_is_exact(tmp_path: Path):
    async def scenario() -> str:
        app = make_app(tmp_path)
        async with app.run_test(size=(50, 12)) as pilot:
            await pilot.pause()
            return str(app.query_one("#too-small", Static).render())

    assert TOO_SMALL in run(scenario)


def test_q_quits(tmp_path: Path):
    async def scenario() -> bool:
        app = make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            await pilot.press("q")
            await pilot.pause()
            return app.is_running

    assert run(scenario) is False


def test_tcss_has_no_literal_colors():
    css = (Path(themes.__file__).parent / "tui.tcss").read_text(encoding="utf-8")
    assert re.search(r"#[0-9a-fA-F]{3,8}\b", css) is None
    assert "rgb(" not in css
    assert "ansi_" not in css


def test_textual_themes_are_named_and_dark():
    from bifrost.tui.themes import build_textual_themes

    nordic, neutral = build_textual_themes()
    assert (nordic.name, neutral.name) == (NORDIC, NEUTRAL)
    assert nordic.dark and neutral.dark


def test_the_users_colors_are_the_ones_the_app_draws_with(tmp_path: Path):
    colors = {"primary": "#BD93F9", "bridge-red": "#FF5555"}
    appearance = resolve_appearance(flag=None, env={}, config_theme=None, colors=colors)
    app = BifrostApp(
        state_root=tmp_path / "state",
        registry=tmp_path / "projects.toml",
        appearance=appearance,
    )

    async def scenario() -> dict[str, str]:
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("t")  # the colors stay under the other theme too
            return app.get_css_variables()

    variables = run(scenario)
    assert app.theme == NEUTRAL
    assert variables["primary"] == "#BD93F9"
    assert variables["bridge-red"] == "#FF5555"
    assert variables["bridge-green"] == "#7A7A7A"
