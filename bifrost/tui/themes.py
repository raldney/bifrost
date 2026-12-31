"""Theme data and the rules that pick a theme. Pure: no Textual import at module level.

Themes are data. `nordic` is the default and uses the saga names next to the technical ones;
`neutral` uses the technical names only and a low-chroma palette. `NO_COLOR` or `TERM=dumb`
force `neutral` with ASCII glyphs, and nothing else overrides that.
"""

import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeIs

from bifrost.errors import BifrostError

if TYPE_CHECKING:
    from textual.theme import Theme

NORDIC = "nordic"
NEUTRAL = "neutral"
THEME_NAMES = (NORDIC, NEUTRAL)

_LABELS: Mapping[str, Mapping[str, str]] = {
    NORDIC: {
        "projects": "Realms · projects",
        "queue": "Norns · queue",
        "reviews": "Thing · reviews",
        "agents": "Watch · agents",
        "memory": "Runes · memory",
        "events": "Gjallarhorn · events",
        "docs": "Eddas · docs",
        "brain": "Mimir · brain",
        "dash": "Yggdrasil · dash",
        "live": "Forge · live",
        "waiting": "Thing · waiting",
        "verdicts": "Thing · verdicts",
        "detail": "Norns · phase",
    },
    NEUTRAL: {
        "projects": "Projects",
        "queue": "Queue",
        "reviews": "Reviews",
        "agents": "Agents",
        "memory": "Memory",
        "events": "Events",
        "docs": "Docs",
        "brain": "Brain",
        "dash": "Dash",
        "live": "Live",
        "waiting": "Waiting",
        "verdicts": "Verdicts",
        "detail": "Phase",
    },
}

# status -> (Unicode, ASCII fallback). Verdict names are keys too: approved, changes_requested,
# blocked and merged mean the same thing in a review and in a phase.
_GLYPHS: Mapping[str, tuple[str, str]] = {
    "ready": ("○", "o"),
    "working": ("●", "*"),
    "in_review": ("◐", "~"),
    "changes_requested": ("↺", "<"),
    "approved": ("◆", "^"),
    "pr_open": ("⎇", "P"),
    "blocked": ("✗", "x"),
    "abandoned": ("⊘", "!"),
    "merged": ("✓", "+"),
    "dropped": ("·", "."),
}

_WORDS: Mapping[str, str] = {
    "ready": "ready",
    "working": "working",
    "in_review": "in review",
    "changes_requested": "changes requested",
    "approved": "approved",
    "pr_open": "PR open",
    "blocked": "blocked",
    "abandoned": "abandoned",
    "merged": "merged",
    "dropped": "dropped",
}

# phase status (`core.phase_status`) -> status key
_PHASE_KEYS: Mapping[str, str] = {
    "OPEN": "ready",
    "IN_PROGRESS": "working",
    "IN_REVIEW": "in_review",
    "CHANGES_REQUESTED": "changes_requested",
    "APPROVED": "approved",
    "PR_OPEN": "pr_open",
    "BLOCKED": "blocked",
    "ABANDONED": "abandoned",
    "MERGED": "merged",
    "DROPPED": "dropped",
}

# Queue group (`format.GROUP_ORDER`) -> header label. Plain words in both themes.
_GROUP_LABELS: Mapping[str, str] = {
    "approved": "approved",
    "pr_open": "PR open",
    "review": "review",
    "working": "working",
    "ready": "ready",
    "blocked": "blocked",
    "merged": "merged",
    "dropped": "dropped/abandoned",
    "other": "other",
}

_TITLE_RUNE = "ᛒ"

DEFAULT_POLL_INTERVAL = 1.0  # seconds between two reads of the event log

# The colors a user may set in `[tui.colors]`: the ten of a Textual theme, then the bridge's.
_BASE_COLORS = (
    "primary",
    "secondary",
    "accent",
    "warning",
    "error",
    "success",
    "foreground",
    "background",
    "surface",
    "panel",
)
_BRIDGE_COLORS = ("bridge-red", "bridge-green", "bridge-blue", "bridge-unlit", "bridge-sweep")
COLOR_KEYS = (*_BASE_COLORS, *_BRIDGE_COLORS)
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")

# Ready-made palettes for `[tui] palette`. Dracula has no blue: the bridge's third band is its
# purple.
_PALETTES: Mapping[str, Mapping[str, str]] = {
    "dracula": {
        "primary": "#BD93F9",
        "secondary": "#6272A4",
        "accent": "#FF79C6",
        "warning": "#FFB86C",
        "error": "#FF5555",
        "success": "#50FA7B",
        "foreground": "#F8F8F2",
        "background": "#282A36",
        "surface": "#2B2E3B",
        "panel": "#313442",
        "bridge-red": "#FF5555",
        "bridge-green": "#50FA7B",
        "bridge-blue": "#BD93F9",
        "bridge-unlit": "#44475A",
        "bridge-sweep": "#F8F8F2",
    },
}
PALETTE_NAMES = tuple(_PALETTES)


