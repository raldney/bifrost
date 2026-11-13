"""Memória durável: fatos por conteúdo, espelho em JSONL e junção entre máquinas."""

import pytest

from bifrost import core, memoria
from bifrost.core import ErroBifrost


@pytest.fixture
def con(tmp_path):
    return core.abrir(tmp_path / "a.db")


def test_o_mesmo_fato_e_um_so(con):
    a = memoria.lembrar(con, "Usar  Python 3.14", tag="decisao")
    b = memoria.lembrar(con, "usar python 3.14")
    assert a == b and len(memoria.fatos(con)) == 1


def test_fato_vazio_e_recusado(con):
    with pytest.raises(ErroBifrost, match="empty"):
        memoria.lembrar(con, "   ")


def test_esquecer_e_a_lapide_viaja_pelo_arquivo(con, tmp_path):
    mid = memoria.lembrar(con, "fato", agora=1.0)
    arq = tmp_path / "m.jsonl"
    memoria.exportar(con, arq)
    outra = core.abrir(tmp_path / "b.db")
    memoria.importar(outra, arq)
    assert [f["id"] for f in memoria.fatos(outra)] == [mid]
    memoria.esquecer(con, mid, agora=2.0)
    memoria.exportar(con, arq)
    memoria.importar(outra, arq)
    assert memoria.fatos(outra) == []


def test_a_edicao_mais_recente_vence_na_juncao(con, tmp_path):
    mid = memoria.lembrar(con, "fato", tag="velha", agora=1.0)
    arq = tmp_path / "m.jsonl"
    memoria.exportar(con, arq)
    outra = core.abrir(tmp_path / "b.db")
    memoria.lembrar(outra, "fato", tag="nova", agora=5.0)
    assert memoria.importar(outra, arq) == 0  # o arquivo é mais velho: nada muda
    assert memoria.fatos(outra)[0]["tag"] == "nova" and memoria.fatos(outra)[0]["id"] == mid


def test_linha_invalida_diz_onde(con, tmp_path):
    arq = tmp_path / "m.jsonl"
    arq.write_text('{"id": "x"}\n')
    with pytest.raises(ErroBifrost, match=r"m\.jsonl:1"):
        memoria.importar(con, arq)


def test_prime_traz_fatos_por_tag_e_cria_o_arquivo(con, tmp_path):
    memoria.lembrar(con, "sem Co-Authored-By", tag="git")
    texto = memoria.prime(con, tmp_path)
    assert "## git" in texto and "sem Co-Authored-By" in texto and "## Queue" in texto
    assert (tmp_path / memoria.ARQUIVO).exists()
