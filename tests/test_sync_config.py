"""`[sync]` do config.toml: validação das chaves e dos esquemas do destino."""

import pytest

from bifrost import config
from bifrost.core import BifrostError
from tests.test_config import escrever


def test_sem_tabela_sync_o_recurso_esta_desligado(tmp_path):
    assert config.load(tmp_path).sync is None


def test_padroes_de_intervalo_e_retencao(tmp_path):
    escrever(tmp_path, '[sync]\ndestination = "dir:/tmp/x"\n')
    s = config.load(tmp_path).sync
    assert s is not None
    assert (s.destination, s.name, s.interval, s.keep) == ("dir:/tmp/x", None, 60, 30)


def test_aceita_s3_e_dir_e_os_campos_opcionais(tmp_path):
    escrever(
        tmp_path,
        '[sync]\ndestination = "s3://bkt/pre/fixo"\nname = "meu-repo"\ninterval = 0\nkeep = 1\n',
    )
    s = config.load(tmp_path).sync
    assert s is not None
    assert (s.destination, s.name, s.interval, s.keep) == ("s3://bkt/pre/fixo", "meu-repo", 0, 1)


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ('destination = "ftp://x/y"', "sync.destination"),
        ('destination = "dir:relativo"', "sync.destination"),
        ('destination = "s3://"', "sync.destination"),
        ("interval = 5", "sync.destination"),  # sem destino
        ('destination = "dir:/x"\ninterval = -1', "sync.interval"),
        ('destination = "dir:/x"\ninterval = true', "sync.interval"),
        ('destination = "dir:/x"\nkeep = 0', "sync.keep"),
        ('destination = "dir:/x"\nname = "../fuga"', "sync.name"),
        ('destination = "dir:/x"\nbanana = 1', "sync.banana"),
    ],
)
def test_config_invalida_nomeia_a_chave_e_o_arquivo(tmp_path, body, key):
    escrever(tmp_path, f"[sync]\n{body}\n")
    with pytest.raises(BifrostError) as e:
        config.load(tmp_path)
    assert key in str(e.value) and "config.toml" in str(e.value)
    assert e.value.code == "CONFIG_INVALID"


def test_intervalo_zero_e_reter_um_sao_validos_nas_fronteiras(tmp_path):
    escrever(tmp_path, '[sync]\ndestination = "dir:/x"\ninterval = 0\nkeep = 1\n')
    assert config.load(tmp_path).sync is not None
