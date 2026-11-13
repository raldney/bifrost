"""Escopo e criticidade do review com nomes de arquivo difíceis (espaço, acento)."""

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.erros import ErroBifrost
from tests.conftest import commitar, fase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    fase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", agora=T0)
    return repo / ".claude/worktrees/feat-t-a"


@pytest.mark.parametrize("nome", ["src/meu arquivo.md", "src/ação.md", "src/simples.md"])
def test_nome_dentro_do_escopo_e_aceito(con, repo, nome):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, nome)
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert r["arquivos"] == [nome]


@pytest.mark.parametrize("nome", ["docs/meu arquivo.md", "docs/ação.md", "docs/simples.md"])
def test_nome_fora_do_escopo_e_recusado_com_nome_inteiro(con, repo, nome):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, "src/ok.md")
    commitar(wt, nome)
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert nome in str(e.value)


@pytest.mark.parametrize("nome", ["infra/meu arquivo.md", "infra/ação.md", "infra/simples.md"])
def test_caminho_critico_com_espaco_ou_acento_torna_review_critico(con, repo, nome):
    wt = _wt(con, repo, ["**"])
    commitar(wt, nome)
    r = core.request_review(con, wt, "g1", "r", "ok", config=Config(criticos=("infra/",)), agora=T0)
    assert r["criticidade"] == "critica"


def test_arquivo_critico_exato_com_espaco_torna_review_critico(con, repo):
    wt = _wt(con, repo, ["**"])
    commitar(wt, "cfg/meu arquivo.md")
    r = core.request_review(
        con, wt, "g1", "r", "ok", config=Config(criticos=("cfg/meu arquivo.md",)), agora=T0
    )
    assert r["criticidade"] == "critica"


def test_asterisco_do_touches_nao_cruza_diretorio(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commitar(wt, "src/sub/fundo.md")
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert "src/sub/fundo.md" in str(e.value)


def test_asterisco_do_touches_casa_o_mesmo_nivel(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commitar(wt, "src/raso.md")
    assert core.request_review(con, wt, "g1", "r", "ok", agora=T0)["arquivos"] == ["src/raso.md"]
