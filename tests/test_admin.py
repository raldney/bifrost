import pytest

from bifrost import core
from bifrost.core import BifrostError
from tests.conftest import git

T0 = 1_000_000.0


def fase_seed(phase_id, blocked_by=(), **kw):
    base = {"plan": "t", "slug": phase_id, "title": f"Fase {phase_id}", "instructions": "x"}
    return {"id": phase_id, "phase": phase_id, "base_branch": "integ", **base,
            "blocked_by": list(blocked_by), **kw}  # fmt: skip


def test_mark_merged_exige_ancestral_da_base_da_fase(con, repo):
    core.seed(con, repo, [fase_seed("a")])
    git(repo, "checkout", "-q", "-b", "solto")
    (repo / "x.txt").write_text("x")
    git(repo, "add", "x.txt")
    git(repo, "commit", "-q", "-m", "fora da base")
    outside = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(BifrostError, match="is not an ancestor of origin/integ"):
        core.mark_merged(con, repo, "a", outside)
    dentro = git(repo, "rev-parse", "origin/integ")
    core.mark_merged(con, repo, "a", dentro)
    assert core.phase_status(con, "a", T0) == "MERGED"


def test_semear_ordena_por_dependencia_e_e_idempotente(con, repo):
    sha = git(repo, "rev-parse", "origin/integ")
    phases = [fase_seed("c", ["b"]), fase_seed("b", ["a"]), fase_seed("a", merged_sha=sha)]
    r = core.seed(con, repo, phases)
    assert r == {"fases": 3, "mescladas_verificadas": ["a"]}
    assert [f["id"] for f in core.status(con, T0)["fases"] if f["status"] == "OPEN"] == ["b", "c"]
    core.seed(con, repo, phases)  # de novo: não duplica nem perde o estado
    assert core.status(con, T0)["mescladas"] == "1/3"


def test_semear_recusa_campo_desconhecido_dependencia_ausente_e_ciclo(con, repo):
    with pytest.raises(BifrostError, match="unknown field: lane2"):
        core.seed(con, repo, [fase_seed("a", lane2="x")])
    with pytest.raises(BifrostError, match="depends on 'z'"):
        core.seed(con, repo, [fase_seed("a", ["z"])])
    with pytest.raises(BifrostError, match="cycle among the seed phases: a, b"):
        core.seed(con, repo, [fase_seed("a", ["b"]), fase_seed("b", ["a"])])


def test_semear_nao_marca_merged_com_sha_fora_da_base(con, repo):
    with pytest.raises(BifrostError, match="is not an ancestor"):
        core.seed(con, repo, [fase_seed("a", merged_sha="0" * 40)])


def test_exportar_lista_fases_arestas_e_reviews(con, repo):
    core.seed(con, repo, [fase_seed("a", lane="A", touches=["x/**"]), fase_seed("b", ["a"])])
    lines = core.export_jsonl(con, T0)
    assert [x["id"] for x in lines] == ["a", "b"]
    assert lines[1]["bloqueada_por"] == ["a"] and lines[0]["touches"] == ["x/**"]
    assert lines[0]["status"] == "OPEN" and lines[0]["reviews"] == []
