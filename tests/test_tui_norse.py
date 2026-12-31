"""The pure rules of the Norse effects: the rune table, the bridge bar's progress math and widths,
the header ornament's shrink rules, the frame and watch labels, the flash trigger, the motion gate,
and the theme variables of the three bridge bands. No Textual needed."""

import pytest

from bifrost.overview import QueueItem
from bifrost.tui import norse, themes
from bifrost.tui.themes import NEUTRAL, NORDIC


def item(phase: str, status: str) -> QueueItem:
    return QueueItem(
        id=phase, title=phase, priority=2, lane=None, status=status, agent=None, branch="b"
    )


def bar_text(cells: tuple[norse.BridgeCell, ...]) -> str:
    return "".join(cell.glyph for cell in cells)


# ── rune table ────────────────────────────────────────────────────────────────────────────────


def test_each_panel_has_one_elder_futhark_rune():
    assert norse.RUNES == {
        "projects": "\u16b1",  # ᚱ
        "queue": "\u16be",  # ᚾ
        "reviews": "\u16cf",  # ᛏ
        "agents": "\u16c9",  # ᛉ
        "memory": "\u16df",  # ᛟ
        "events": "\u16b7",  # gebo
        "docs": "\u16a8",  # ᚨ ansuz
        "brain": "\u16d7",  # ᛗ mannaz
        "dash": "ᛇ",
        "live": "\u16b2",  # kaunan
    }


def test_the_band_is_the_futhark_row_and_its_mirror_closes_the_ornament():
    assert norse.BAND_RUNES == "ᚠᚢᚦᚨᚱᚲ"
    assert norse.BAND_RUNES[::-1] == "ᚲᚱᚨᚦᚢᚠ"


# ── header ornament ───────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("width", [80, 100, 120])
def test_wide_nordic_header_is_flanked_by_the_band(width: int):
    assert norse.header_title(NORDIC, ascii_only=False, width=width) == ("ᚠᚢᚦᚨᚱᚲ ᛒ bifrost ᚲᚱᚨᚦᚢᚠ")


@pytest.mark.parametrize("width", [60, 79])
def test_narrow_nordic_header_shrinks_to_the_rune_and_name(width: int):
    assert norse.header_title(NORDIC, ascii_only=False, width=width) == "ᛒ bifrost"


@pytest.mark.parametrize("width", [60, 80, 120])
def test_neutral_and_ascii_headers_have_no_ornament(width: int):
    assert norse.header_title(NEUTRAL, ascii_only=False, width=width) == "bifrost"
    assert norse.header_title(NORDIC, ascii_only=True, width=width) == "bifrost"


# ── frame titles and the watch count ──────────────────────────────────────────────────────────


def test_nordic_frame_title_gets_its_rune_and_neutral_does_not():
    assert norse.frame_title("agents", "Watch · agents", NORDIC, ascii_only=False) == (
        "ᛉ Watch · agents"
    )
    assert norse.frame_title("agents", "Agents", NEUTRAL, ascii_only=False) == "Agents"
    assert norse.frame_title("agents", "Agents", NORDIC, ascii_only=True) == "Agents"


def test_nordic_watch_count_leads_with_heimdalls_rune():
    assert norse.watch_label(3, NORDIC, ascii_only=False) == "ᛉ 3 watching"


def test_neutral_watch_count_is_plain_and_singular_when_one():
    assert norse.watch_label(3, NEUTRAL, ascii_only=False) == "3 agents"
    assert norse.watch_label(1, NEUTRAL, ascii_only=False) == "1 agent"
    assert norse.watch_label(0, NEUTRAL, ascii_only=True) == "0 agents"


# ── progress math ─────────────────────────────────────────────────────────────────────────────


def test_progress_counts_merged_phases_out_of_all_phases():
    queue = [item("a", "MERGED"), item("b", "IN_PROGRESS"), item("c", "OPEN")]
    assert norse.progress(queue) == (1, 3)


def test_progress_of_an_empty_queue_is_zero_of_zero():
    assert norse.progress([]) == (0, 0)


