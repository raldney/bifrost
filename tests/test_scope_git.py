"""Scope and criticality of review with hard file names (space, accent)."""

import pytest

from bifrost import core
from bifrost.config import Config
from bifrost.errors import BifrostError
from tests.conftest import commit_file, phase

T0 = 1_000_000.0


def _wt(con, repo, touches=()):
    phase(con, "a", touches=touches)
    core.start_phase(con, repo, "g1", "a", now=T0)
    return repo / ".claude/worktrees/feat-t-a"


@pytest.mark.parametrize("name", ["src/meu arquivo.md", "src/ação.md", "src/simples.md"])
def test_name_inside_scope_is_accepted(con, repo, name):
    wt = _wt(con, repo, ["src/**"])
    commit_file(wt, name)
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert r["files"] == [name]


@pytest.mark.parametrize("name", ["docs/meu arquivo.md", "docs/ação.md", "docs/simples.md"])
def test_name_outside_scope_is_refused_and_named(con, repo, name):
    wt = _wt(con, repo, ["src/**"])
    commit_file(wt, "src/ok.md")
    commit_file(wt, name)
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert name in str(e.value)


@pytest.mark.parametrize("name", ["infra/meu arquivo.md", "infra/ação.md", "infra/simples.md"])
def test_path_critical_with_space_or_accent_makes_review_critical(con, repo, name):
    wt = _wt(con, repo, ["**"])
    commit_file(wt, name)
    r = core.request_review(
        con, wt, "g1", "r", "ok", config=Config(critical_paths=("infra/",)), now=T0
    )
    assert r["criticality"] == "critical"


def test_exact_critical_file_with_space_makes_review_critical(con, repo):
    wt = _wt(con, repo, ["**"])
    commit_file(wt, "cfg/meu arquivo.md")
    r = core.request_review(
        con, wt, "g1", "r", "ok", config=Config(critical_paths=("cfg/meu arquivo.md",)), now=T0
    )
    assert r["criticality"] == "critical"


def test_touches_asterisk_does_not_cross_directories(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commit_file(wt, "src/sub/fundo.md")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert "src/sub/fundo.md" in str(e.value)


def test_touches_asterisk_matches_same_level(con, repo):
    wt = _wt(con, repo, ["src/*.md"])
    commit_file(wt, "src/raso.md")
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0)["files"] == ["src/raso.md"]
