"""`[sync]` do config.toml: validação das chaves e dos esquemas do destino."""

import pytest

from bifrost import config
from bifrost.core import ErroBifrost
from tests.test_config import escrever


def test_sem_tabela_sync_o_recurso_esta_desligado(tmp_path):
    assert config.carregar(tmp_path).sync is None


def test_padroes_de_intervalo_e_retencao(tmp_path):
    escrever(tmp_path, '[sync]\ndestino = "dir:/tmp/x"\n')
    s = config.carregar(tmp_path).sync
    assert s is not None
    assert (s.destino, s.nome, s.intervalo, s.reter) == ("dir:/tmp/x", None, 60, 30)


def test_aceita_s3_e_dir_e_os_campos_opcionais(tmp_path):
    escrever(
        tmp_path,
        '[sync]\ndestino = "s3://bkt/pre/fixo"\nnome = "meu-repo"\nintervalo = 0\nreter = 1\n',
    )
    s = config.carregar(tmp_path).sync
    assert s is not None
    assert (s.destino, s.nome, s.intervalo, s.reter) == ("s3://bkt/pre/fixo", "meu-repo", 0, 1)


@pytest.mark.parametrize(
    ("corpo", "chave"),
    [
        ('destino = "ftp://x/y"', "sync.destino"),
        ('destino = "dir:relativo"', "sync.destino"),
        ('destino = "s3://"', "sync.destino"),
        ("intervalo = 5", "sync.destino"),  # sem destino
        ('destino = "dir:/x"\nintervalo = -1', "sync.intervalo"),
        ('destino = "dir:/x"\nintervalo = true', "sync.intervalo"),
        ('destino = "dir:/x"\nreter = 0', "sync.reter"),
        ('destino = "dir:/x"\nnome = "../fuga"', "sync.nome"),
        ('destino = "dir:/x"\nbanana = 1', "sync.banana"),
    ],
)
def test_config_invalida_nomeia_a_chave_e_o_arquivo(tmp_path, corpo, chave):
    escrever(tmp_path, f"[sync]\n{corpo}\n")
    with pytest.raises(ErroBifrost) as e:
        config.carregar(tmp_path)
    assert chave in str(e.value) and "config.toml" in str(e.value)
    assert e.value.codigo == "CONFIG_INVALID"


def test_intervalo_zero_e_reter_um_sao_validos_nas_fronteiras(tmp_path):
    escrever(tmp_path, '[sync]\ndestino = "dir:/x"\nintervalo = 0\nreter = 1\n')
    assert config.carregar(tmp_path).sync is not None
