"""Memória durável: fatos por conteúdo, espelho em JSONL e junção entre máquinas."""

import pytest

from bifrost import core, memory
from bifrost.core import BifrostError


@pytest.fixture
def con(tmp_path):
    return core.open_db(tmp_path / "a.db")


def test_o_mesmo_fato_e_um_so(con):
    a = memory.remember(con, "Usar  Python 3.14", tag="decisao")
    b = memory.remember(con, "usar python 3.14")
    assert a == b and len(memory.facts(con)) == 1


def test_fato_vazio_e_recusado(con):
    with pytest.raises(BifrostError, match="empty"):
        memory.remember(con, "   ")


def test_esquecer_e_a_lapide_viaja_pelo_arquivo(con, tmp_path):
    mid = memory.remember(con, "fato", now=1.0)
    file_path = tmp_path / "m.jsonl"
    memory.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "b.db")
    memory.import_jsonl(other, file_path)
    assert [f["id"] for f in memory.facts(other)] == [mid]
    memory.forget(con, mid, now=2.0)
    memory.export_jsonl(con, file_path)
    memory.import_jsonl(other, file_path)
    assert memory.facts(other) == []


def test_a_edicao_mais_recente_vence_na_juncao(con, tmp_path):
    mid = memory.remember(con, "fato", tag="velha", now=1.0)
    file_path = tmp_path / "m.jsonl"
    memory.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "b.db")
    memory.remember(other, "fato", tag="nova", now=5.0)
    assert memory.import_jsonl(other, file_path) == 0  # o arquivo é mais velho: nada muda
    assert memory.facts(other)[0]["tag"] == "nova" and memory.facts(other)[0]["id"] == mid


def test_linha_invalida_diz_onde(con, tmp_path):
    file_path = tmp_path / "m.jsonl"
    file_path.write_text('{"id": "x"}\n')
    with pytest.raises(BifrostError, match=r"m\.jsonl:1"):
        memory.import_jsonl(con, file_path)


def test_prime_traz_fatos_por_tag_e_cria_o_arquivo(con, tmp_path):
    memory.remember(con, "sem Co-Authored-By", tag="git")
    text = memory.prime(con, tmp_path)
    assert "## git" in text and "sem Co-Authored-By" in text and "## Queue" in text
    assert (tmp_path / memory.FILE).exists()
