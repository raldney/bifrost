"""Snapshot tests of the main screen: 100x30, 80x24 and 60x16 in both themes, and NO_COLOR at 80x24.

The state is a seeded temporary project. The clock is fixed and the timestamps are rewritten to
fixed values, so ages and clock times do not move between runs; TZ is pinned to UTC. Snapshots live
in tests/__snapshots__/ (pytest-textual-snapshot, syrupy). Update them only with
`pytest tests/test_tui_snapshots.py --snapshot-update` after reading the diff. Skipped without the
`tui` extra."""

import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("textual")

from textual.pilot import Pilot

from bifrost.tui import themes
from bifrost.tui.app import BifrostApp
from tests.conftest import settle_workers

FIXED_NOW = 1_800_000_000.0  # 2027-01-15 08:00:00 UTC
ALPHA = "alpha-1a2b3c4d"
SIZES = {"100x30": (100, 30), "80x24": (80, 24), "60x16": (60, 16)}


@pytest.fixture(autouse=True)
def utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    time.tzset()


def freeze_times(db: Path) -> None:
    """Rewrite the seeded timestamps as fixed offsets from FIXED_NOW: ages are then exact."""
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE events SET ts = ? + id", (FIXED_NOW - 300,))
        con.execute(
            "UPDATE agents SET started_at = ?, last_seen = ?", (FIXED_NOW - 900, FIXED_NOW - 42)
        )
        con.commit()
    finally:
        con.close()


def seeded_app(world: dict[str, Path], tmp_path: Path, appearance: themes.Appearance) -> BifrostApp:
    freeze_times(world["alpha"])
    return BifrostApp(
        state_root=world["alpha"].parents[1],
        registry=tmp_path / "projects.toml",
        appearance=appearance,
        project="alpha",
        poll_interval=3600.0,
        clock=lambda: FIXED_NOW,
    )


async def settle(pilot: Pilot[Any]) -> None:
    await settle_workers(pilot.app, pilot)


def run_before(pilot: Pilot[Any]) -> Any:
    return settle(pilot)


@pytest.mark.parametrize("size", list(SIZES))
@pytest.mark.parametrize("theme", [themes.NORDIC, themes.NEUTRAL])
def test_main_screen_matches_the_snapshot(
    snap_compare: Callable[..., bool],
    world: dict[str, Path],
    tmp_path: Path,
    size: str,
    theme: str,
) -> None:
    appearance = themes.Appearance(theme=theme, ascii_only=False, forced=False)
    app = seeded_app(world, tmp_path, appearance)
    assert snap_compare(app, terminal_size=SIZES[size], run_before=run_before)


def test_no_color_main_screen_matches_the_snapshot(
    snap_compare: Callable[..., bool],
    world: dict[str, Path],
    tmp_path: Path,
) -> None:
    appearance = themes.resolve_appearance(flag=None, env={"NO_COLOR": "1"}, config_theme=None)
    app = seeded_app(world, tmp_path, appearance)
    assert snap_compare(app, terminal_size=SIZES["80x24"], run_before=run_before)
