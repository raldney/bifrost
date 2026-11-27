"""The Norse effects in the running app, driven with Pilot: the bridge bar and its count, the header
band, the runic frame titles, Heimdall's count, the Gjallarhorn flash (once, never with reduced
motion), the empty-state arc, `t` removing every effect glyph, NO_COLOR, and the 60x16 floor.
Skipped without the `tui` extra."""

import html
import re
import sqlite3
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.containers import Vertical
from textual.pilot import Pilot
from textual.widgets import Footer, Static, TabbedContent

from bifrost import core
from bifrost.tui import norse, themes
from bifrost.tui.app import BifrostApp
from bifrost.tui.bridge import Bridge
from bifrost.tui.themes import NEUTRAL, NORDIC
from tests.conftest import commit_file

ALPHA = "alpha-1a2b3c4d"
TABS = ("queue", "reviews", "agents", "memory", "events")


def make_app(
    state: tuple[Path, Path],
    *,
    theme: str = NORDIC,
    reduced_motion: bool = False,
    no_color: bool = False,
) -> BifrostApp:
    state_root, registry = state
    if no_color:
        appearance = themes.resolve_appearance(flag=None, env={"NO_COLOR": "1"}, config_theme=None)
    else:
        appearance = themes.Appearance(
            theme=theme, ascii_only=False, forced=False, reduced_motion=reduced_motion
        )
    return BifrostApp(
        state_root=state_root,
        registry=registry,
        appearance=appearance,
        project="alpha",
        poll_interval=3600.0,
        clock=lambda: 1_800_000_000.0,
    )


def run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    import asyncio

    return asyncio.run(scenario())


async def settle(pilot: Pilot[Any]) -> None:
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def screen_text(app: BifrostApp) -> str:
    """The rendered screen as plain text (the export without its markup)."""
    svg = app.export_screenshot()
    return html.unescape(re.sub(r"<[^>]+>", "", svg)).replace("\xa0", " ")


def effect_glyphs_on(text: str) -> set[str]:
    return {char for char in text if char in norse.effect_glyphs()}


