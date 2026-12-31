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
    read_poll_interval,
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


def test_poll_interval_defaults_to_one_second_without_a_file(tmp_path: Path):
    assert read_poll_interval(tmp_path / "tui.toml") == 1.0


def test_poll_interval_is_read_from_the_tui_table(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text("[tui]\npoll_interval = 0.25\n", encoding="utf-8")
    assert read_poll_interval(file_path) == 0.25


def test_poll_interval_accepts_an_integer_and_returns_a_float(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text("[tui]\npoll_interval = 2\n", encoding="utf-8")
    value = read_poll_interval(file_path)
    assert value == 2.0
    assert isinstance(value, float)


@pytest.mark.parametrize("value", ["0", "0.0", "-1", '"1"', "true", "nan", "inf"])
def test_poll_interval_must_be_a_positive_finite_number(tmp_path: Path, value: str):
    file_path = tmp_path / "tui.toml"
    file_path.write_text(f"[tui]\npoll_interval = {value}\n", encoding="utf-8")
    with pytest.raises(BifrostError) as caught:
        read_poll_interval(file_path)
    assert caught.value.code == "TUI_CONFIG_INVALID"


def test_poll_interval_and_theme_share_one_table(tmp_path: Path):
    file_path = tmp_path / "tui.toml"
    file_path.write_text('[tui]\ntheme = "neutral"\npoll_interval = 3\n', encoding="utf-8")
    assert read_config_theme(file_path) == NEUTRAL
    assert read_poll_interval(file_path) == 3.0


# ── the user's colors: [tui] palette and [tui.colors] ──────────────────────────────────────────


def _config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "tui.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_no_file_and_no_color_key_give_no_colors(tmp_path):
    assert themes.read_colors(tmp_path / "missing.toml") == {}
    assert themes.read_colors(_config(tmp_path, '[tui]\ntheme = "neutral"\n')) == {}
    assert themes.read_colors(_config(tmp_path, "[other]\nx = 1\n")) == {}


def test_without_colors_both_themes_are_the_shipped_ones():
    nordic, neutral = themes.build_textual_themes()
    assert (nordic.primary, nordic.background, nordic.dark) == ("#88C0D0", "#2E3440", True)
    assert nordic.variables["bridge-red"] == "#e8553d"
    assert (neutral.primary, neutral.background) == ("#A8A8A8", "#1C1C1C")
    assert themes.build_textual_themes({}) == (nordic, neutral)


def test_palette_dracula_sets_every_color(tmp_path):
    colors = themes.read_colors(_config(tmp_path, '[tui]\npalette = "dracula"\n'))
    assert set(colors) == set(themes.COLOR_KEYS)
    assert (colors["background"], colors["foreground"]) == ("#282A36", "#F8F8F2")


def test_own_colors_go_over_the_palette_and_alone_change_only_their_keys(tmp_path):
    both = _config(tmp_path, '[tui]\npalette = "dracula"\n[tui.colors]\nprimary = "#8BE9FD"\n')
    colors = themes.read_colors(both)
    assert (colors["primary"], colors["accent"]) == ("#8BE9FD", "#FF79C6")
    alone = themes.read_colors(_config(tmp_path, '[tui.colors]\nbridge-red = "#ff0000"\n'))
    assert alone == {"bridge-red": "#ff0000"}
    assert themes.theme_colors(NORDIC, alone)["bridge-red"] == "#ff0000"
    assert themes.theme_colors(NORDIC, alone)["primary"] == "#88C0D0"


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('[tui]\npalette = "solarized"\n', "palette must be one of dracula"),
        ("[tui]\npalette = 3\n", "palette must be one of dracula"),
        ('[tui]\ncolors = "dracula"\n', "[tui.colors] must be a table"),
        ('[tui.colors]\nprimry = "#000000"\n', "has no key 'primry'"),
        ('[tui.colors]\nprimary = "purple"\n', "primary must be a color like"),
        ('[tui.colors]\nprimary = "#FFF"\n', "primary must be a color like"),
        ("[tui.colors]\nprimary = 0\n", "primary must be a color like"),
    ],
)
def test_bad_colors_are_an_error_that_names_the_file_and_the_key(tmp_path, text, said):
    path = _config(tmp_path, text)
    with pytest.raises(BifrostError) as exc:
        themes.read_colors(path)
    assert exc.value.code == "TUI_CONFIG_INVALID"
    assert str(path) in str(exc.value) and said in str(exc.value)


def test_the_colors_reach_both_textual_themes():
    nordic, neutral = themes.build_textual_themes({"primary": "#BD93F9", "bridge-blue": "#111111"})
    assert nordic.primary == neutral.primary == "#BD93F9"
    assert nordic.variables["bridge-blue"] == neutral.variables["bridge-blue"] == "#111111"
    assert (nordic.background, neutral.background) == ("#2E3440", "#1C1C1C")


def test_a_light_background_makes_a_light_theme():
    nordic, _ = themes.build_textual_themes({"background": "#FAFAFA", "foreground": "#111111"})
    assert nordic.dark is False


def test_appearance_carries_the_colors_unless_the_environment_forces_no_color():
    colors = {"primary": "#BD93F9"}
    chosen = resolve_appearance(flag=None, env={}, config_theme=NEUTRAL, colors=colors)
    assert (chosen.theme, chosen.colors) == (NEUTRAL, colors)
    forced = resolve_appearance(flag=None, env={"NO_COLOR": "1"}, config_theme=None, colors=colors)
    assert forced.colors == {}
    assert resolve_appearance(flag=None, env={}, config_theme=None).colors == {}
