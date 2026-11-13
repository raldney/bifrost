"""Pre-commit guard: checks the phase's scope (`touches`) at commit time, not only at review.

`verificar` is the core (used by `bifrost guard`); `instalar_hook` writes the `pre-commit` that
calls it. The pattern matching is the SAME as `request_review`'s (`core._checar_escopo`): a single
rule.
"""

import sqlite3
import stat
import subprocess
from pathlib import Path

from bifrost import core
from bifrost.config import Config
from bifrost.erros import ErroBifrost

ASSINATURA = "# bifrost-hook: managed by `bifrost install-hook`"
# Hooks written by older versions carry the signature in Portuguese, or the tool's old name
# (`ponte`); all are recognized as bifrost's and rewritten by `install-hook`.
_MARCA_DO_HOOK = "# bifrost-hook:"
MARCA_LEGADA = "# ponte-hook:"
_RAIZ_DO_BIFROST = Path(__file__).resolve().parent.parent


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
        raise ErroBifrost(f"git diff --cached failed: {r.stderr.decode(errors='replace').strip()}")
    return [n.decode("utf-8", errors="surrogateescape") for n in r.stdout.split(b"\0") if n]


def verificar(con: sqlite3.Connection, cwd: Path, cfg: Config) -> None:
    """Refuses (ErroBifrost) if any staged file is outside the `touches` of the current branch's
    phase. A branch that belongs to no phase (main, integration, detached): does nothing."""
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    f = con.execute("SELECT * FROM phases WHERE branch=?", (branch,)).fetchone()
    if f is None:
        return
    try:
        core._checar_escopo(f, _em_stage(cwd), cfg)  # pyright: ignore[reportPrivateUsage]
    except ErroBifrost as e:
        raise ErroBifrost(f"commit refused in phase '{f['id']}' ({branch}): {e}") from e


def _comando_do_bifrost() -> str:
    lancador = _RAIZ_DO_BIFROST / "bin" / "bifrost"
    return f'"{lancador}"' if lancador.is_file() else "bifrost"


def instalar_hook(repo: Path) -> tuple[Path, bool]:
    """Writes `pre-commit` calling `bifrost guard`. Returns (file, created_or_updated).
    An existing hook that is not bifrost's is refused, never overwritten."""
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if r.returncode != 0:
        raise ErroBifrost(f"{repo} is not a git repository")
    hook = Path(r.stdout.strip()) / "pre-commit"
    atual = hook.read_text(encoding="utf-8", errors="replace") if hook.exists() else ""
    if hook.exists() and _MARCA_DO_HOOK not in atual and MARCA_LEGADA not in atual:
        raise ErroBifrost(
            f"a pre-commit that is not bifrost's already exists at {hook}; "
            "I will not overwrite it. Call `bifrost guard` inside it if you want the scope check"
        )
    texto = f"#!/bin/sh\n{ASSINATURA}\nexec {_comando_do_bifrost()} guard\n"
    mudou = not hook.exists() or hook.read_text(encoding="utf-8") != texto
    if mudou:
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(texto, encoding="utf-8")
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return hook, mudou