@dataclass(frozen=True)
class Appearance:
    """The theme in use. `forced` means it cannot change at runtime (NO_COLOR, TERM=dumb).
    `reduced_motion` is set by BIFROST_REDUCED_MOTION: no shimmer, whatever the theme.
    `colors` are the user's own (`read_colors`), laid over both themes; empty when forced."""

    theme: str
    ascii_only: bool
    forced: bool
    reduced_motion: bool = False
    colors: Mapping[str, str] = field(default_factory=dict[str, str])


def label(theme: str, key: str) -> str:
    """Display label for a technical key (`projects`, `queue`, ...). Unknown keys raise KeyError."""
    return _LABELS[_known(theme)][key]


def group_label(theme: str, key: str) -> str:
    """Header label of a queue group. The words are the same in both themes. Unknown keys raise."""
    _known(theme)
    return _GROUP_LABELS[key]


def status_glyph(status: str, *, ascii_only: bool) -> str:
    """Status symbol: Unicode, or the ASCII fallback. Unknown statuses raise KeyError."""
    unicode_form, ascii_form = _GLYPHS[status]
    return ascii_form if ascii_only else unicode_form


def phase_status_key(phase_status: str) -> str:
    """The status key of a phase status from `core.phase_status`. Unknown ones raise KeyError."""
    return _PHASE_KEYS[phase_status]


def status_cell(key: str, *, wide: bool, ascii_only: bool) -> str:
    """The status as shown in a table: glyph and word when wide, the glyph alone when narrow.
    Meaning never rests on the color: the word (or the glyph, in narrow) always carries it."""
    glyph = status_glyph(key, ascii_only=ascii_only)
    return f"{glyph} {_WORDS[key]}" if wide else glyph


_UNKNOWN_GLYPH: tuple[str, str] = ("·", ".")  # (unicode, ascii): a word with no status


def verdict_cell(verdict: str, *, superseded: bool, wide: bool, ascii_only: bool) -> str:
    """A verdict as a table cell. A word with no status shows as itself under a neutral glyph and
    never raises. A superseded verdict keeps its word and says so in words, so the mark survives
    without color: "(superseded)" when wide, "(old)" when narrow."""
    known = verdict in _WORDS
    glyph = status_glyph(verdict, ascii_only=ascii_only) if known else _UNKNOWN_GLYPH[ascii_only]
    word = _WORDS[verdict] if known else verdict
    if not superseded:
        return f"{glyph} {word}" if wide else glyph
    if not wide:
        return f"{glyph} (old)"
    return f"{glyph} {word} (superseded)"


def app_title(theme: str, *, ascii_only: bool) -> str:
    """Header title. The rune appears only in `nordic`, and never with ASCII-only output."""
    name = "bifrost"
    if _known(theme) == NORDIC and not ascii_only:
        return f"{_TITLE_RUNE} {name}"
    return name


def resolve_appearance(
    *,
    flag: str | None,
    env: Mapping[str, str],
    config_theme: str | None,
    colors: Mapping[str, str] | None = None,
) -> Appearance:
    """Precedence: NO_COLOR (set at all) or TERM=dumb, then `--theme`, then the config file,
    then nordic. `colors` (the user's, from `read_colors`) apply to whichever theme is chosen,
    and are dropped when the environment forces the colorless one."""
    reduced = "BIFROST_REDUCED_MOTION" in env
    if "NO_COLOR" in env or env.get("TERM") == "dumb":
        return Appearance(NEUTRAL, ascii_only=True, forced=True, reduced_motion=reduced)
    chosen = NORDIC
    if flag is not None:
        chosen = _known(flag)
    elif config_theme is not None:
        chosen = _known(config_theme)
    return Appearance(
        chosen, ascii_only=False, forced=False, reduced_motion=reduced, colors=dict(colors or {})
    )


def default_config_path() -> Path:
    return Path.home() / ".config" / "bifrost" / "tui.toml"


def read_config_theme(path: Path) -> str | None:
    """`[tui] theme` from the config file. A missing file or table gives None; a broken file
    is an error."""
    table = _read_tui_table(path)
    value = None if table is None else table.get("theme")
    if value is None:
        return None
    if not isinstance(value, str) or value not in THEME_NAMES:
        raise BifrostError(
            f"invalid {path}: [tui] theme must be one of {', '.join(THEME_NAMES)}",
            code="TUI_CONFIG_INVALID",
        )
    return value


def read_poll_interval(path: Path) -> float:
    """`[tui] poll_interval` in seconds: a positive, finite number. Missing gives the default."""
    table = _read_tui_table(path)
    value = None if table is None else table.get("poll_interval")
    if value is None:
        return DEFAULT_POLL_INTERVAL
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _bad_interval(path)
    if not math.isfinite(value) or value <= 0:
        raise _bad_interval(path)
    return float(value)


