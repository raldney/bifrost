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
    return tmp_path / "remote" / "r" / "LATEST.json"


def cycle(durante=lambda: None) -> None:
    async def body() -> None:
        async with server._lifespan(None):
            durante()

    asyncio.run(body())


def test_com_sync_o_encerramento_envia_o_estado_e_a_thread_some(repo, tmp_path, ambiente):
    escrever(repo, f'[sync]\ndestination = "dir:{tmp_path / "remote"}"\nname = "r"\n')
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in nomes_de_threads()))
    assert seen == [True]
    assert json.loads(ambiente.read_text())["seq"] >= 2  # conectou e desconectou
    assert "bifrost-sync" not in nomes_de_threads()


def test_sem_sync_nao_existe_thread_nem_envio(repo, tmp_path, ambiente):
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in nomes_de_threads()))
    assert seen == [False]
    assert not (tmp_path / "remote").exists()


def test_intervalo_zero_e_so_manual_sem_thread_nem_envio_ao_sair(repo, tmp_path, ambiente):
    escrever(repo, f'[sync]\ndestination = "dir:{tmp_path / "remote"}"\nname = "r"\ninterval = 0\n')
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in nomes_de_threads()))
    assert seen == [False] and not (tmp_path / "remote").exists()


def test_config_invalida_nao_derruba_o_servidor(repo, tmp_path, ambiente):
    escrever(repo, '[sync]\ndestination = "ftp://x"\n')
    cycle()  # não levanta


def test_falha_do_destino_nao_derruba_o_encerramento(repo, tmp_path, ambiente):
    file = tmp_path / "e-um-arquivo"
    file.write_text("x")
    escrever(repo, f'[sync]\ndestination = "dir:{file / "dentro"}"\nname = "r"\n')
    cycle()  # o destino é impossível: o erro é registrado, nada sobe
    assert Path(file).read_text() == "x"
