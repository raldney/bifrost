"""Guarda de pre-commit: confere o escopo (`touches`) da fase já no commit, não só no review.

`verificar` é o coração (usado por `ponte guard`); `instalar_hook` grava o `pre-commit` que o chama.
O casamento de padrão é o MESMO do `request_review` (`core._checar_escopo`): uma regra só.
"""

import sqlite3
import stat
import subprocess
from pathlib import Path

from ponte import core
from ponte.config import Config
from ponte.erros import ErroPonte

ASSINATURA = "# ponte-hook: gerenciado por `ponte install-hook`"
_RAIZ_DO_PONTE = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _em_stage(cwd: Path) -> list[str]:
    r = subprocess.run(
        ["git", "-C", str(cwd), "diff", "--cached", "--no-renames", "--name-only", "-z"],
        capture_output=True,
        check=False,
    )
    if r.returncode != 0:
        raise ErroPonte(f"git diff --cached falhou: {r.stderr.decode(errors='replace').strip()}")
    return [n.decode("utf-8", errors="surrogateescape") for n in r.stdout.split(b"\0") if n]


def verificar(con: sqlite3.Connection, cwd: Path, cfg: Config) -> None:
    """Recusa (ErroPonte) se algum arquivo em stage está fora do `touches` da fase do branch atual.
    Branch que não é de nenhuma fase (main, integração, detached): não faz nada."""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    f = con.execute("SELECT * FROM phases WHERE branch=?", (branch,)).fetchone()
    if f is None:
        return
    try:
        core._checar_escopo(f, _em_stage(cwd), cfg)  # pyright: ignore[reportPrivateUsage]
    except ErroPonte as e:
        raise ErroPonte(f"commit recusado na fase '{f['id']}' ({branch}): {e}") from e


def _comando_do_ponte() -> str:
    lancador = _RAIZ_DO_PONTE / "bin" / "ponte"
    return f'"{lancador}"' if lancador.is_file() else "ponte"


def instalar_hook(repo: Path) -> tuple[Path, bool]:
    """Grava `pre-commit` chamando `ponte guard`. Devolve (arquivo, criado_ou_atualizado).
    Hook existente que não é do ponte é recusado, nunca sobrescrito."""
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if r.returncode != 0:
        raise ErroPonte(f"{repo} não é um repositório git")
    hook = Path(r.stdout.strip()) / "pre-commit"
    if hook.exists() and ASSINATURA not in hook.read_text(encoding="utf-8", errors="replace"):
        raise ErroPonte(
            f"já existe um pre-commit que não é do ponte em {hook}; não vou sobrescrever. "
            "Chame `ponte guard` dentro dele, se quiser a checagem de escopo"
        )
    texto = f"#!/bin/sh\n{ASSINATURA}\nexec {_comando_do_ponte()} guard\n"
    mudou = not hook.exists() or hook.read_text(encoding="utf-8") != texto
    if mudou:
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(texto, encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook, mudou
