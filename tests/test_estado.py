"""Espelho do estado em JSONL e comandos novos do CLI (stats, liberar-rodada, merge, state)."""

import json

import pytest

from bifrost import cli, core, estado
from bifrost.core import ErroBifrost
from tests.conftest import fase
from tests.test_core import entregar


def test_exportar_e_importar_traz_fases_dependencias_reviews_e_o_merged_sha(con, repo, tmp_path):
    fase(con, "a")
    fase(con, "b", blocked_by=["a"])
    entregar(con, repo, "g1", "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    arq = tmp_path / "estado.jsonl"
    n = estado.exportar(con, arq)
    assert n == 2 + 1 + 1  # 2 fases, 1 aresta, 1 review
    nova = core.abrir(tmp_path / "outra.db")
    novos = estado.importar(nova, arq)
    assert novos["phase"] == 2 and novos["edge"] == 1 and novos["review"] == 1
    assert nova.execute("SELECT from_id FROM edges WHERE to_id='b'").fetchone()[0] == "a"
    assert nova.execute("SELECT merged_sha FROM phases WHERE id='a'").fetchone()[0] == "abc123"
    # idempotente: de novo não duplica
    assert estado.importar(nova, arq) == {"phase": 0, "edge": 0, "review": 0, "merged_sha": 0}


def test_importar_completa_o_merged_sha_que_faltava(con, repo, tmp_path):
    fase(con, "a")
    con.execute("UPDATE phases SET merged_sha='zzz' WHERE id='a'")
    arq = tmp_path / "e.jsonl"
    estado.exportar(con, arq)
    outra = core.abrir(tmp_path / "o.db")
    fase(outra, "a")
    assert estado.importar(outra, arq)["merged_sha"] == 1


def test_importar_arquivo_inexistente_diz_qual(con, tmp_path):
    with pytest.raises(ErroBifrost, match="does not exist"):
        estado.importar(con, tmp_path / "nada.jsonl")


def test_saida_do_export_e_estavel_e_ordenada(con, repo, tmp_path):
    fase(con, "b")
    fase(con, "a")
    arq = tmp_path / "e.jsonl"
    estado.exportar(con, arq)
    ids = [json.loads(x)["id"] for x in arq.read_text().splitlines()]
    assert ids == ["a", "b"]


def test_cli_liberar_rodada_e_stats(con, repo, tmp_path, capsys, monkeypatch):
    fase(con, "a")
    db = tmp_path / "cli.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.abrir(db)
    fase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "liberar-rodada", "a"]) == 0
    assert '"teto": 4' in capsys.readouterr().out
    assert cli.main(["--repo", str(repo), "stats"]) == 0


def test_cli_merge_so_para_fase_aprovada_e_critica_pede_user_ok(
    con, repo, tmp_path, monkeypatch, capsys
):
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.abrir(db)
    fase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "only APPROVED" in capsys.readouterr().err
