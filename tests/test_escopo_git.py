"""Escopo e criticidade do review com nomes de arquivo difíceis (espaço, acento)."""

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.errors import BifrostError
from tests.conftest import commitar, phase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    phase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", now=T0)
    return repo / ".claude/worktrees/feat-t-a"


@pytest.mark.parametrize("name", ["src/meu arquivo.md", "src/ação.md", "src/simples.md"])
def test_nome_dentro_do_escopo_e_aceito(con, repo, name):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, name)
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert r["files"] == [name]


@pytest.mark.parametrize("name", ["docs/meu arquivo.md", "docs/ação.md", "docs/simples.md"])
def test_nome_fora_do_escopo_e_recusado_com_nome_inteiro(con, repo, name):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, "src/ok.md")
    commitar(wt, name)
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert name in str(e.value)


@pytest.mark.parametrize("name", ["infra/meu arquivo.md", "infra/ação.md", "infra/simples.md"])
def test_caminho_critico_com_espaco_ou_acento_torna_review_critico(con, repo, name):
    wt = _wt(con, repo, ["**"])
    commitar(wt, name)
    r = core.request_review(
        con, wt, "g1", "r", "ok", config=Config(critical_paths=("infra/",)), now=T0
    )
    assert r["criticality"] == "critical"


def test_arquivo_critico_exato_com_espaco_torna_review_critico(con, repo):
    wt = _wt(con, repo, ["**"])
    commitar(wt, "cfg/meu arquivo.md")
    r = core.request_review(
        con, wt, "g1", "r", "ok", config=Config(critical_paths=("cfg/meu arquivo.md",)), now=T0
    )
    assert r["criticality"] == "critical"


def test_asterisco_do_touches_nao_cruza_diretorio(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commitar(wt, "src/sub/fundo.md")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert "src/sub/fundo.md" in str(e.value)


def test_asterisco_do_touches_casa_o_mesmo_nivel(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commitar(wt, "src/raso.md")
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0)["files"] == ["src/raso.md"]