def read_colors(path: Path) -> dict[str, str]:
    """The user's colors: the `[tui] palette` preset, then each `[tui.colors]` key over it.
    Neither set gives an empty dict, which keeps every theme as it ships."""
    table = _read_tui_table(path)
    if table is None:
        return {}
    colors: dict[str, str] = {}
    palette = table.get("palette")
    if palette is not None:
        if not isinstance(palette, str) or palette not in _PALETTES:
            raise BifrostError(
                f"invalid {path}: [tui] palette must be one of {', '.join(PALETTE_NAMES)}",
                code="TUI_CONFIG_INVALID",
            )
        colors.update(_PALETTES[palette])
    own: object = table.get("colors")
    if own is None:
        return colors
    if not _is_table(own):
        raise BifrostError(
            f"invalid {path}: [tui.colors] must be a table", code="TUI_CONFIG_INVALID"
        )
    for key, value in own.items():
        if key not in COLOR_KEYS:
            raise BifrostError(
                f"invalid {path}: [tui.colors] has no key '{key}'; "
                f"the keys are {', '.join(COLOR_KEYS)}",
                code="TUI_CONFIG_INVALID",
            )
        if not isinstance(value, str) or not _HEX_COLOR.fullmatch(value):
            raise BifrostError(
                f'invalid {path}: [tui.colors] {key} must be a color like "#BD93F9"',
                code="TUI_CONFIG_INVALID",
            )
        colors[key] = value
    return colors


def _read_tui_table(path: Path) -> dict[str, object] | None:
    """The `[tui]` table of the config file, or None when the file or the table is missing."""
    if not path.is_file():
        return None
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise BifrostError(f"invalid {path}: {exc}", code="TUI_CONFIG_INVALID") from exc
    table: object = document.get("tui")
    if table is None:
        return None
    if not _is_table(table):
        raise BifrostError(f"invalid {path}: [tui] must be a table", code="TUI_CONFIG_INVALID")
    return table


def _bad_interval(path: Path) -> BifrostError:
    return BifrostError(
        f"invalid {path}: [tui] poll_interval must be a positive number of seconds",
        code="TUI_CONFIG_INVALID",
    )


# Each theme's colors as it ships. The bridge bands of nordic are the banner's
# (docs/assets/bifrost-banner.svg) and its unlit part is nord3. Neutral never draws the bridge:
# its bridge colors are plain greys, so nothing is colored.
_THEME_COLORS: Mapping[str, Mapping[str, str]] = {
    NORDIC: {
        "primary": "#88C0D0",
        "secondary": "#81A1C1",
        "accent": "#B48EAD",
        "warning": "#EBCB8B",
        "error": "#BF616A",
        "success": "#A3BE8C",
        "foreground": "#D8DEE9",
        "background": "#2E3440",
        "surface": "#3B4252",
        "panel": "#434C5E",
        "bridge-red": "#e8553d",
        "bridge-green": "#3fbf7f",
        "bridge-blue": "#4d7cf0",
        "bridge-unlit": "#4c566a",
        "bridge-sweep": "#eceff4",
    },
    NEUTRAL: {
        "primary": "#A8A8A8",
        "secondary": "#8A8A8A",
        "accent": "#B8B8B8",
        "warning": "#BFAE7A",
        "error": "#C07A7A",
        "success": "#8FAE8F",
        "foreground": "#D0D0D0",
        "background": "#1C1C1C",
        "surface": "#262626",
        "panel": "#303030",
        "bridge-red": "#7A7A7A",
        "bridge-green": "#7A7A7A",
        "bridge-blue": "#7A7A7A",
        "bridge-unlit": "#3A3A3A",
        "bridge-sweep": "#A8A8A8",
    },
}


def theme_colors(theme: str, colors: Mapping[str, str] | None = None) -> dict[str, str]:
    """Every color of a theme (`COLOR_KEYS`), with the user's `colors` over the shipped ones."""
    return {**_THEME_COLORS[_known(theme)], **(colors or {})}


def build_textual_themes(colors: Mapping[str, str] | None = None) -> tuple[Theme, Theme]:
    """The two Textual themes, as (nordic, neutral), with the user's `colors` laid over both.
    Imports Textual only when called."""
    from textual.theme import Theme

    def build(name: str) -> Theme:
        chosen = theme_colors(name, colors)
        return Theme(
            name=name,
            primary=chosen["primary"],
            secondary=chosen["secondary"],
            accent=chosen["accent"],
            warning=chosen["warning"],
            error=chosen["error"],
            success=chosen["success"],
            foreground=chosen["foreground"],
            background=chosen["background"],
            surface=chosen["surface"],
            panel=chosen["panel"],
            dark=_is_dark(chosen["background"]),
            variables={key: chosen[key] for key in _BRIDGE_COLORS},
        )

    return build(NORDIC), build(NEUTRAL)


def _is_dark(color: str) -> bool:
    """Whether a `#RRGGBB` background is a dark one (by perceived brightness): Textual derives
    its text and muted shades from that."""
    red, green, blue = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return 0.299 * red + 0.587 * green + 0.114 * blue < 128


def _is_table(value: object) -> TypeIs[dict[str, object]]:
    return isinstance(value, dict)


def _known(theme: str) -> str:
    if theme not in THEME_NAMES:
        raise ValueError(f"unknown theme: {theme}")
    return theme
