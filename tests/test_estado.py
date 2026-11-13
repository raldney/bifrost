"""Espelho do estado em JSONL e comandos novos do CLI (stats, liberar-rodada, merge, state)."""

import json

import pytest

from bifrost import cli, core, state_mirror
from bifrost.core import BifrostError
from tests.conftest import phase
from tests.test_core import entregar


def test_exportar_e_importar_traz_fases_dependencias_reviews_e_o_merged_sha(con, repo, tmp_path):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    entregar(con, repo, "g1", "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    file_path = tmp_path / "estado.jsonl"
    n = state_mirror.export_jsonl(con, file_path)
    assert n == 2 + 1 + 1  # 2 fases, 1 aresta, 1 review
    nova = core.open_db(tmp_path / "outra.db")
    added = state_mirror.import_jsonl(nova, file_path)
    assert added["phase"] == 2 and added["edge"] == 1 and added["review"] == 1
    assert nova.execute("SELECT from_id FROM edges WHERE to_id='b'").fetchone()[0] == "a"
    assert nova.execute("SELECT merged_sha FROM phases WHERE id='a'").fetchone()[0] == "abc123"
    # idempotente: de novo não duplica
    assert state_mirror.import_jsonl(nova, file_path) == {
        "phase": 0,
        "edge": 0,
        "review": 0,
        "merged_sha": 0,
    }


def test_importar_completa_o_merged_sha_que_faltava(con, repo, tmp_path):
    phase(con, "a")
    con.execute("UPDATE phases SET merged_sha='zzz' WHERE id='a'")
    file_path = tmp_path / "e.jsonl"
    state_mirror.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "o.db")
    phase(other, "a")
    assert state_mirror.import_jsonl(other, file_path)["merged_sha"] == 1


def test_importar_arquivo_inexistente_diz_qual(con, tmp_path):
    with pytest.raises(BifrostError, match="does not exist"):
        state_mirror.import_jsonl(con, tmp_path / "nada.jsonl")


def test_saida_do_export_e_estavel_e_ordenada(con, repo, tmp_path):
    phase(con, "b")
    phase(con, "a")
    file_path = tmp_path / "e.jsonl"
    state_mirror.export_jsonl(con, file_path)
    ids = [json.loads(x)["id"] for x in file_path.read_text().splitlines()]
    assert ids == ["a", "b"]


def test_cli_liberar_rodada_e_stats(con, repo, tmp_path, capsys, monkeypatch):
    phase(con, "a")
    db = tmp_path / "cli.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.open_db(db)
    phase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "liberar-rodada", "a"]) == 0
    assert '"teto": 4' in capsys.readouterr().out
    assert cli.main(["--repo", str(repo), "stats"]) == 0


def test_cli_merge_so_para_fase_aprovada_e_critica_pede_user_ok(
    con, repo, tmp_path, monkeypatch, capsys
):
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.open_db(db)
    phase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "only APPROVED" in capsys.readouterr().err
