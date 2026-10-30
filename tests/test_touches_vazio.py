"""`touches` vazio: recusado por padrão (seguro), liberado só por `touches_vazio = "livre"`."""

import pytest

from ponte import config, core
from ponte.config import Config
from ponte.erros import ErroPonte
from tests.conftest import commitar, fase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    fase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", agora=T0)
    return repo / ".claude/worktrees/feat-t-a"


def test_touches_vazio_e_recusado_por_padrao(con, repo):
    wt = _wt(con, repo)
    commitar(wt, "qualquer.txt")
    with pytest.raises(ErroPonte, match=r"touches_vazio.*livre"):
        core.request_review(con, wt, "g1", "r", "ok", agora=T0)


def test_touches_vazio_livre_no_config_toml_aceita(con, repo):
    (repo / ".ponte").mkdir()
    (repo / ".ponte" / "config.toml").write_text('touches_vazio = "livre"\n')
    wt = _wt(con, repo)
    commitar(wt, "qualquer.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", config=config.carregar(repo), agora=T0)
    assert r["arquivos"] == ["qualquer.txt"]


def test_touches_vazio_valor_invalido_e_erro_claro(repo):
    (repo / ".ponte").mkdir()
    (repo / ".ponte" / "config.toml").write_text('touches_vazio = "talvez"\n')
    with pytest.raises(ErroPonte, match=r"touches_vazio.*config\.toml"):
        config.carregar(repo)


def test_fase_com_touches_continua_checando_o_escopo(con, repo):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, "fora.txt")
    with pytest.raises(ErroPonte, match=r"outside the phase's scope.*fora\.txt"):
        core.request_review(
            con, wt, "g1", "r", "ok", config=Config(touches_vazio="livre"), agora=T0
        )
