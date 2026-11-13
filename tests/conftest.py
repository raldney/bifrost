"""Repositório git de verdade (bare como `origin` + clone) e banco temporário para cada teste."""

import os
import subprocess
from pathlib import Path

import pytest

from bifrost import core


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def commitar(cwd: Path, name: str, content: str = "x\n", msg: str = "mudança") -> None:
    file = cwd / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)


@pytest.fixture(autouse=True)
def _casa_isolada(tmp_path_factory, monkeypatch):
    """Nenhum teste escreve na configuração real dos clientes (~/.gemini, ~/.codex, ~/.config).

    Já aconteceu: `bifrost connect` rodado por um teste gravou um caminho de /tmp no
    registro real."""
    real = Path.home()
    matches = tmp_path_factory.mktemp("casa")
    # o `uv` precisa achar o cache e os Pythons de verdade para subir o servidor MCP
    monkeypatch.setenv("UV_CACHE_DIR", os.environ.get("UV_CACHE_DIR", str(real / ".cache" / "uv")))
    monkeypatch.setenv(
        "UV_PYTHON_INSTALL_DIR",
        os.environ.get("UV_PYTHON_INSTALL_DIR", str(real / ".local" / "share" / "uv" / "python")),
    )
    monkeypatch.setenv("HOME", str(matches))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(matches / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(matches / ".local" / "state"))
    monkeypatch.setenv("BIFROST_SILENCIO", "1")
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(matches / "opencode.json"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    source = tmp_path / "origem.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(source)], check=True)
    clone = tmp_path / "projeto"
    subprocess.run(["git", "clone", "-q", str(source), str(clone)], check=True)
    git(clone, "config", "user.email", "t@t")
    git(clone, "config", "user.name", "t")
    git(clone, "checkout", "-q", "-b", "main")
    commitar(clone, "README.md", "base\n", "base")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "branch", "integ")
    git(clone, "push", "-q", "origin", "integ")
    return clone


@pytest.fixture
def con(tmp_path: Path):
    c = core.open_db(tmp_path / "estado" / "state.db")
    yield c
    c.close()


def phase(  # noqa: PLR0913
    con, phase_id: str, *, blocked_by=(), lane=None, touches=None, critical=False, priority=2
):
    # sem `touches` o review é recusado (padrão seguro): os testes usam escopo aberto, salvo `()`
    touches = ("**",) if touches is None else touches
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=f"Fase {phase_id}",
        instructions="faça", base_branch="integ", lane=lane, touches=touches,
        blocked_by=blocked_by, critical=critical, priority=priority,
    )  # fmt: skip


def merge_(repo: Path, branch: str) -> None:
    """Simula o merge do dono do projeto na branch de integração (--no-ff) e o push."""
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge", branch)
    git(repo, "push", "-q", "origin", "integ")
    git(repo, "checkout", "-q", "main")
