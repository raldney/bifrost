"""`bifrost init`: prepares a git repository to use bifrost (commented config, .gitignore)."""

import dataclasses
import re
import subprocess
from pathlib import Path

import pytest

from bifrost import cli, config
from bifrost import init as init_module
from bifrost.errors import BifrostError
from tests.conftest import git


@pytest.fixture
def target(tmp_path: Path) -> Path:
    r = tmp_path / "alvo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    git(r, "remote", "add", "origin", "https://example.invalid/x.git")
    return r


def test_creates_config_commented(target):
    init_module.start(target)
    assert (target / ".bifrost" / "config.toml").is_file()


def test_second_run_does_not_overwrite(target):
    file = target / ".bifrost" / "config.toml"
    init_module.start(target)
    file.write_text("max_agents = 7\n")
    r = init_module.start(target)
    assert file.read_text() == "max_agents = 7\n"
    assert r.config_created is False


def test_force_overwrites(target):
    file = target / ".bifrost" / "config.toml"
    init_module.start(target)
    file.write_text("max_agents = 7\n")
    init_module.start(target, force=True)
    assert "max_agents = 7\n" not in file.read_text()
    assert config.load(target) == config.Config()


def test_gitignore_created_without_duplicates(target):
    init_module.start(target)
    init_module.start(target, force=True)
    lines = (target / ".gitignore").read_text().splitlines()
    assert lines.count(".claude/worktrees/") == 1


def test_existing_gitignore_without_final_newline_is_preserved(target):
    (target / ".gitignore").write_text("node_modules/")
    init_module.start(target)
    assert (target / ".gitignore").read_text() == "node_modules/\n.claude/worktrees/\n"


def test_gitignore_already_containing_line_is_unchanged(target):
    (target / ".gitignore").write_text("/.claude/worktrees\n")
    r = init_module.start(target)
    assert (target / ".gitignore").read_text() == "/.claude/worktrees\n"
    assert r.gitignore_changed is False


def test_without_origin_only_warns(target):
    git(target, "remote", "remove", "origin")
    r = init_module.start(target)
    assert any("origin" in a for a in r.warnings)
    assert (target / ".bifrost" / "config.toml").is_file()


def test_with_origin_does_not_warn(target):
    assert init_module.start(target).warnings == []


def test_not_git_failure_has_clear_message(tmp_path):
    with pytest.raises(BifrostError, match=r"is not a git repository"):
        init_module.start(tmp_path)
    assert not (tmp_path / ".bifrost").exists()


def test_generated_toml_loads_with_defaults(target):
    init_module.start(target)
    assert config.load(target) == config.Config()


def test_every_config_key_appears_with_documented_default(target):
    """Uncommenting all keys (except `integration_script`, `review_gate`, `merge`, `sync` and `phase_env`, which have no default) must give the default Config."""  # noqa: E501
    init_module.start(target)
    text = (target / ".bifrost" / "config.toml").read_text()
    for field_name in dataclasses.fields(config.Config):
        assert re.search(rf"^# {field_name.name} = ", text, re.M), field_name.name
    ativo = re.sub(
        r"^# (?!integration_script |review_gate |merge |sync |phase_env )(\w+ = )",
        r"\1",
        text,
        flags=re.M,
    )
    (target / ".bifrost" / "config.toml").write_text(ativo)
    assert config.load(target) == config.Config()


def test_cli_prints_three_next_steps(target, capsys):
    assert cli.main(["--repo", str(target), "init"]) == 0
    output = capsys.readouterr().out
    assert "bifrost connect" in output
    assert "bifrost plan sync" in output
    assert "bifrost doctor" in output


def test_cli_outside_git_exits_1(tmp_path, capsys):
    assert cli.main(["--repo", str(tmp_path), "init"]) == 1
    assert "is not a git repository" in capsys.readouterr().err
