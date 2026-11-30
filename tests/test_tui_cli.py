"""`bifrost tui` entry paths: missing extra, no terminal, unknown project, theme precedence."""

import pathlib

import pytest

from bifrost import cli
from bifrost.tui.themes import Appearance

Launch = tuple[Appearance, str | None]


@pytest.fixture
def intervals() -> list[float]:
    return []


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch, intervals: list[float]) -> list[Launch]:
    calls: list[Launch] = []

    def fake_launch(*, appearance: Appearance, project: str | None, poll_interval: float) -> None:
        calls.append((appearance, project))
        intervals.append(poll_interval)

    monkeypatch.setattr(cli, "_textual_installed", lambda: True)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr(cli, "_launch_tui", fake_launch)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    return calls


def test_missing_textual_prints_the_install_command_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launches: list[Launch],
):
    monkeypatch.setattr(cli, "_textual_installed", lambda: False)
    assert cli.main(["tui"]) == 1
    assert "install with: uv sync --extra tui" in capsys.readouterr().err
    assert launches == []


def test_without_a_terminal_exits_1_with_a_clear_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    launches: list[Launch],
):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    assert cli.main(["tui"]) == 1
    assert "interactive terminal" in capsys.readouterr().err
    assert launches == []


def test_unknown_project_exits_1_and_does_not_launch(
    capsys: pytest.CaptureFixture[str], launches: list[Launch]
):
    assert cli.main(["tui", "--project", "nope"]) == 1
    assert "unknown project: nope" in capsys.readouterr().err
    assert launches == []


def test_launch_gets_the_flag_theme_and_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, launches: list[Launch]
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_STATE_HOME")
    project = tmp_path / ".local" / "state" / "bifrost" / "alpha-1a2b3c4d"
    project.mkdir(parents=True)
    (project / "state.db").touch()

    assert cli.main(["tui", "--theme", "neutral", "--project", "alpha"]) == 0
    assert launches == [(Appearance(theme="neutral", ascii_only=False, forced=False), "alpha")]


def test_no_color_beats_the_theme_flag(monkeypatch: pytest.MonkeyPatch, launches: list[Launch]):
    monkeypatch.setenv("NO_COLOR", "1")
    assert cli.main(["tui", "--theme", "nordic"]) == 0
    assert launches == [(Appearance(theme="neutral", ascii_only=True, forced=True), None)]


def test_poll_interval_from_the_config_reaches_the_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    launches: list[Launch],
    intervals: list[float],
):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".config" / "bifrost"
    config.mkdir(parents=True)
    (config / "tui.toml").write_text("[tui]\npoll_interval = 0.5\n", encoding="utf-8")
    assert cli.main(["tui"]) == 0
    assert intervals == [0.5]
