"""Theme data and the rules that pick a theme. Pure: no Textual import at module level.

Themes are data. `nordic` is the default and uses the saga names next to the technical ones;
`neutral` uses the technical names only and a low-chroma palette. `NO_COLOR` or `TERM=dumb`
force `neutral` with ASCII glyphs, and nothing else overrides that.
"""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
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
    },
    NEUTRAL: {
        "projects": "Projects",
        "queue": "Queue",
        "reviews": "Reviews",
        "agents": "Agents",
        "memory": "Memory",
        "events": "Events",
    },
}

# status -> (Unicode, ASCII fallback)
_GLYPHS: Mapping[str, tuple[str, str]] = {
    "ready": ("○", "o"),
    "working": ("●", "*"),
    "in_review": ("◐", "~"),
    "merged": ("✓", "+"),
    "blocked": ("✗", "x"),
}

_TITLE_RUNE = "ᛒ"


@dataclass(frozen=True)
class Appearance:
    """The theme in use. `forced` means it cannot change at runtime (NO_COLOR, TERM=dumb)."""

    theme: str
    ascii_only: bool
    forced: bool


def label(theme: str, key: str) -> str:
    """Display label for a technical key (`projects`, `queue`, ...). Unknown keys raise KeyError."""
    return _LABELS[_known(theme)][key]


def status_glyph(status: str, *, ascii_only: bool) -> str:
    """Status symbol: Unicode, or the ASCII fallback. Unknown statuses raise KeyError."""
    unicode_form, ascii_form = _GLYPHS[status]
    return ascii_form if ascii_only else unicode_form


def app_title(theme: str, *, ascii_only: bool) -> str:
    """Header title. The rune appears only in `nordic`, and never with ASCII-only output."""
    name = "bifrost"
    if _known(theme) == NORDIC and not ascii_only:
        return f"{_TITLE_RUNE} {name}"
    return name


def resolve_appearance(
    *, flag: str | None, env: Mapping[str, str], config_theme: str | None
) -> Appearance:
    """Precedence: NO_COLOR (set at all) or TERM=dumb, then `--theme`, then the config file,
    then nordic."""
    if "NO_COLOR" in env or env.get("TERM") == "dumb":
        return Appearance(theme=NEUTRAL, ascii_only=True, forced=True)
    if flag is not None:
        return Appearance(theme=_known(flag), ascii_only=False, forced=False)
    if config_theme is not None:
        return Appearance(theme=_known(config_theme), ascii_only=False, forced=False)
    return Appearance(theme=NORDIC, ascii_only=False, forced=False)


def default_config_path() -> Path:
    return Path.home() / ".config" / "bifrost" / "tui.toml"


def read_config_theme(path: Path) -> str | None:
    """`[tui] theme` from the config file. A missing file or table gives None; a broken file
    is an error."""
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
    value = table.get("theme")
    if value is None:
        return None
    if not isinstance(value, str) or value not in THEME_NAMES:
        raise BifrostError(
            f"invalid {path}: [tui] theme must be one of {', '.join(THEME_NAMES)}",
            code="TUI_CONFIG_INVALID",
        )
    return value


def build_textual_themes() -> tuple[Theme, Theme]:
    """The two Textual themes, as (nordic, neutral). Imports Textual only when called."""
    from textual.theme import Theme

    nordic = Theme(
        name=NORDIC,
        primary="#88C0D0",
        secondary="#81A1C1",
        accent="#B48EAD",
        warning="#EBCB8B",
        error="#BF616A",
        success="#A3BE8C",
        foreground="#D8DEE9",
        background="#2E3440",
        surface="#3B4252",
        panel="#434C5E",
        dark=True,
    )
    neutral = Theme(
        name=NEUTRAL,
        primary="#A8A8A8",
        secondary="#8A8A8A",
        accent="#B8B8B8",
        warning="#BFAE7A",
        error="#C07A7A",
        success="#8FAE8F",
        foreground="#D0D0D0",
        background="#1C1C1C",
        surface="#262626",
        panel="#303030",
        dark=True,
    )
    return nordic, neutral


def _is_table(value: object) -> TypeIs[dict[str, object]]:
    return isinstance(value, dict)


def _known(theme: str) -> str:
    if theme not in THEME_NAMES:
        raise ValueError(f"unknown theme: {theme}")
    return theme
