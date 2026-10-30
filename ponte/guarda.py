"""Pre-commit guard: checks the phase's scope (`touches`) at commit time, not only at review.

`verificar` is the core (used by `ponte guard`); `instalar_hook` writes the `pre-commit` that calls
it. The pattern matching is the SAME as `request_review`'s (`core._checar_escopo`): a single rule.
"""

import sqlite3
import stat
import subprocess
from pathlib import Path

from ponte import core
from ponte.config import Config
from ponte.erros import ErroPonte

ASSINATURA = "# ponte-hook: managed by `ponte install-hook`"
# Hooks written by older versions carry the signature in Portuguese; both are recognized as ponte's.
_MARCA_DO_HOOK = "# ponte-hook:"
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
        raise ErroPonte(f"git diff --cached failed: {r.stderr.decode(errors='replace').strip()}")
    return [n.decode("utf-8", errors="surrogateescape") for n in r.stdout.split(b"\0") if n]


def verificar(con: sqlite3.Connection, cwd: Path, cfg: Config) -> None:
    """Refuses (ErroPonte) if any staged file is outside the `touches` of the current branch's
    phase. A branch that belongs to no phase (main, integration, detached): does nothing."""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    f = con.execute("SELECT * FROM phases WHERE branch=?", (branch,)).fetchone()
    if f is None:
        return
    try:
        core._checar_escopo(f, _em_stage(cwd), cfg)  # pyright: ignore[reportPrivateUsage]
    except ErroPonte as e:
        raise ErroPonte(f"commit refused in phase '{f['id']}' ({branch}): {e}") from e


def _comando_do_ponte() -> str:
    lancador = _RAIZ_DO_PONTE / "bin" / "ponte"
    return f'"{lancador}"' if lancador.is_file() else "ponte"


def instalar_hook(repo: Path) -> tuple[Path, bool]:
    """Writes `pre-commit` calling `ponte guard`. Returns (file, created_or_updated).
    An existing hook that is not ponte's is refused, never overwritten."""
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if r.returncode != 0:
        raise ErroPonte(f"{repo} is not a git repository")
    hook = Path(r.stdout.strip()) / "pre-commit"
    if hook.exists() and _MARCA_DO_HOOK not in hook.read_text(encoding="utf-8", errors="replace"):
        raise ErroPonte(
            f"a pre-commit that is not ponte's already exists at {hook}; I will not overwrite it. "
            "Call `ponte guard` inside it if you want the scope check"
        )
    texto = f"#!/bin/sh\n{ASSINATURA}\nexec {_comando_do_ponte()} guard\n"
    mudou = not hook.exists() or hook.read_text(encoding="utf-8") != texto
    if mudou:
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(texto, encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook, mudou
