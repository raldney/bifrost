"""`bifrost init`: prepara um repositório git para usar o bifrost (config comentada, .gitignore)."""

import dataclasses
import re
import subprocess
from pathlib import Path

import pytest

from bifrost import cli, config
from bifrost import init as inicio
from bifrost.erros import ErroBifrost
from tests.conftest import git


@pytest.fixture
def alvo(tmp_path: Path) -> Path:
    r = tmp_path / "alvo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    git(r, "remote", "add", "origin", "https://example.invalid/x.git")
    return r


def test_cria_config_comentada(alvo):
    inicio.iniciar(alvo)
    assert (alvo / ".bifrost" / "config.toml").is_file()


def test_segunda_execucao_nao_sobrescreve(alvo):
    arquivo = alvo / ".bifrost" / "config.toml"
    inicio.iniciar(alvo)
    arquivo.write_text("limite_agentes = 7\n")
    r = inicio.iniciar(alvo)
    assert arquivo.read_text() == "limite_agentes = 7\n"
    assert r.config_criada is False


def test_force_sobrescreve(alvo):
    arquivo = alvo / ".bifrost" / "config.toml"
    inicio.iniciar(alvo)
    arquivo.write_text("limite_agentes = 7\n")
    inicio.iniciar(alvo, forcar=True)
    assert "limite_agentes = 7\n" not in arquivo.read_text()
    assert config.carregar(alvo) == config.Config()


def test_gitignore_criado_e_sem_duplicar(alvo):
    inicio.iniciar(alvo)
    inicio.iniciar(alvo, forcar=True)
    linhas = (alvo / ".gitignore").read_text().splitlines()
    assert linhas.count(".claude/worktrees/") == 1


def test_gitignore_existente_sem_newline_final_e_preservado(alvo):
    (alvo / ".gitignore").write_text("node_modules/")
    inicio.iniciar(alvo)
    assert (alvo / ".gitignore").read_text() == "node_modules/\n.claude/worktrees/\n"


def test_gitignore_que_ja_tem_a_linha_nao_muda(alvo):
    (alvo / ".gitignore").write_text("/.claude/worktrees\n")
    r = inicio.iniciar(alvo)
    assert (alvo / ".gitignore").read_text() == "/.claude/worktrees\n"
    assert r.gitignore_alterado is False


def test_sem_origin_so_avisa(alvo):
    git(alvo, "remote", "remove", "origin")
    r = inicio.iniciar(alvo)
    assert any("origin" in a for a in r.avisos)
    assert (alvo / ".bifrost" / "config.toml").is_file()


def test_com_origin_nao_avisa(alvo):
    assert inicio.iniciar(alvo).avisos == []


def test_nao_git_falha_com_mensagem_clara(tmp_path):
    with pytest.raises(ErroBifrost, match=r"is not a git repository"):
        inicio.iniciar(tmp_path)
    assert not (tmp_path / ".bifrost").exists()


def test_toml_gerado_carrega_com_os_padroes(alvo):
    inicio.iniciar(alvo)
    assert config.carregar(alvo) == config.Config()


def test_toda_chave_da_config_aparece_com_o_padrao_documentado(alvo):
    """Descomentar todas as chaves (menos `integrar`, `review_gate`, `merge` e `sync`, sem padrão) tem de dar a Config padrão."""  # noqa: E501
    inicio.iniciar(alvo)
    texto = (alvo / ".bifrost" / "config.toml").read_text()
    for campo in dataclasses.fields(config.Config):
        assert re.search(rf"^# {campo.name} = ", texto, re.M), campo.name
    ativo = re.sub(r"^# (?!integrar |review_gate |merge |sync )(\w+ = )", r"\1", texto, flags=re.M)
    (alvo / ".bifrost" / "config.toml").write_text(ativo)
    assert config.carregar(alvo) == config.Config()


def test_cli_imprime_os_tres_proximos_passos(alvo, capsys):
    assert cli.main(["--repo", str(alvo), "init"]) == 0
    saida = capsys.readouterr().out
    assert "bifrost connect" in saida
    assert "bifrost plan sync" in saida
    assert "bifrost doctor" in saida


def test_cli_fora_de_git_sai_com_1(tmp_path, capsys):
    assert cli.main(["--repo", str(tmp_path), "init"]) == 1
    assert "is not a git repository" in capsys.readouterr().err
