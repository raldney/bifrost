"""Repositório git de verdade (bare como `origin` + clone) e banco temporário para cada teste."""

import subprocess
from pathlib import Path

import pytest

from ponte import core


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def commitar(cwd: Path, nome: str, conteudo: str = "x\n", msg: str = "mudança") -> None:
    arquivo = cwd / nome
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(conteudo)
    git(cwd, "add", nome)
    git(cwd, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origem = tmp_path / "origem.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origem)], check=True)
    clone = tmp_path / "projeto"
    subprocess.run(["git", "clone", "-q", str(origem), str(clone)], check=True)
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
    c = core.abrir(tmp_path / "estado" / "state.db")
    yield c
    c.close()


def fase(  # noqa: PLR0913
    con, fid: str, *, blocked_by=(), lane=None, touches=(), critical=False, priority=2
):
    core.upsert_phase(
        con, fid, plan="t", phase=fid, slug=fid, title=f"Fase {fid}",
        instructions="faça", base_branch="integ", lane=lane, touches=touches,
        blocked_by=blocked_by, critical=critical, priority=priority,
    )  # fmt: skip


def mesclar(repo: Path, branch: str) -> None:
    """Simula o merge do dono do projeto na branch de integração (--no-ff) e o push."""
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge", branch)
    git(repo, "push", "-q", "origin", "integ")
    git(repo, "checkout", "-q", "main")
