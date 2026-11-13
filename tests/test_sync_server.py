"""Automatic send within the MCP server lifecycle."""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from bifrost import server
from tests.test_config import write


def names_of_threads() -> list[str]:
    return [t.name for t in threading.enumerate()]


@pytest.fixture
def environment(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_REPO", str(repo))
    monkeypatch.setenv("BIFROST_AGENT", "gemini-9")
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "estado" / "state.db"))
    monkeypatch.setenv("BIFROST_BATIMENTO_S", "3600")
    return tmp_path / "remote" / "r" / "LATEST.json"


def cycle(during=lambda: None) -> None:
    async def body() -> None:
        async with server._lifespan(None):
            during()

    asyncio.run(body())


def test_with_sync_shutdown_sends_state_and_thread_exits(repo, tmp_path, environment):
    write(repo, f'[sync]\ndestination = "dir:{tmp_path / "remote"}"\nname = "r"\n')
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in names_of_threads()))
    assert seen == [True]
    assert json.loads(environment.read_text())["seq"] >= 2  # connected and disconnected
    assert "bifrost-sync" not in names_of_threads()


def test_without_sync_no_thread_and_no_send(repo, tmp_path, environment):
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in names_of_threads()))
    assert seen == [False]
    assert not (tmp_path / "remote").exists()


def test_interval_zero_manual_only_has_no_thread_and_no_send_on_exit(repo, tmp_path, environment):
    write(repo, f'[sync]\ndestination = "dir:{tmp_path / "remote"}"\nname = "r"\ninterval = 0\n')
    seen: list[bool] = []
    cycle(lambda: seen.append("bifrost-sync" in names_of_threads()))
    assert seen == [False] and not (tmp_path / "remote").exists()


def test_invalid_config_does_not_crash_server(repo, tmp_path, environment):
    write(repo, '[sync]\ndestination = "ftp://x"\n')
    cycle()  # does not raise


def test_destination_failure_does_not_crash_shutdown(repo, tmp_path, environment):
    file = tmp_path / "e-um-arquivo"
    file.write_text("x")
    write(repo, f'[sync]\ndestination = "dir:{file / "dentro"}"\nname = "r"\n')
    cycle()  # the destination is impossible: the error is recorded, nothing is sent
    assert Path(file).read_text() == "x"