def test_progress_label_for_partial_all_merged_and_zero_total():
    assert norse.progress_label(7, 12) == "7/12 crossed"
    assert norse.progress_label(12, 12) == "12/12 crossed"
    assert norse.progress_label(0, 0) == ""


def test_progress_clamps_out_of_range_counts():
    assert norse.progress_label(-1, 4) == "0/4 crossed"
    assert norse.progress_label(9, 4) == "4/4 crossed"
    assert norse.filled_cells(9, 4, 20) == 20


@pytest.mark.parametrize(
    ("merged", "total", "width", "expected"),
    [
        (0, 12, 40, 0),
        (6, 12, 40, 20),
        (7, 12, 40, 23),  # floor: the bar is full only when everything is merged
        (12, 12, 40, 40),
        (0, 0, 40, 0),  # zero total: an empty bar, never a division by zero
        (3, 12, 0, 0),
    ],
)
def test_filled_cells_is_the_floor_of_the_share(merged: int, total: int, width: int, expected: int):
    assert norse.filled_cells(merged, total, width) == expected


# ── the bridge line: widths, roles, ASCII ─────────────────────────────────────────────────────


@pytest.mark.parametrize("width", [60, 80, 120])
def test_bridge_fills_the_width_with_the_label_at_the_end(width: int):
    cells = norse.bridge_line(7, 12, width, ascii_only=False)
    assert cells is not None
    assert len(cells) == width
    assert bar_text(cells).endswith(" 7/12 crossed")


def test_bridge_filled_part_is_the_merged_share_and_the_rest_is_dim():
    cells = norse.bridge_line(7, 12, 80, ascii_only=False)
    assert cells is not None
    bar = [cell for cell in cells if cell.role != "label"]
    filled = [cell for cell in bar if cell.glyph == norse.BAR_FILLED]
    unlit = [cell for cell in bar if cell.glyph == norse.BAR_UNLIT]
    assert len(filled) == norse.filled_cells(7, 12, len(bar))
    assert {cell.role for cell in unlit} == {"unlit"}
    assert all(cell.role.startswith("band-") for cell in filled)


def test_bridge_filled_cells_go_through_the_three_bands_in_order():
    cells = norse.bridge_line(12, 12, 60, ascii_only=False)
    assert cells is not None
    roles = [cell.role for cell in cells if cell.role != "label"]
    assert roles[0] == "band-0"
    assert roles[-1] == "band-2"
    assert roles == sorted(roles)  # the bands never go back


def test_bridge_with_zero_total_is_an_unlit_bar_and_no_label():
    cells = norse.bridge_line(0, 0, 60, ascii_only=False)
    assert cells is not None
    assert len(cells) == 60
    assert {cell.role for cell in cells} == {"unlit"}


def test_bridge_has_no_effect_in_ascii_only_mode():
    assert norse.bridge_line(7, 12, 80, ascii_only=True) is None


def test_bridge_is_hidden_when_too_narrow_for_the_bar():
    assert norse.bridge_line(7, 12, norse.MIN_BAR, ascii_only=False) is None


def test_sweep_brightens_a_window_that_moves_across_the_bar():
    starts = []
    for frame in range(norse.SWEEP_STEPS):
        cells = norse.bridge_line(0, 12, 60, ascii_only=False, sweep=frame)
        assert cells is not None
        lit = [i for i, cell in enumerate(cells) if cell.role == "sweep"]
        assert len(lit) == norse.SWEEP_WIDTH
        starts.append(lit[0])
    assert starts == sorted(starts)
    assert starts[0] == 0
    assert starts[-1] > starts[0]


def test_no_sweep_means_no_bright_cells():
    cells = norse.bridge_line(7, 12, 60, ascii_only=False, sweep=None)
    assert cells is not None
    assert all(cell.role != "sweep" for cell in cells)


# ── the banner, the arc and the glyph set ─────────────────────────────────────────────────────


def test_the_arc_is_three_rows_of_equal_width_and_mirror_symmetric():
    mirror = str.maketrans("╔╗╚╝", "╗╔╝╚")
    assert len(norse.ARC) == 3
    assert len({len(row) for row in norse.ARC}) == 1
    for row in norse.ARC:
        assert row.translate(mirror)[::-1] == row


