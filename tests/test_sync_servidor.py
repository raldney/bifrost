"""Envio automático dentro do ciclo de vida do servidor MCP."""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from bifrost import server
from tests.test_config import escrever


def nomes_de_threads() -> list[str]:
    return [t.name for t in threading.enumerate()]


@pytest.fixture
def ambiente(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_REPO", str(repo))
    monkeypatch.setenv("BIFROST_AGENT", "gemini-9")
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "estado" / "state.db"))
    monkeypatch.setenv("BIFROST_BATIMENTO_S", "3600")
    return tmp_path / "remoto" / "r" / "LATEST.json"


def ciclo(durante=lambda: None) -> None:
    async def corpo() -> None:
        async with server._ciclo_de_vida(None):
            durante()

    asyncio.run(corpo())


def test_com_sync_o_encerramento_envia_o_estado_e_a_thread_some(repo, tmp_path, ambiente):
    escrever(repo, f'[sync]\ndestino = "dir:{tmp_path / "remoto"}"\nnome = "r"\n')
    vistos: list[bool] = []
    ciclo(lambda: vistos.append("bifrost-sync" in nomes_de_threads()))
    assert vistos == [True]
    assert json.loads(ambiente.read_text())["seq"] >= 2  # conectou e desconectou
    assert "bifrost-sync" not in nomes_de_threads()


def test_sem_sync_nao_existe_thread_nem_envio(repo, tmp_path, ambiente):
    vistos: list[bool] = []
    ciclo(lambda: vistos.append("bifrost-sync" in nomes_de_threads()))
    assert vistos == [False]
    assert not (tmp_path / "remoto").exists()


def test_intervalo_zero_e_so_manual_sem_thread_nem_envio_ao_sair(repo, tmp_path, ambiente):
    escrever(repo, f'[sync]\ndestino = "dir:{tmp_path / "remoto"}"\nnome = "r"\nintervalo = 0\n')
    vistos: list[bool] = []
    ciclo(lambda: vistos.append("bifrost-sync" in nomes_de_threads()))
    assert vistos == [False] and not (tmp_path / "remoto").exists()


def test_config_invalida_nao_derruba_o_servidor(repo, tmp_path, ambiente):
    escrever(repo, '[sync]\ndestino = "ftp://x"\n')
    ciclo()  # não levanta


def test_falha_do_destino_nao_derruba_o_encerramento(repo, tmp_path, ambiente):
    arquivo = tmp_path / "e-um-arquivo"
    arquivo.write_text("x")
    escrever(repo, f'[sync]\ndestino = "dir:{arquivo / "dentro"}"\nnome = "r"\n')
    ciclo()  # o destino é impossível: o erro é registrado, nada sobe
    assert Path(arquivo).read_text() == "x"
