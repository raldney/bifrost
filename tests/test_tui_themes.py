"""Pure tui data and rules: labels, glyphs, theme resolution. No Textual is started here."""

from pathlib import Path

import pytest

from bifrost.errors import BifrostError
from bifrost.tui import themes
from bifrost.tui.themes import (
    NEUTRAL,
    NORDIC,
    app_title,
    label,
    read_config_theme,
    resolve_appearance,
    status_glyph,
)

RUNE = "ᛒ"


def test_nordic_labels_carry_the_saga_name_and_the_technical_name():
    assert label(NORDIC, "projects") == "Realms · projects"
    assert label(NORDIC, "queue") == "Norns · queue"
    assert label(NORDIC, "reviews") == "Thing · reviews"
    assert label(NORDIC, "agents") == "Watch · agents"
    assert label(NORDIC, "memory") == "Runes · memory"
    assert label(NORDIC, "events") == "Gjallarhorn · events"


def test_neutral_labels_are_technical_only():
    assert label(NEUTRAL, "projects") == "Projects"
    assert label(NEUTRAL, "queue") == "Queue"
    assert label(NEUTRAL, "reviews") == "Reviews"
    assert label(NEUTRAL, "agents") == "Agents"
    assert label(NEUTRAL, "memory") == "Memory"
    assert label(NEUTRAL, "events") == "Events"


def test_unknown_label_key_is_rejected():
    with pytest.raises(KeyError):
        label(NORDIC, "phases")


@pytest.mark.parametrize(
    ("status", "unicode_glyph", "ascii_glyph"),
    [
        ("ready", "○", "o"),
        ("working", "●", "*"),
        ("in_review", "◐", "~"),
        ("merged", "✓", "+"),
        ("blocked", "✗", "x"),
    ],
)
def test_status_glyph_has_unicode_and_ascii_form(status, unicode_glyph, ascii_glyph):
    assert status_glyph(status, ascii_only=False) == unicode_glyph
    assert status_glyph(status, ascii_only=True) == ascii_glyph


def test_ascii_glyphs_are_plain_ascii():
    for status in ("ready", "working", "in_review", "merged", "blocked"):
        assert status_glyph(status, ascii_only=True).isascii()


def test_unknown_status_glyph_is_rejected():
    with pytest.raises(KeyError):
        status_glyph("deployed", ascii_only=False)


def test_rune_title_only_in_nordic():
    assert RUNE in app_title(NORDIC, ascii_only=False)
    assert RUNE not in app_title(NEUTRAL, ascii_only=False)


def test_rune_title_never_with_ascii_only():
    assert app_title(NORDIC, ascii_only=True).isascii()


def test_no_color_forces_neutral_ascii_and_beats_flag():
    appearance = resolve_appearance(flag=NORDIC, env={"NO_COLOR": "1"}, config_theme=None)
    assert appearance == themes.Appearance(theme=NEUTRAL, ascii_only=True, forced=True)


def test_no_color_beats_config():
    appearance = resolve_appearance(flag=None, env={"NO_COLOR": "1"}, config_theme=NORDIC)
    assert appearance.theme == NEUTRAL


def test_term_dumb_forces_neutral_ascii():
    appearance = resolve_appearance(flag=NORDIC, env={"TERM": "dumb"}, config_theme=None)
    assert appearance == themes.Appearance(theme=NEUTRAL, ascii_only=True, forced=True)


def test_flag_beats_config():
    appearance = resolve_appearance(flag=NEUTRAL, env={}, config_theme=NORDIC)
    assert appearance == themes.Appearance(theme=NEUTRAL, ascii_only=False, forced=False)


def test_config_beats_default():
    appearance = resolve_appearance(flag=None, env={}, config_theme=NEUTRAL)
    assert appearance == themes.Appearance(theme=NEUTRAL, ascii_only=False, forced=False)


def test_default_is_nordic_without_flag_or_config():
    appearance = resolve_appearance(flag=None, env={}, config_theme=None)
    assert appearance == themes.Appearance(theme=NORDIC, ascii_only=False, forced=False)


def test_unknown_flag_or_config_theme_is_rejected():
    with pytest.raises(ValueError, match="unknown theme"):
        resolve_appearance(flag="solarized", env={}, config_theme=None)
    with pytest.raises(ValueError, match="unknown theme"):
        resolve_appearance(flag=None, env={}, config_theme="solarized")


def test_missing_config_file_gives_no_theme(tmp_path: Path):
    assert read_config_theme(tmp_path / "tui.toml") is None


def test_config_reads_tui_theme(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text('[tui]\ntheme = "neutral"\n', encoding="utf-8")
    assert read_config_theme(file_path) == NEUTRAL


def test_config_without_tui_table_gives_no_theme(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text('[other]\ntheme = "neutral"\n', encoding="utf-8")
    assert read_config_theme(file_path) is None


def test_config_with_invalid_toml_is_an_error(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text("[tui\n", encoding="utf-8")
    with pytest.raises(BifrostError) as info:
        read_config_theme(file_path)
    assert info.value.code == "TUI_CONFIG_INVALID"


def test_config_with_unknown_theme_is_an_error(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text('[tui]\ntheme = "solarized"\n', encoding="utf-8")
    with pytest.raises(BifrostError) as info:
        read_config_theme(file_path)
    assert info.value.code == "TUI_CONFIG_INVALID"