def test_the_arc_is_wide_enough_for_a_pane_at_80_columns_and_small_enough_for_five_lines():
    assert len(norse.ARC) <= 5
    assert len(norse.ARC[0]) <= 40


def test_effect_glyphs_never_include_the_neutral_border_or_status_glyphs():
    neutral_glyphs = set("╭╮╰╯─│○●◐↺◆✗⊘✓·")
    assert not (norse.effect_glyphs() & neutral_glyphs)


def test_every_effect_glyph_is_outside_the_ascii_range():
    assert all(ord(glyph) > 127 for glyph in norse.effect_glyphs())


# ── the flash trigger ─────────────────────────────────────────────────────────────────────────


def test_a_new_pending_review_is_news():
    assert norse.arrived({1}, {1, 2}, set(), set()) is True


def test_a_newly_merged_phase_is_news():
    assert norse.arrived(set(), set(), {"p-1"}, {"p-1", "p-2"}) is True


def test_no_change_is_not_news_and_a_review_that_left_is_not_news():
    assert norse.arrived({1, 2}, {1, 2}, {"p-1"}, {"p-1"}) is False
    assert norse.arrived({1, 2}, {1}, {"p-1"}, {"p-1"}) is False


# ── the motion gate ───────────────────────────────────────────────────────────────────────────


def test_motion_runs_only_in_nordic_with_full_animation():
    assert norse.motion_allowed(
        NORDIC, ascii_only=False, reduced_motion=False, animation_level="full"
    )
    assert norse.motion_allowed(
        NORDIC, ascii_only=False, reduced_motion=False, animation_level="basic"
    )


@pytest.mark.parametrize(
    ("theme", "ascii_only", "reduced", "level"),
    [
        (NEUTRAL, False, False, "full"),
        (NORDIC, True, False, "full"),
        (NORDIC, False, True, "full"),
        (NORDIC, False, False, "none"),
    ],
)
def test_motion_is_off_for_neutral_ascii_reduced_motion_and_animation_none(
    theme: str, ascii_only: bool, reduced: bool, level: str
):
    assert not norse.motion_allowed(
        theme, ascii_only=ascii_only, reduced_motion=reduced, animation_level=level
    )


def test_fits_compares_both_dimensions():
    assert norse.fits(80, 24, norse.ART_FROM)
    assert not norse.fits(79, 24, norse.ART_FROM)
    assert not norse.fits(80, 23, norse.ART_FROM)


# ── theme variables: the bands come from the banner ───────────────────────────────────────────


def test_nordic_bridge_bands_are_the_banner_colors():
    nordic, _neutral = themes.build_textual_themes()
    assert nordic.variables["bridge-red"] == "#e8553d"
    assert nordic.variables["bridge-green"] == "#3fbf7f"
    assert nordic.variables["bridge-blue"] == "#4d7cf0"


def test_every_bridge_variable_exists_in_both_themes():
    nordic, neutral = themes.build_textual_themes()
    for name in norse.BRIDGE_VARIABLES:
        assert name in nordic.variables
        assert name in neutral.variables


def test_neutral_bridge_variables_are_plain_grey():
    _nordic, neutral = themes.build_textual_themes()
    for name in ("bridge-red", "bridge-green", "bridge-blue", "bridge-unlit", "bridge-sweep"):
        value = neutral.variables[name]
        red, green, blue = (int(value[i : i + 2], 16) for i in (1, 3, 5))
        assert red == green == blue


# ── reduced motion in the appearance ──────────────────────────────────────────────────────────


def test_the_reduced_motion_variable_is_read_from_the_environment():
    on = themes.resolve_appearance(
        flag=None, env={"BIFROST_REDUCED_MOTION": "1"}, config_theme=None
    )
    off = themes.resolve_appearance(flag=None, env={}, config_theme=None)
    assert on.reduced_motion is True
    assert off.reduced_motion is False


def test_reduced_motion_is_kept_when_no_color_forces_neutral():
    appearance = themes.resolve_appearance(
        flag=None, env={"NO_COLOR": "1", "BIFROST_REDUCED_MOTION": "1"}, config_theme=None
    )
    assert appearance.theme == NEUTRAL
    assert appearance.reduced_motion is True