@pytest.fixture(autouse=True)
def fixed_tz(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    yield


@pytest.fixture
def state(world: dict[str, Path], tmp_path: Path) -> tuple[Path, Path]:
    return world["alpha"].parents[1], tmp_path / "projects.toml"


def app_agents_of(state: tuple[Path, Path]) -> list[object]:
    """The agents the seeded project shows, read the way the app reads them."""
    from bifrost import overview

    project = next(p for p in overview.discover(state[0], state[1]) if p.name == "alpha")
    return list(overview.agents(project))


# ── the bridge bar and the header ─────────────────────────────────────────────────────────────


def test_nordic_shows_the_bridge_with_the_merged_count_and_the_band_header(
    state: tuple[Path, Path],
):
    async def scenario() -> tuple[str, bool, str]:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            bridge = app.query_one(Bridge)
            return screen_text(app), bridge.display, app.title

    text, shown, title = run(scenario)
    assert shown is True
    assert "0/3 crossed" in text
    assert norse.BAR_FILLED in text
    assert title == "ᚠᚢᚦᚨᚱᚲ ᛒ bifrost ᚲᚱᚨᚦᚢᚠ"
    assert "ᚠᚢᚦᚨᚱᚲ" in text


def test_nordic_bar_counts_a_merged_phase(state: tuple[Path, Path], world: dict[str, Path]):
    con = core.open_db(world["alpha"])
    try:
        con.execute("UPDATE phases SET merged_sha = 'abc123' WHERE id = 'p-3'")
        con.commit()
    finally:
        con.close()

    async def scenario() -> str:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            return screen_text(app)

    assert "1/3 crossed" in run(scenario)


def test_the_bridge_takes_the_banner_colors_after_t(state: tuple[Path, Path]):
    async def scenario() -> tuple[str | None, str | None]:
        app = make_app(state, theme=NEUTRAL)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            await pilot.press("t")
            await pilot.pause()
            nordic = app.query_one(Bridge).palette.get("bridge-red")
            await pilot.press("t")
            await pilot.pause()
            neutral = app.query_one(Bridge).palette.get("bridge-red")
        return nordic, neutral

    nordic, neutral = run(scenario)
    assert nordic == "#e8553d"
    assert neutral == "#7A7A7A"


def test_nordic_frame_titles_carry_their_runes(state: tuple[Path, Path]):
    async def scenario() -> dict[str, str]:
        app = make_app(state)
        titles: dict[str, str] = {}
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            titles["projects"] = str(app.query_one("#projects").border_title)
            titles["queue"] = str(app.query_one("#queue-pane").border_title)
            for tab in TABS[1:]:
                app.query_one(TabbedContent).active = tab
                await pilot.pause()
                titles[tab] = str(app.query_one(f"#{tab}-pane").border_title)
        return titles

    titles = run(scenario)
    assert titles["projects"].startswith("ᚱ ")
    assert titles["queue"].startswith("ᚾ ")
    assert titles["reviews"].startswith("ᛏ ")
    assert titles["agents"].startswith("ᛉ ")
    assert titles["memory"].startswith("ᛟ ")
    assert titles["events"].startswith("\u16b7 ")  # gebo


def test_nordic_panels_have_double_borders_and_neutral_keeps_round_ones(
    state: tuple[Path, Path],
):
    async def scenario() -> tuple[str, str, str]:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            nordic_projects = str(app.query_one("#projects").styles.border_left[0])
            nordic_pane = str(app.query_one("#queue-pane").styles.border_left[0])
            app.action_toggle_theme()
            await pilot.pause()
            neutral_projects = str(app.query_one("#projects").styles.border_left[0])
        return nordic_projects, nordic_pane, neutral_projects

    assert run(scenario) == ("double", "double", "round")


def test_nordic_header_shows_heimdalls_watch_and_neutral_shows_plain_count(
    state: tuple[Path, Path],
):
    async def scenario() -> tuple[str, str, int]:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            nordic_sub = app.sub_title
            app.action_toggle_theme()
            await pilot.pause()
            neutral_sub = app.sub_title
            count = len(app_agents_of(state))
        return nordic_sub, neutral_sub, count

    nordic_sub, neutral_sub, count = run(scenario)
    assert nordic_sub == "ᛉ " + f"{count} watching"
    assert neutral_sub == norse.watch_label(count, NEUTRAL, ascii_only=False)


# ── `t` and the plain paths ───────────────────────────────────────────────────────────────────


def test_t_removes_every_effect_glyph_from_every_tab(state: tuple[Path, Path]):
    async def scenario() -> tuple[set[str], list[set[str]]]:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            nordic_seen = effect_glyphs_on(screen_text(app))
            neutral_seen: list[set[str]] = []
            app.action_toggle_theme()
            await pilot.pause()
            for tab in TABS:
                app.query_one(TabbedContent).active = tab
                await pilot.pause()
                neutral_seen.append(effect_glyphs_on(screen_text(app)))
        return nordic_seen, neutral_seen

    nordic_seen, neutral_seen = run(scenario)
    assert {"ᚠ", norse.BAR_FILLED} <= nordic_seen
    assert all(seen == set() for seen in neutral_seen)


def test_no_color_never_shows_an_effect_and_t_does_nothing(state: tuple[Path, Path]):
    async def scenario() -> tuple[str, bool, str]:
        app = make_app(state, no_color=True)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            await pilot.press("t")
            await pilot.pause()
            return screen_text(app), app.query_one(Bridge).display, app.sub_title

    text, bridge_shown, sub_title = run(scenario)
    assert effect_glyphs_on(text) == set()
    assert bridge_shown is False
    assert "crossed" not in text
    assert sub_title == norse.watch_label(len(app_agents_of(state)), NEUTRAL, ascii_only=True)


def test_the_60_by_16_floor_keeps_every_tab_and_the_footer(state: tuple[Path, Path]):
    async def scenario() -> tuple[list[bool], bool, bool, bool]:
        app = make_app(state)
        async with app.run_test(size=(60, 16)) as pilot:
            await settle(pilot)
            tabs = [bool(app.query(f"#{tab}")) for tab in TABS]
            body = app.query_one("#tabs").region
            table = app.query_one("#queue-table").region
            footer = app.query_one(Footer).region
            return tabs, body.height > 0, table.height > 0, footer.height > 0

    tabs, body_visible, table_visible, footer_visible = run(scenario)
    assert all(tabs)
    assert body_visible
    assert table_visible
    assert footer_visible


# ── the flash ─────────────────────────────────────────────────────────────────────────────────


def add_pending_review(world: dict[str, Path], repo: Path) -> None:
    con = core.open_db(world["alpha"])
    try:
        started = core.start_phase(con, repo, "gemini-9", "p-3", fetch=False)
        commit_file(Path(started["worktree"]), "c.txt", "fresh\n")
        core.request_review(con, Path(started["worktree"]), "gemini-9", "novo", "ok")
    finally:
        con.close()


def test_a_new_pending_review_flashes_the_bridge_once(
    state: tuple[Path, Path], world: dict[str, Path], repo: Path
):
    async def scenario() -> tuple[int, int, int]:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            bridge = app.query_one(Bridge)
            before = bridge.flashes
            add_pending_review(world, repo)
            await app.poll_now()
            await settle(pilot)
            after_one = bridge.flashes
            await app.poll_now()
            await settle(pilot)
            after_two = bridge.flashes
        return before, after_one, after_two

    before, after_one, after_two = run(scenario)
    assert before == 0
    assert after_one == 1
    assert after_two == 1


def test_reduced_motion_never_flashes(state: tuple[Path, Path], world: dict[str, Path], repo: Path):
    async def scenario() -> int:
        app = make_app(state, reduced_motion=True)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            add_pending_review(world, repo)
            await app.poll_now()
            await settle(pilot)
            return app.query_one(Bridge).flashes

    assert run(scenario) == 0


def test_the_flash_leaves_no_timer_running_when_it_ends(
    state: tuple[Path, Path], world: dict[str, Path], repo: Path
):
    async def scenario() -> bool:
        app = make_app(state)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            add_pending_review(world, repo)
            await app.poll_now()
            await pilot.pause(delay=1.0)
            return app.query_one(Bridge).sweeping

    assert run(scenario) is False


# ── the empty-state arc ───────────────────────────────────────────────────────────────────────


def empty_project(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "state"
    (root / "alpha-1a2b3c4d").mkdir(parents=True)
    sqlite3.connect(root / "alpha-1a2b3c4d" / "state.db").close()
    return root, tmp_path / "projects.toml"


def test_the_arc_shows_above_the_empty_queue_in_nordic(tmp_path: Path):
    async def scenario(size: tuple[int, int], theme: str) -> tuple[bool, str]:
        app = make_app(empty_project(tmp_path), theme=theme)
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            art = app.query_one("#queue-art", Vertical)
            return art.display, screen_text(app)

    shown, text = run(lambda: scenario((100, 30), NORDIC))
    assert shown is True
    assert norse.ARC[0] in text
    assert "no phases yet" in text


@pytest.mark.parametrize(("size", "theme"), [((60, 16), NORDIC), ((100, 30), NEUTRAL)])
def test_the_arc_is_hidden_when_narrow_or_neutral(
    tmp_path: Path, size: tuple[int, int], theme: str
):
    async def scenario() -> bool:
        app = make_app(empty_project(tmp_path), theme=theme)
        async with app.run_test(size=size) as pilot:
            await settle(pilot)
            return app.query_one("#queue-art", Vertical).display

    assert run(scenario) is False


def test_the_empty_state_text_itself_is_unchanged(tmp_path: Path):
    async def scenario() -> str:
        app = make_app(empty_project(tmp_path))
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            return str(app.query_one("#queue-state", Static).render())

    assert "no phases yet: run `bifrost plan sync`" in run(scenario)


def test_project_with_a_database_has_a_bridge_even_when_empty(tmp_path: Path):
    async def scenario() -> str:
        app = make_app(empty_project(tmp_path))
        async with app.run_test(size=(100, 30)) as pilot:
            await settle(pilot)
            return screen_text(app)

    assert "crossed" not in run(scenario)  # no phases: no count, no line of text
