import pytest

from bifrost import core
from bifrost.core import BifrostError
from tests.conftest import git

T0 = 1_000_000.0


def phase_seed(phase_id, blocked_by=(), **kw):
    base = {"plan": "t", "slug": phase_id, "title": f"Fase {phase_id}", "instructions": "x"}
    return {"id": phase_id, "phase": phase_id, "base_branch": "integ", **base,
            "blocked_by": list(blocked_by), **kw}  # fmt: skip


def test_mark_merged_requires_ancestor_of_phase_base(con, repo):
    core.seed(con, repo, [phase_seed("a")])
    git(repo, "checkout", "-q", "-b", "solto")
    (repo / "x.txt").write_text("x")
    git(repo, "add", "x.txt")
    git(repo, "commit", "-q", "-m", "fora da base")
    outside = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="is not an ancestor of origin/integ"):
        core.mark_merged(con, repo, "a", outside)
    inside = git(repo, "rev-parse", "origin/integ")
    core.mark_merged(con, repo, "a", inside)
    assert core.phase_status(con, "a", T0) == "MERGED"


def test_seed_orders_by_dependency_and_is_idempotent(con, repo):
    sha = git(repo, "rev-parse", "origin/integ")
    phases = [phase_seed("c", ["b"]), phase_seed("b", ["a"]), phase_seed("a", merged_sha=sha)]
    r = core.seed(con, repo, phases)
    assert r == {"phases": 3, "merged_verified": ["a"]}
    assert [f["id"] for f in core.status(con, T0)["phases"] if f["status"] == "OPEN"] == ["b", "c"]
    core.seed(con, repo, phases)  # again: does not duplicate nor lose state
    assert core.status(con, T0)["merged"] == "1/3"


def test_seed_refuses_unknown_field_missing_dependency_and_cycle(con, repo):
    with pytest.raises(BifrostError, match="unknown field: lane2"):
        core.seed(con, repo, [phase_seed("a", lane2="x")])
    with pytest.raises(BifrostError, match="depends on 'z'"):
        core.seed(con, repo, [phase_seed("a", ["z"])])
    with pytest.raises(BifrostError, match="cycle among the seed phases: a, b"):
        core.seed(con, repo, [phase_seed("a", ["b"]), phase_seed("b", ["a"])])


def test_seed_does_not_mark_merged_with_sha_outside_base(con, repo):
    with pytest.raises(BifrostError, match="is not an ancestor"):
        core.seed(con, repo, [phase_seed("a", merged_sha="0" * 40)])


def test_export_list_phases_edges_and_reviews(con, repo):
    core.seed(con, repo, [phase_seed("a", lane="A", touches=["x/**"]), phase_seed("b", ["a"])])
    lines = core.export_jsonl(con, T0)
    assert [x["id"] for x in lines] == ["a", "b"]
    assert lines[1]["blocked_by"] == ["a"] and lines[0]["touches"] == ["x/**"]
    assert lines[0]["status"] == "OPEN" and lines[0]["reviews"] == []


def test_seed_orders_by_stack_on_like_by_dependency(con, repo):
    core.seed(con, repo, [phase_seed("b", stack_on="a"), phase_seed("a")])
    assert core.blockers(con, "b") == ["a"]
    with pytest.raises(BifrostError, match="depends on 'z'"):
        core.seed(con, repo, [phase_seed("c", stack_on="z")])
