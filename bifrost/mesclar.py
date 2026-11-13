# pyright: reportPrivateUsage=false
"""Native merge of an APPROVED phase (`bifrost merge FASE`), with no project script.

Order: the phase branch's HEAD must be the approved review's `head_sha`; `[merge].checks` run in
the phase's worktree; `git merge --no-ff` of that exact sha into the PHASE's `base_branch` (the one
in the database) in the integration checkout (`[merge].worktree`, or `repo`); push with 3 attempts;
the phase is marked MERGED only after git proves the sha is an ancestor of the remote base; then
`[merge].depois` hooks run. The owner's confirmation (TTY + typing the id) is the caller's job.
"""

import os
import shlex
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from bifrost import core
from bifrost.config import Config
from bifrost.erros import ErroBifrost

TENTATIVAS_PUSH = 3
TIMEOUT_CMD_S = 1800


def _rodar(
    cmd: str, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            shlex.split(cmd), cwd=cwd, capture_output=True, text=True, check=False,
            timeout=TIMEOUT_CMD_S, env=env,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"{type(e).__name__}: {e}")


def _falha(codigo: str, cmd: str, r: subprocess.CompletedProcess[str], cwd: Path) -> ErroBifrost:
    saida = "\n".join((r.stdout + r.stderr).strip().splitlines()[-40:])
    return ErroBifrost(f"$ {cmd}  (exit {r.returncode}, cwd {cwd})\n{saida}", codigo=codigo)


def _worktree_da_branch(repo: Path, branch: str) -> Path | None:
    saida = core._git(repo, "worktree", "list", "--porcelain").stdout
    atual: str | None = None
    for linha in saida.splitlines():
        if linha.startswith("worktree "):
            atual = linha[9:]
        elif linha == f"branch refs/heads/{branch}" and atual:
            return Path(atual)
    return None


def _head_da_branch(repo: Path, branch: str) -> str:
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        r = core._git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
        if r.returncode == 0:
            return r.stdout.strip()
    raise ErroBifrost(f"branch {branch!r} of the phase does not exist", codigo="MERGE_NO_BRANCH")


def _integracao(repo: Path, cfg: Config, base: str) -> Path:
    escolhido = cfg.merge.worktrees.get(base, cfg.merge.worktree)  # map > single > repo
    destino = repo if escolhido is None else repo / escolhido
    if not destino.is_dir():
        raise ErroBifrost(
            f"integration checkout {destino} does not exist", codigo="MERGE_NO_WORKTREE"
        )
    atual = core._git(destino, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if atual != base:
        raise ErroBifrost(
            f"integration checkout {destino} is on '{atual}', the phase's base is '{base}': "
            "point `[merge].worktree` to a checkout of that base",
            codigo="MERGE_WRONG_BASE",
        )
    if core._git(destino, "status", "--porcelain").stdout.strip():
        raise ErroBifrost(
            f"integration checkout {destino} has uncommitted changes", codigo="MERGE_DIRTY"
        )
    return destino


def preparar(con: sqlite3.Connection, repo: Path, fase_id: str) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Pre-flight (before asking the owner): returns (phase, approved review); refuses if the
    branch's HEAD is not the approved sha."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (fase_id,)).fetchone()
    r = con.execute(
        "SELECT * FROM reviews WHERE phase_id=? AND verdict='approved' ORDER BY id DESC LIMIT 1",
        (fase_id,),
    ).fetchone()
    head = _head_da_branch(repo, f["branch"])
    if head != r["head_sha"]:
        raise ErroBifrost(
            f"HEAD of {f['branch']} is {head[:8]} but the approved review {r['id']} is "
            f"{r['head_sha'][:8]}: new commits after the approval; ask for a new review",
            codigo="MERGE_HEAD_DIVERGED",
        )
    return f, r


def _checks(repo: Path, cfg: Config, branch: str) -> None:
    if not cfg.merge.checks:
        return
    wt = _worktree_da_branch(repo, branch)
    if wt is None:
        raise ErroBifrost(
            f"no worktree has {branch} checked out to run the checks", codigo="MERGE_NO_WORKTREE"
        )
    for cmd in cfg.merge.checks:
        res = _rodar(cmd, wt / cfg.merge.cwd)
        if res.returncode != 0:
            raise _falha("MERGE_CHECK_FAILED", cmd, res, wt / cfg.merge.cwd)


def mesclar_fase(
    con: sqlite3.Connection, repo: Path, cfg: Config, fase_id: str, *, mensagem: str = ""
) -> dict[str, Any]:
    f, r = preparar(con, repo, fase_id)
    base, sha, branch = f["base_branch"], r["head_sha"], f["branch"]
    _checks(repo, cfg, branch)
    integ = _integracao(repo, cfg, base)
    git = core._git
    msg = mensagem or f"merge: {f['phase']} {f['title']} ({branch} -> {base})"
    git(integ, "fetch", "-q", "origin", base, check=False)
    git(integ, "merge", "--ff-only", "-q", f"origin/{base}", check=False)
    m = git(integ, "merge", "--no-ff", "-q", "-m", msg, sha, check=False)
    if m.returncode != 0:
        git(integ, "merge", "--abort", check=False)
        raise ErroBifrost(
            f"merge of {sha[:8]} into {base} failed (conflict?); the merge was aborted:\n"
            + (m.stdout + m.stderr).strip(),
            codigo="MERGE_CONFLICT",
        )
    erro = ""
    for _ in range(TENTATIVAS_PUSH):
        p = git(integ, "push", "-q", "origin", base, check=False)
        if p.returncode == 0:
            erro = ""
            break
        erro = (p.stderr or p.stdout).strip()
        git(integ, "fetch", "-q", "origin", base, check=False)
        git(integ, "merge", "--no-edit", "-q", f"origin/{base}", check=False)
    if erro:
        raise ErroBifrost(
            f"push of {base} failed {TENTATIVAS_PUSH} times: {erro}\nthe merge commit is local in "
            f"{integ}; push it by hand and run `bifrost merge` again",
            codigo="MERGE_PUSH_FAILED",
        )
    core._verificar_merge(integ, base, sha, fetch=True)
    with core.transacao(con):
        con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, fase_id))
        con.execute("UPDATE reviews SET verdict='merged', acked=0 WHERE id=?", (r["id"],))
        core._evento(
            con,
            "review_decided",
            "owner",
            fase_id,
            core._agora(None),
            review=r["id"],
            verdict="merged",
        )
    env = {**os.environ, "BIFROST_FASE": fase_id, "BIFROST_BRANCH": branch,
           "BIFROST_BASE_BRANCH": base, "BIFROST_REVIEW": str(r["id"])}  # fmt: skip
    for cmd in cfg.merge.depois:
        res = _rodar(cmd, integ, env)
        if res.returncode != 0:
            raise _falha("MERGE_HOOK_FAILED", cmd, res, integ)  # the phase is already MERGED
    return {"fase": fase_id, "review": r["id"], "merge": "ok", "sha": sha}
