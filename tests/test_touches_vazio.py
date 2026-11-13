"""`touches` vazio: recusado por padrão (seguro), liberado só por `touches_vazio = "livre"`."""

import pytest

from bifrost import config, core
from bifrost.config import Config
from bifrost.erros import ErroBifrost
from tests.conftest import commitar, fase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    fase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", agora=T0)
    return repo / ".claude/worktrees/feat-t-a"


def test_touches_vazio_e_recusado_por_padrao(con, repo):
    wt = _wt(con, repo)
    commitar(wt, "qualquer.txt")
    with pytest.raises(ErroBifrost, match=r"touches_vazio.*livre"):
        core.request_review(con, wt, "g1", "r", "ok", agora=T0)


def test_touches_vazio_livre_no_config_toml_aceita(con, repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text('touches_vazio = "livre"\n')
    wt = _wt(con, repo)
    commitar(wt, "qualquer.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", config=config.carregar(repo), agora=T0)
    assert r["arquivos"] == ["qualquer.txt"]


def test_touches_vazio_valor_invalido_e_erro_claro(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text('touches_vazio = "talvez"\n')
    with pytest.raises(ErroBifrost, match=r"touches_vazio.*config\.toml"):
        config.carregar(repo)


def test_fase_com_touches_continua_checando_o_escopo(con, repo):
    wt = _wt(con, repo, ["src/**"])
    commitar(wt, "fora.txt")
    with pytest.raises(ErroBifrost, match=r"outside the phase's scope.*fora\.txt"):
        core.request_review(
            con, wt, "g1", "r", "ok", config=Config(touches_vazio="livre"), agora=T0
        )
