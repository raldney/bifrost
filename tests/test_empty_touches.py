"""Empty `touches`: refused by default (safe), allowed only by `touches_vazio = "livre"`."""

import pytest

from bifrost import config, core
from bifrost.config import Config
from bifrost.errors import BifrostError
from tests.conftest import commit_file, phase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    phase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", now=T0)
    return repo / ".claude/worktrees/feat-t-a"


def test_empty_touches_is_refused_by_default(con, repo):
    wt = _wt(con, repo)
    commit_file(wt, "qualquer.txt")
    with pytest.raises(BifrostError, match=r"empty_touches.*allow"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0)


def test_empty_touches_allowed_by_config_is_accepted(con, repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text('empty_touches = "allow"\n')
    wt = _wt(con, repo)
    commit_file(wt, "qualquer.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", config=config.load(repo), now=T0)
    assert r["files"] == ["qualquer.txt"]


def test_invalid_empty_touches_value_is_clear_error(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text('empty_touches = "talvez"\n')
    with pytest.raises(BifrostError, match=r"config\.toml.*empty_touches"):
        config.load(repo)


def test_phase_with_touches_keeps_checking_scope(con, repo):
    wt = _wt(con, repo, ["src/**"])
    commit_file(wt, "fora.txt")
    with pytest.raises(BifrostError, match=r"outside the phase's scope.*fora\.txt"):
        core.request_review(con, wt, "g1", "r", "ok", config=Config(empty_touches="allow"), now=T0)
