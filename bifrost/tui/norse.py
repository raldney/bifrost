"""The Norse effects of the `nordic` theme. Pure: no Textual import, no I/O.

Every effect here is drawn only in `nordic` and never with ASCII-only output. `neutral`, NO_COLOR,
TERM=dumb and BIFROST_REDUCED_MOTION get none of them. Colors are not in this module: the widgets
read the theme variables (`bridge-red`, `bridge-green`, `bridge-blue`, `bridge-unlit`,
`bridge-sweep`), and `neutral` maps them to plain grey. Effects never carry information that is not
also a word on screen: the bar has its count, the header its word, the frames their labels.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from bifrost.overview import QueueItem
from bifrost.tui import themes

# Elder Futhark, one rune per panel, chosen for what the panel holds:
#   projects  ᚱ raidho: the ride, the road between realms (a project is a journey)
#   queue     ᚾ naudiz: need, the constraint the Norns weave (what must happen next)
#   reviews   ᛏ tiwaz: law and judgement (reviews and their verdicts)
#   agents    ᛉ algiz: the guard, the watch (Heimdall's watch)
#   memory    ᛟ othala: what is inherited and kept (durable facts)
#   events    gebo (U+16B7): the exchange, the gift passed between parties (messages between agents)
#   docs      ᚨ ansuz: the mouth of Odin, the spoken and written word (the Eddas are lore set
#             down in writing). Ansuz also sits in the header band, which is ornament, not a panel.
RUNES: Mapping[str, str] = {
    "projects": "ᚱ",
    "queue": "ᚾ",
    "reviews": "ᛏ",
    "agents": "ᛉ",
    "memory": "ᛟ",
    "events": "\u16b7",
    "docs": "ᚨ",
    "brain": "ᛗ",
    "dash": "ᛇ",
    "live": "\u16b2",
}
# The header band: fehu to kaunan. Reversed on the right it closes the ornament.
BAND_RUNES = "ᚠᚢᚦᚨᚱᚲ"
WATCH_RUNE = RUNES["agents"]

# Terminal sizes (columns, rows) at which each effect may draw. Below them the effect is hidden.
ORNAMENT_FROM = 80
FRAMES_FROM = (80, 20)
ART_FROM = (80, 24)

# The bridge bar: a filled part of heavy rules, an unlit part of dotted rules.
BAR_FILLED = "═"  # double rule, as the frames; Textual draws its own tab underline with ━
BAR_UNLIT = "┄"
LABEL_GAP = 1
MIN_BAR = 12
SWEEP_STEPS = 6  # frames of the shimmer; with SWEEP_INTERVAL_S in the widget, about 600 ms
SWEEP_WIDTH = 3  # cells brightened in each frame

BRIDGE_VARIABLES: tuple[str, ...] = (
    "bridge-red",
    "bridge-green",
    "bridge-blue",
    "bridge-unlit",
    "bridge-sweep",
)
# Role of a bar cell -> the theme variable that colors it.
ROLE_VARIABLES: Mapping[str, str] = {
    "band-0": "bridge-red",
    "band-1": "bridge-green",
    "band-2": "bridge-blue",
    "unlit": "bridge-unlit",
    "sweep": "bridge-sweep",
}  # the label has no entry: it takes the widget color, `text-muted`

# The arc above the empty queue: three rows, one per band, mirror-symmetric. Double rules, so it
# never looks like the round borders of `neutral`.
ARC: tuple[str, str, str] = (
    "          ╔══════════════╗          ",
    "     ╔══╝                  ╚══╗     ",
    "════════╝                  ╚════════",
)


@dataclass(frozen=True)
class BridgeCell:
    glyph: str
    role: str


def is_nordic(theme: str, *, ascii_only: bool) -> bool:
    return theme == themes.NORDIC and not ascii_only


def motion_allowed(
    theme: str, *, ascii_only: bool, reduced_motion: bool, animation_level: str
) -> bool:
    """Whether an animation may run: nordic, not reduced, and the app's animation level is not
    `none`."""
    return (
        is_nordic(theme, ascii_only=ascii_only) and not reduced_motion and animation_level != "none"
    )


def fits(width: int, height: int, minimum: tuple[int, int]) -> bool:
    return width >= minimum[0] and height >= minimum[1]


def header_title(theme: str, *, ascii_only: bool, width: int) -> str:
    """The header title. Wide nordic: the band on both sides. Narrow: the rune and the name only."""
    title = themes.app_title(theme, ascii_only=ascii_only)
    if not is_nordic(theme, ascii_only=ascii_only) or width < ORNAMENT_FROM:
        return title
    return f"{BAND_RUNES} {title} {BAND_RUNES[::-1]}"


def frame_title(panel: str, label: str, theme: str, *, ascii_only: bool) -> str:
    """The border title of a panel: its rune before the label in nordic, plain otherwise."""
    if not is_nordic(theme, ascii_only=ascii_only):
        return label
    return f"{RUNES[panel]} {label}"


def watch_label(count: int, theme: str, *, ascii_only: bool) -> str:
    """The header's agent count: Heimdall's rune in nordic, the plain count in neutral."""
    if is_nordic(theme, ascii_only=ascii_only):
        return f"{WATCH_RUNE} {count} watching"
    return f"{count} agent" if count == 1 else f"{count} agents"


def progress(queue: Sequence[QueueItem]) -> tuple[int, int]:
    """(merged phases, all phases) of a project's queue. Abandoned and dropped phases count in the
    total: the bar shows the plan as it is written."""
    merged = sum(1 for item in queue if themes.phase_status_key(item.status) == "merged")
    return merged, len(queue)


def crossed_ids(queue: Iterable[QueueItem]) -> set[str]:
    return {item.id for item in queue if themes.phase_status_key(item.status) == "merged"}


def filled_cells(merged: int, total: int, width: int) -> int:
    """Cells of the bar that are filled: the floor of the share, so a full bar means all merged."""
    if total <= 0 or width <= 0:
        return 0
    done = min(max(merged, 0), total)
    return width * done // total


def progress_label(merged: int, total: int) -> str:
    if total <= 0:
        return ""
    return f"{min(max(merged, 0), total)}/{total} crossed"


def _sweep_window(sweep: int | None, width: int) -> range:
    if sweep is None:
        return range(0)
    start = sweep * width // SWEEP_STEPS
    return range(start, start + SWEEP_WIDTH)


def bridge_line(
    merged: int, total: int, width: int, *, ascii_only: bool, sweep: int | None = None
) -> tuple[BridgeCell, ...] | None:
    """The bar, one cell per column: the filled part in the three bands (a third each, red, green,
    blue), the unlit part dim, and the count at the end. None when there is no bar to draw: ASCII
    output, or a width too small for the bar and its label."""
    if ascii_only:
        return None
    label = progress_label(merged, total)
    label_width = len(label) + LABEL_GAP if label else 0
    bar_width = width - label_width
    if bar_width < MIN_BAR:
        return None
    filled = filled_cells(merged, total, bar_width)
    window = _sweep_window(sweep, bar_width)
    cells = [_bar_cell(i, bar_width, filled, window) for i in range(bar_width)]
    if label:
        cells.append(BridgeCell(" ", "label"))
        cells.extend(BridgeCell(char, "label") for char in label)
    return tuple(cells)


def _bar_cell(index: int, width: int, filled: int, window: range) -> BridgeCell:
    if index in window:
        return BridgeCell(BAR_FILLED if index < filled else BAR_UNLIT, "sweep")
    if index < filled:
        return BridgeCell(BAR_FILLED, f"band-{index * 3 // width}")
    return BridgeCell(BAR_UNLIT, "unlit")


def arrived(
    previous_reviews: Iterable[int],
    reviews: Iterable[int],
    previous_crossed: Iterable[str],
    crossed: Iterable[str],
) -> bool:
    """A poll brought a review that was not waiting before, or a phase that just merged."""
    new_review = set(reviews) - set(previous_reviews)
    new_merge = set(crossed) - set(previous_crossed)
    return bool(new_review or new_merge)


def effect_glyphs() -> frozenset[str]:
    """Every non-ASCII glyph an effect can draw. A test scans neutral screens for none of them."""
    text = "".join(RUNES.values()) + BAND_RUNES
    text += themes.app_title(themes.NORDIC, ascii_only=False)
    text += BAR_FILLED + BAR_UNLIT + "".join(ARC)
    return frozenset(char for char in text if ord(char) > 127)
