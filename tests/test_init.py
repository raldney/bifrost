"""`bifrost init`: prepara um repositório git para usar o bifrost (config comentada, .gitignore)."""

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


def test_cria_config_comentada(target):
    init_module.start(target)
    assert (target / ".bifrost" / "config.toml").is_file()


def test_segunda_execucao_nao_sobrescreve(target):
    file = target / ".bifrost" / "config.toml"
    init_module.start(target)
    file.write_text("max_agents = 7\n")
    r = init_module.start(target)
    assert file.read_text() == "max_agents = 7\n"
    assert r.config_created is False


def test_force_sobrescreve(target):
    file = target / ".bifrost" / "config.toml"
    init_module.start(target)
    file.write_text("max_agents = 7\n")
    init_module.start(target, force=True)
    assert "max_agents = 7\n" not in file.read_text()
    assert config.load(target) == config.Config()


def test_gitignore_criado_e_sem_duplicar(target):
    init_module.start(target)
    init_module.start(target, force=True)
    lines = (target / ".gitignore").read_text().splitlines()
    assert lines.count(".claude/worktrees/") == 1


def test_gitignore_existente_sem_newline_final_e_preservado(target):
    (target / ".gitignore").write_text("node_modules/")
    init_module.start(target)
    assert (target / ".gitignore").read_text() == "node_modules/\n.claude/worktrees/\n"


def test_gitignore_que_ja_tem_a_linha_nao_muda(target):
    (target / ".gitignore").write_text("/.claude/worktrees\n")
    r = init_module.start(target)
    assert (target / ".gitignore").read_text() == "/.claude/worktrees\n"
    assert r.gitignore_changed is False


def test_sem_origin_so_avisa(target):
    git(target, "remote", "remove", "origin")
    r = init_module.start(target)
    assert any("origin" in a for a in r.warnings)
    assert (target / ".bifrost" / "config.toml").is_file()


def test_com_origin_nao_avisa(target):
    assert init_module.start(target).warnings == []


def test_nao_git_falha_com_mensagem_clara(tmp_path):
    with pytest.raises(BifrostError, match=r"is not a git repository"):
        init_module.start(tmp_path)
    assert not (tmp_path / ".bifrost").exists()


def test_toml_gerado_carrega_com_os_padroes(target):
    init_module.start(target)
    assert config.load(target) == config.Config()


def test_toda_chave_da_config_aparece_com_o_padrao_documentado(target):
    """Descomentar todas as chaves (menos `integration_script`, `review_gate`, `merge` e `sync`, sem padrão) tem de dar a Config padrão."""  # noqa: E501
    init_module.start(target)
    text = (target / ".bifrost" / "config.toml").read_text()
    for field_name in dataclasses.fields(config.Config):
        assert re.search(rf"^# {field_name.name} = ", text, re.M), field_name.name
    ativo = re.sub(
        r"^# (?!integration_script |review_gate |merge |sync )(\w+ = )", r"\1", text, flags=re.M
    )
    (target / ".bifrost" / "config.toml").write_text(ativo)
    assert config.load(target) == config.Config()


def test_cli_imprime_os_tres_proximos_passos(target, capsys):
    assert cli.main(["--repo", str(target), "init"]) == 0
    output = capsys.readouterr().out
    assert "bifrost connect" in output
    assert "bifrost plan sync" in output
    assert "bifrost doctor" in output


def test_cli_fora_de_git_sai_com_1(tmp_path, capsys):
    assert cli.main(["--repo", str(tmp_path), "init"]) == 1
    assert "is not a git repository" in capsys.readouterr().err
