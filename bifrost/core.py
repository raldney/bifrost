"""bifrost core: phase graph, reviews and git guards, with no dependency on the MCP SDK.

Everything takes the SQLite connection and, when it needs git, the path of the target repository.
The state lives outside the repository (`caminho_estado`). `agora` (epoch, in seconds) can be
injected for tests.

Roles: whoever implements asks for a review (`request_review`); another agent claims it
(`claim_review`) and decides (`submit_review`). bifrost never calls an LLM: it is a database plus
deterministic rules that answer "what is unblocked right now" (`ready_work`).
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bifrost.config import Config, ReviewGate
from bifrost.erros import ErroBifrost
from bifrost.globs import casa

LEASE_FASE_S = 30 * 60
CLAIM_REVIEW_S = 2 * 60 * 60
VEREDITOS = frozenset({"approved", "merged", "changes_requested", "blocked"})
SEVERIDADES = frozenset({"BLOQUEANTE", "IMPORTANTE", "MENOR"})
GRAVES = frozenset({"BLOQUEANTE", "IMPORTANTE"})
STATUS_ATIVOS = frozenset({"IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED"})
SESSAO_VENCIDA_S = 90  # with no heartbeat for this long, the agent's session is considered lost

ESQUEMA = """
CREATE TABLE IF NOT EXISTS phases (
    id TEXT PRIMARY KEY,
    plan TEXT NOT NULL, phase TEXT NOT NULL, slug TEXT NOT NULL, title TEXT NOT NULL,
    instructions TEXT NOT NULL,
    plan_path TEXT,
    priority INTEGER NOT NULL DEFAULT 2,
    critical INTEGER NOT NULL DEFAULT 0,
    lane TEXT,
    touches TEXT NOT NULL DEFAULT '[]',
    branch TEXT NOT NULL UNIQUE,
    base_branch TEXT NOT NULL,
    worktree TEXT,
    started INTEGER NOT NULL DEFAULT 0,
    merged_sha TEXT,
    claimed_by TEXT,
    lease_until REAL,
    dropped_at REAL,
    dropped_reason TEXT
);
CREATE TABLE IF NOT EXISTS edges (
    from_id TEXT NOT NULL REFERENCES phases(id),
    to_id TEXT NOT NULL REFERENCES phases(id),
    relation TEXT NOT NULL DEFAULT 'blocks',
    PRIMARY KEY (from_id, to_id, relation)
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phase_id TEXT NOT NULL REFERENCES phases(id),
    implemented_by TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    summary TEXT NOT NULL, tests TEXT NOT NULL,
    changed_files TEXT NOT NULL, commits INTEGER NOT NULL, stat TEXT NOT NULL DEFAULT '',
    criticality TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'PENDING',
    claimed_by TEXT, claim_until REAL,
    verdict TEXT, notes TEXT, findings TEXT,
    acked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_fase ON reviews(phase_id, id);
CREATE INDEX IF NOT EXISTS idx_reviews_inbox ON reviews(implemented_by, acked)
    WHERE verdict IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_edges_destino ON edges(to_id);
CREATE TABLE IF NOT EXISTS agents (
    session TEXT PRIMARY KEY,
    agent TEXT NOT NULL,
    pid INTEGER NOT NULL,
    cwd TEXT, client TEXT,
    started_at REAL NOT NULL, last_seen REAL NOT NULL, ended_at REAL
);
CREATE INDEX IF NOT EXISTS idx_agents_abertas ON agents(agent) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    agent TEXT, ref TEXT,
    data TEXT NOT NULL DEFAULT '{}'
);
"""


def _identidade_repo(repo: Path) -> str:
    """`<name>-<hash>`: the hash comes from the COMMON git directory (the same for the main checkout
    and for every worktree), so two repositories with the same name in different folders do not
    share a database, and a worktree uses the same database as its repository."""
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    comum = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else repo
    comum = comum.resolve()
    nome = comum.parent.name if comum.name == ".git" else comum.name.removesuffix(".git")
    return f"{nome}-{hashlib.sha1(str(comum).encode()).hexdigest()[:8]}"


def nome_do_repo(repo: Path) -> str:
    """Repository folder name, taken from the common git directory (so a worktree gives the name of
    its repository, not of its own folder)."""
    return _identidade_repo(repo).rsplit("-", 1)[0]


def caminho_estado(repo: Path) -> Path:
    """`~/.local/state/bifrost/<name>-<hash>/state.db`: outside the tree, the same for every
    worktree of the repository and never versioned."""
    return Path.home() / ".local" / "state" / "bifrost" / _identidade_repo(repo) / "state.db"


def abrir(caminho: Path | str) -> sqlite3.Connection:
    if str(caminho) != ":memory:":
        Path(caminho).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(caminho, isolation_level=None, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(ESQUEMA)
    _migrar(con)
    return con


def _migrar(con: sqlite3.Connection) -> None:
    """New columns in existing databases (`CREATE TABLE IF NOT EXISTS` does not add them)."""
    colunas = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    if "extra_rounds" not in colunas:
        con.execute("ALTER TABLE phases ADD COLUMN extra_rounds INTEGER NOT NULL DEFAULT 0")
    if "dropped_at" not in colunas:
        con.execute("ALTER TABLE phases ADD COLUMN dropped_at REAL")
    if "dropped_reason" not in colunas:
        con.execute("ALTER TABLE phases ADD COLUMN dropped_reason TEXT")
    _indice_um_aberto(con)


def _indice_um_aberto(con: sqlite3.Connection) -> None:
    """Invariant in the database itself: at most 1 open review (verdict IS NULL) per phase.
    A legacy database with duplicates cannot get the index yet; `reparar_reviews_abertos` (via
    `bifrost doctor --reparar`) marks the extras SUPERSEDED and creates it."""
    with contextlib.suppress(sqlite3.IntegrityError):
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_reviews_um_aberto"
            " ON reviews(phase_id) WHERE verdict IS NULL"
        )


def fases_com_review_duplicado(con: sqlite3.Connection) -> dict[str, list[int]]:
    """Phases with more than 1 open review (PENDING or CLAIMED): `{phase: [review ids]}`."""
    saida: dict[str, list[int]] = {}
    for r in con.execute(
        "SELECT phase_id, id FROM reviews WHERE verdict IS NULL ORDER BY phase_id, created_at, id"
    ):
        saida.setdefault(r["phase_id"], []).append(r["id"])
    return {k: v for k, v in saida.items() if len(v) > 1}


def _superseder(con: sqlite3.Connection, ids: list[int]) -> None:
    """Closes reviews without a verdict from a reviewer; history stays (nothing is deleted)."""
    con.executemany(
        "UPDATE reviews SET status='SUPERSEDED', verdict='superseded', claimed_by=NULL,"
        " claim_until=NULL, acked=1 WHERE id=? AND verdict IS NULL",
        [(i,) for i in ids],
    )


def reparar_reviews_abertos(con: sqlite3.Connection) -> dict[str, list[int]]:
    """Keeps the newest open review of each phase and marks the older ones SUPERSEDED. Returns
    `{phase: [superseded ids]}`. Recreates the unique index afterwards."""
    feito: dict[str, list[int]] = {}
    with transacao(con):
        for fid, ids in fases_com_review_duplicado(con).items():
            _superseder(con, ids[:-1])
            feito[fid] = ids[:-1]
    _indice_um_aberto(con)
    return feito


@contextmanager
def transacao(con: sqlite3.Connection) -> Generator[None]:
    """Transaction that already locks writes (two agents cannot win the same race)."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def _agora(agora: float | None) -> float:
    return time.time() if agora is None else agora


# ── git ──────────────────────────────────────────────────────────────────────────────────────


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if check and r.returncode != 0:
        raise ErroBifrost(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _ref_base(cwd: Path, base_branch: str) -> str:
    for ref in (f"origin/{base_branch}", base_branch):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    raise ErroBifrost(
        f"base '{base_branch}' does not exist (nor origin/{base_branch}) in this repository"
    )


def _prefixo(padrao: str) -> str:
    cortes = [i for i, c in enumerate(padrao) if c in "*?["]
    return padrao[: cortes[0]] if cortes else padrao


def _sobrepoe(a: Iterable[str], b: Iterable[str]) -> bool:
    return any(
        _prefixo(x).startswith(_prefixo(y)) or _prefixo(y).startswith(_prefixo(x))
        for x in a
        for y in b
    )


# ── phases and edges ──────────────────────────────────────────────────────────────────────────


def _fase(con: sqlite3.Connection, fase_id: str) -> sqlite3.Row:
    f = con.execute("SELECT * FROM phases WHERE id=?", (fase_id,)).fetchone()
    if f is None:
        raise ErroBifrost(f"phase '{fase_id}' does not exist", codigo="PHASE_NOT_FOUND")
    return f


def _alcanca(con: sqlite3.Connection, origem: str, alvo: str) -> bool:
    """Is there a path `origem -> ... -> alvo` along the edges (blocker -> blocked)?"""
    visto: set[str] = set()
    pilha = [origem]
    while pilha:
        atual = pilha.pop()
        if atual == alvo:
            return True
        if atual in visto:
            continue
        visto.add(atual)
        pilha += [
            r["to_id"]
            for r in con.execute("SELECT to_id FROM edges WHERE from_id=?", (atual,)).fetchall()
        ]
    return False


def upsert_phase(  # noqa: PLR0913
    con: sqlite3.Connection,
    id: str,
    *,
    plan: str,
    phase: str,
    slug: str,
    title: str,
    instructions: str,
    base_branch: str,
    branch: str | None = None,
    plan_path: str | None = None,
    priority: int = 2,
    critical: bool = False,
    lane: str | None = None,
    touches: Iterable[str] = (),
    blocked_by: Iterable[str] = (),
) -> None:
    """Registers or updates a phase and its dependencies (`blocked_by`). The state (started,
    merged, claim) is never touched by an upsert. Cycles are refused."""
    blocked_by = list(blocked_by)
    branch = branch or f"feat/{plan}-{phase}".replace(".", "-")
    with transacao(con):
        for b in blocked_by:
            _fase(con, b)
            if b == id or _alcanca(con, id, b):
                raise ErroBifrost(f"cycle: '{b}' already depends on '{id}'", codigo="PHASE_CYCLE")
        con.execute(
            """INSERT INTO phases (id, plan, phase, slug, title, instructions, plan_path, priority,
                                   critical, lane, touches, branch, base_branch)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET plan=excluded.plan, phase=excluded.phase,
                 slug=excluded.slug, title=excluded.title, instructions=excluded.instructions,
                 plan_path=excluded.plan_path, priority=excluded.priority,
                 critical=excluded.critical, lane=excluded.lane, touches=excluded.touches,
                 branch=excluded.branch, base_branch=excluded.base_branch""",
            (id, plan, phase, slug, title, instructions, plan_path, priority, int(critical), lane,
             json.dumps(sorted(touches)), branch, base_branch),
        )  # fmt: skip
        con.execute("DELETE FROM edges WHERE to_id=? AND relation='blocks'", (id,))
        con.executemany(
            "INSERT INTO edges (from_id, to_id, relation) VALUES (?,?, 'blocks')",
            [(b, id) for b in blocked_by],
        )


def _ultimo_review(con: sqlite3.Connection, fase_id: str) -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM reviews WHERE phase_id=? ORDER BY id DESC LIMIT 1", (fase_id,)
    ).fetchone()


def status_da_fase(con: sqlite3.Connection, fase_id: str, agora: float | None = None) -> str:
    """OPEN, IN_PROGRESS, IN_REVIEW, CHANGES_REQUESTED, APPROVED (approved, waiting for the owner's
    merge; holds the lane and the files), BLOCKED, ABANDONED (expired claim), MERGED or DROPPED
    (taken out of the plan for good by `abandonar`; checked after MERGED and before the reviews).
    Derived, never stored: there is no duplicated state between `phases` and `reviews`."""
    agora = _agora(agora)
    f = _fase(con, fase_id)
    if f["merged_sha"]:
        return "MERGED"
    if f["dropped_at"] is not None:
        return "DROPPED"
    r = _ultimo_review(con, fase_id)
    if r is not None:
        if r["verdict"] == "changes_requested":
            return "CHANGES_REQUESTED"
        if r["verdict"] == "blocked":
            return "BLOCKED"
        if r["verdict"] == "approved":
            return "APPROVED"
        if r["verdict"] is None:
            return "IN_REVIEW"
    if not f["started"]:
        return "OPEN"
    return "IN_PROGRESS" if (f["lease_until"] or 0) >= agora else "ABANDONED"


def _fases(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM phases ORDER BY priority, id").fetchall()


def _bloqueadores_pendentes(con: sqlite3.Connection, fase_id: str, agora: float) -> list[str]:
    ids = [
        r["from_id"]
        for r in con.execute(
            "SELECT from_id FROM edges WHERE to_id=? AND relation='blocks'", (fase_id,)
        ).fetchall()
    ]
    return [i for i in ids if status_da_fase(con, i, agora) not in ("MERGED", "DROPPED")]


def bloqueios(con: sqlite3.Connection, fase_id: str, agora: float | None = None) -> list[str]:
    """Ids of the phase's dependencies that are not merged yet."""
    return _bloqueadores_pendentes(con, fase_id, _agora(agora))


def _conflito(con: sqlite3.Connection, fase: sqlite3.Row, agora: float) -> str | None:
    """Lane or files already in use by an active phase (units in a lane do not run together)."""
    meus = json.loads(fase["touches"])
    for outra in _fases(con):
        if (
            outra["id"] == fase["id"]
            or status_da_fase(con, outra["id"], agora) not in STATUS_ATIVOS
        ):
            continue
        if fase["lane"] and fase["lane"] == outra["lane"]:
            return f"lane {fase['lane']} occupied by {outra['id']}"
        if _sobrepoe(meus, json.loads(outra["touches"])):
            return f"files contested with {outra['id']}"
    return None


def _ativas(con: sqlite3.Connection, agora: float) -> list[str]:
    return [f["id"] for f in _fases(con) if status_da_fase(con, f["id"], agora) in STATUS_ATIVOS]


def _cfg(config: Config | None) -> Config:
    """The repository configuration; without it, the generic defaults."""
    return config or Config()


def _motivo_inelegivel(
    con: sqlite3.Connection, fase: sqlite3.Row, agora: float, limite: int
) -> str | None:
    pend = _bloqueadores_pendentes(con, fase["id"], agora)
    if pend:
        return "waits for " + ", ".join(pend)
    if (c := _conflito(con, fase, agora)) is not None:
        return c
    if len(_ativas(con, agora)) >= limite:
        return f"limit of {limite} agents in parallel"
    return None


def _renovar(con: sqlite3.Connection, agent: str, agora: float) -> None:
    """Every call from the agent renews the claim on its phases that are still standing."""
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1 AND merged_sha IS NULL"
        " AND lease_until>=?",
        (agora + LEASE_FASE_S, agent, agora),
    )


def _limitar_candidatas(
    candidatas: list[dict[str, Any]], lanes: dict[str, str | None], vagas: int
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Of the phases that can start, only one per lane (those in the same lane do not run together)
    and at most the free agent slots. The rest become `aguardando`, with the reason."""
    fila: list[dict[str, Any]] = []
    adiadas: list[dict[str, str]] = []
    raias: dict[str, str] = {}
    for c in candidatas:
        raia = lanes[c["fase"]]
        if raia and raia in raias:
            adiadas.append({"fase": c["fase"], "motivo": f"same lane {raia} as {raias[raia]}"})
        elif len(fila) >= vagas:
            adiadas.append(
                {"fase": c["fase"], "motivo": f"no slot: room for {vagas} more agent(s)"}
            )
        else:
            fila.append(c)
            if raia:
                raias[raia] = c["fase"]
    return fila, adiadas


def ready_work(
    con: sqlite3.Connection,
    agent: str,
    agora: float | None = None,
    *,
    renovar: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """The agent's queue: P1 fix what the reviewer sent back; P2 start an unblocked phase (all
    dependencies MERGED, no lane or file contention). P2 brings at most one phase per lane and only
    the slots that still fit under the limit of parallel agents. `renovar=False` only reads (whoever
    waits from outside must not keep another agent's phases alive)."""
    agora = _agora(agora)
    limite = _cfg(config).limite_agentes
    if renovar:
        _renovar(con, agent, agora)
    p1: list[dict[str, Any]] = []
    candidatas: list[dict[str, Any]] = []
    lanes: dict[str, str | None] = {}
    aguardando: list[dict[str, str]] = []
    for f in _fases(con):
        st = status_da_fase(con, f["id"], agora)
        if st == "CHANGES_REQUESTED" and f["claimed_by"] == agent:
            r = _ultimo_review(con, f["id"])
            n = len(json.loads(r["findings"] or "[]")) if r else 0
            p1.append({"prioridade": 1, "acao": "corrigir", "fase": f["id"], "achados": n})
        elif st in ("OPEN", "ABANDONED"):
            motivo = _motivo_inelegivel(con, f, agora, limite)
            if motivo is not None:
                aguardando.append({"fase": f["id"], "motivo": motivo})
                continue
            acao = "assumir" if st == "ABANDONED" else "iniciar"
            candidatas.append(
                {"prioridade": 2, "acao": acao, "fase": f["id"], "titulo": f["title"]}
            )
            lanes[f["id"]] = f["lane"]
    vagas = max(limite - len(_ativas(con, agora)), 0)
    p2, adiadas = _limitar_candidatas(candidatas, lanes, vagas)
    todas = _fases(con)
    mescladas = sum(1 for f in todas if f["merged_sha"])
    return {
        "agent": agent,
        "fila": p1 + p2,
        "aguardando": (aguardando + adiadas)[:10],
        "ativas": _ativas(con, agora),
        "mescladas": f"{mescladas}/{len(todas)}",
    }


def _nome_worktree(branch: str) -> str:
    return branch.replace("/", "-")


def start_phase(  # noqa: PLR0913
    con: sqlite3.Connection,
    repo: Path,
    agent: str,
    fase_id: str,
    *,
    agora: float | None = None,
    fetch: bool = True,
    config: Config | None = None,
) -> dict[str, Any]:
    """Claims the phase and creates the worktree `<repo>/.claude/worktrees/<branch>` from its base
    (not from the repository's default branch). Returns the agent's isolation variables."""
    agora = _agora(agora)
    limite = _cfg(config).limite_agentes
    with transacao(con):
        f = _fase(con, fase_id)
        st = status_da_fase(con, fase_id, agora)
        if st not in ("OPEN", "ABANDONED"):
            raise ErroBifrost(
                f"phase '{fase_id}' is {st}; only OPEN or ABANDONED can be started",
                codigo="PHASE_STATUS_INVALID",
            )
        motivo = _motivo_inelegivel(con, f, agora, limite)
        if motivo is not None:
            codigo = "AGENT_LIMIT" if motivo.startswith("limit of ") else "PHASE_BLOCKED"
            raise ErroBifrost(f"phase '{fase_id}' is not unblocked: {motivo}", codigo=codigo)
        anterior = (f["started"], f["claimed_by"], f["lease_until"], f["worktree"])
        con.execute(
            "UPDATE phases SET started=1, claimed_by=?, lease_until=? WHERE id=?",
            (agent, agora + LEASE_FASE_S, fase_id),
        )
    try:
        destino, reaproveitado, aviso = _preparar_worktree(repo, f, fetch)
    except BaseException:
        # git failed after the claim was stored: put the phase back as it was, so the lane and the
        # agent slot are not stuck until the claim expires
        con.execute(
            "UPDATE phases SET started=?, claimed_by=?, lease_until=?, worktree=?"
            " WHERE id=? AND claimed_by=?",
            (*anterior, fase_id, agent),
        )
        raise
    con.execute("UPDATE phases SET worktree=? WHERE id=?", (str(destino), fase_id))
    _evento(con, "phase_started", agent, fase_id, agora, branch=f["branch"])
    saida: dict[str, Any] = {
        "fase": fase_id,
        "branch": f["branch"],
        "base_branch": f["base_branch"],
        "worktree": str(destino),
        "reaproveitado": reaproveitado,
        "lane": f["lane"],
        "touches": json.loads(f["touches"]),
        "plan_path": f["plan_path"],
        "instructions": f["instructions"],
        "env": {"BIFROST_AGENT": agent, "S3_PREFIXO_CHAVES": f"dev-{agent}"},
    }
    if aviso:
        saida["aviso"] = aviso
    return saida


def _preparar_worktree(repo: Path, f: sqlite3.Row, fetch: bool) -> tuple[Path, bool, str | None]:
    """Creates (or reuses) the phase's worktree. A failing fetch does not stop the work, but becomes
    a warning: the branch is created from the base's local ref, which may be behind the remote."""
    aviso = None
    if fetch and (erro := _atualizar_base(repo, f["base_branch"])) is not None:
        aviso = (
            f"fetch of origin/{f['base_branch']} failed ({erro}); the branch uses the local ref, "
            "which may be out of date"
        )
    destino = repo / ".claude" / "worktrees" / _nome_worktree(f["branch"])
    reaproveitado = destino.exists()
    if not reaproveitado:
        ref = _ref_base(repo, f["base_branch"])
        existe = _git(repo, "rev-parse", "--verify", "--quiet", f["branch"], check=False)
        if existe.returncode == 0:
            _git(repo, "worktree", "add", "-q", str(destino), f["branch"])
        else:
            _git(repo, "worktree", "add", "-q", str(destino), "-b", f["branch"], ref)
    return destino, reaproveitado, aviso


# ── review ───────────────────────────────────────────────────────────────────────────────────


def _fase_do_branch(con: sqlite3.Connection, branch: str) -> sqlite3.Row:
    f = con.execute("SELECT * FROM phases WHERE branch=?", (branch,)).fetchone()
    if f is None:
        raise ErroBifrost(
            f"branch '{branch}' does not belong to any registered phase",
            codigo="BRANCH_WITHOUT_PHASE",
        )
    return f


def _checar_escopo(f: sqlite3.Row, arquivos: list[str], cfg: Config) -> None:
    """Refuses empty `touches` (unless `touches_vazio = "livre"`) and files outside `touches`."""
    escopo = json.loads(f["touches"])
    if not escopo and arquivos and cfg.touches_vazio == "recusar":
        raise ErroBifrost(
            f"phase '{f['id']}' does not declare `touches` and the review has changed files: "
            "with no declared scope, any change would pass. Declare `toca` in the phase's ficha "
            'or, in the repo\'s .bifrost/config.toml, set touches_vazio = "livre" to allow it',
            codigo="TOUCHES_EMPTY",
        )
    fora = [a for a in arquivos if escopo and not any(casa(a, p) for p in escopo)]
    if fora:
        raise ErroBifrost(
            "files outside the phase's scope (touches): " + ", ".join(fora),
            codigo="SCOPE_VIOLATION",
        )


def _rodar_gate(cwd: Path, arquivos: list[str], gate: ReviewGate) -> None:
    """Runs `[review_gate]` over the changed files with the configured extensions that still exist
    and live under `gate.cwd`. Refuses listing each failed command and the tail of its output."""
    base = (cwd / gate.cwd).resolve()
    alvos: list[str] = []
    for a in arquivos:
        p = (cwd / a).resolve()
        if p.suffix in gate.extensoes and p.is_file() and p.is_relative_to(base):
            alvos.append(p.relative_to(base).as_posix())
    if not alvos:
        return
    falhas: list[str] = []
    for modelo in gate.comandos:
        partes = shlex.split(modelo)
        cmd = [x for p in partes for x in (alvos if p == "{arquivos}" else [p])]
        mostrado = " ".join(shlex.quote(x) for x in cmd)
        try:
            r = subprocess.run(
                cmd, cwd=base, capture_output=True, text=True, timeout=gate.timeout_s, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            falhas.append(f"$ {mostrado}\n{type(e).__name__}: {e}")
            continue
        if r.returncode != 0:
            saida = "\n".join((r.stdout + r.stderr).strip().splitlines()[-40:])
            falhas.append(
                f"$ {mostrado}  (exit {r.returncode}, cwd {gate.cwd.as_posix()})\n{saida}"
            )
    if falhas:
        raise ErroBifrost(
            "review_gate failed on the files changed by the phase; fix and commit before asking "
            "for review:\n" + "\n\n".join(falhas),
            codigo="REVIEW_GATE_FAILED",
        )


def _gravar_pedido(
    con: sqlite3.Connection, f: sqlite3.Row, agent: str, dados: tuple[Any, ...], agora: float
) -> int:
    """Inside the transaction: keeps 1 open review per phase and returns its id."""
    abertos = con.execute(
        "SELECT id, status, claimed_by, claim_until FROM reviews"
        " WHERE phase_id=? AND verdict IS NULL ORDER BY created_at, id",
        (f["id"],),
    ).fetchall()
    # never 2 open reviews in a phase: one being reviewed refuses the new request (safe: the
    # reviewer's work is not thrown away); otherwise the newest is replaced in place and any
    # extra (legacy data) is closed as SUPERSEDED
    for o in abertos:
        if o["status"] == "CLAIMED" and (o["claim_until"] or 0) >= agora:
            raise ErroBifrost(
                f"review {o['id']} is being reviewed by {o['claimed_by']}; "
                "wait for the verdict (or for the reviewer's claim to expire) before asking "
                "again",
                codigo="REVIEW_IN_PROGRESS",
            )
    pend = abertos[-1] if abertos else None
    _superseder(con, [o["id"] for o in abertos[:-1]])
    # asking again proves the author read the earlier verdicts of this phase: they leave the inbox
    con.execute(
        "UPDATE reviews SET acked=1 WHERE phase_id=? AND implemented_by=?"
        " AND verdict IS NOT NULL AND acked=0",
        (f["id"], agent),
    )
    if pend is not None:
        con.execute(
            """UPDATE reviews SET head_sha=?, summary=?, tests=?, changed_files=?, commits=?,
               stat=?, criticality=?, status='PENDING', claimed_by=NULL, claim_until=NULL
               WHERE id=?""",
            (*dados, pend["id"]),
        )
        review_id = pend["id"]
    else:
        review_id = con.execute(
            """INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,
               changed_files, commits, stat, criticality, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (f["id"], agent, *dados, agora),
        ).lastrowid
    return int(review_id or 0)


def request_review(  # noqa: PLR0913
    con: sqlite3.Connection,
    cwd: Path,
    agent: str,
    summary: str,
    tests: str,
    *,
    agora: float | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Opens (or replaces, in the same round) the review of the current branch's phase. Refuses:
    dirty tree, zero commits over the base, protected or integration branch, files outside
    `touches`."""
    agora = _agora(agora)
    cfg = _cfg(config)
    if not summary.strip() or not tests.strip():
        raise ErroBifrost(
            "summary and tests are required (tests: commands run and their result)",
            codigo="REVIEW_DATA_REQUIRED",
        )
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    bases = {r["base_branch"] for r in _fases(con)}
    if branch in cfg.branches_protegidas or branch in bases:
        raise ErroBifrost(
            f"'{branch}' is a protected or integration branch; "
            "ask for a review of the phase's branch",
            codigo="BRANCH_PROTECTED",
        )
    f = _fase_do_branch(con, branch)
    if f["dropped_at"] is not None and not f["merged_sha"]:
        raise ErroBifrost(
            f"phase '{f['id']}' was dropped from the plan; it takes no more reviews",
            codigo="PHASE_DROPPED",
        )
    if f["claimed_by"] != agent:
        raise ErroBifrost(
            f"phase '{f['id']}' is reserved for {f['claimed_by']}, not for {agent}",
            codigo="PHASE_RESERVED_BY_OTHER_AGENT",
        )
    devolvidas = con.execute(
        "SELECT COUNT(*) FROM reviews WHERE phase_id=? AND verdict='changes_requested'", (f["id"],)
    ).fetchone()[0]
    if devolvidas >= cfg.max_rodadas + f["extra_rounds"]:
        teto = cfg.max_rodadas + f["extra_rounds"]
        raise ErroBifrost(
            f"limit of {teto} returns reached in '{f['id']}': stop and "
            f"report to the owner; they can allow one more with `bifrost liberar-rodada {f['id']}`",
            codigo="RETURN_LIMIT_REACHED",
        )
    sujo = _git(cwd, "status", "--porcelain").stdout.strip()
    if sujo:
        raise ErroBifrost(
            "there are uncommitted files; commit to the branch before the review:\n" + sujo
        )
    ref = _ref_base(cwd, f["base_branch"])
    commits = int(_git(cwd, "rev-list", "--count", f"{ref}..HEAD").stdout.strip())
    if commits == 0:
        raise ErroBifrost(f"0 commits in {ref}..HEAD: nothing to review")
    saida = _git(cwd, "diff", "--no-renames", "--name-only", "-z", f"{ref}...HEAD").stdout
    arquivos = [
        a for a in saida.split("\0") if a
    ]  # -z: no quoting and no splitting on spaces/accents
    _checar_escopo(f, arquivos, cfg)
    if cfg.review_gate is not None:
        _rodar_gate(cwd, arquivos, cfg.review_gate)
    critica = f["critical"] or any(cfg.e_critico(a) for a in arquivos)
    stat = _git(cwd, "diff", "--shortstat", f"{ref}...HEAD").stdout.strip()
    head = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    dados = (head, summary.strip(), tests.strip(), json.dumps(arquivos), commits, stat,
             "critica" if critica else "normal")  # fmt: skip
    with transacao(con):
        review_id = _gravar_pedido(con, f, agent, dados, agora)
        _renovar(con, agent, agora)
        _evento(con, "review_requested", agent, f["id"], agora, review=review_id, commits=commits)
    return {"review": review_id, "fase": f["id"], "head_sha": head, "commits": commits,
            "arquivos": arquivos, "criticidade": dados[-1]}  # fmt: skip


def list_pending(con: sqlite3.Connection, agora: float | None = None) -> list[dict[str, Any]]:
    """Reviews waiting for a reviewer (PENDING, or claimed with an expired claim). Summary only."""
    agora = _agora(agora)
    linhas = con.execute(
        """SELECT r.*, p.title, p.branch, p.base_branch FROM reviews r
           JOIN phases p ON p.id = r.phase_id
           WHERE r.verdict IS NULL AND (r.status='PENDING' OR r.claim_until < ?)
           ORDER BY r.id""",
        (agora,),
    ).fetchall()
    return [
        {"review": r["id"], "fase": r["phase_id"], "titulo": r["title"],
         "implementado_por": r["implemented_by"], "branch": r["branch"],
         "base_branch": r["base_branch"], "head_sha": r["head_sha"], "summary": r["summary"],
         "tests": r["tests"], "arquivos": json.loads(r["changed_files"]), "stat": r["stat"],
         "criticidade": r["criticality"]}
        for r in linhas
    ]  # fmt: skip


def claim_review(
    con: sqlite3.Connection, agent: str, review_id: int, agora: float | None = None
) -> None:
    """Claims the review atomically; refuses when the reviewer is the author."""
    agora = _agora(agora)
    with transacao(con):
        r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if r is None:
            raise ErroBifrost(f"review {review_id} does not exist", codigo="REVIEW_NOT_FOUND")
        if r["implemented_by"] == agent:
            raise ErroBifrost(
                "the reviewer cannot be the phase's author", codigo="REVIEWER_IS_AUTHOR"
            )
        livre = r["verdict"] is None and (
            r["status"] == "PENDING" or (r["claim_until"] or 0) < agora
        )
        if not livre:
            raise ErroBifrost(
                f"review {review_id} is not available (already claimed or decided)",
                codigo="REVIEW_UNAVAILABLE",
            )
        con.execute(
            "UPDATE reviews SET status='CLAIMED', claimed_by=?, claim_until=? WHERE id=?",
            (agent, agora + CLAIM_REVIEW_S, review_id),
        )
        _evento(con, "review_claimed", agent, r["phase_id"], agora, review=review_id)


def _validar_achados(findings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not findings:
        raise ErroBifrost(
            "changes_requested requires non-empty `findings`", codigo="FINDINGS_REQUIRED"
        )
    return _checar_achados(findings)


def _checar_achados(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for i, a in enumerate(findings):
        faltam = {"file", "line", "problem", "expected"} - set(a)
        if faltam:
            raise ErroBifrost(
                f"finding {i} is missing: {', '.join(sorted(faltam))}", codigo="FINDING_INCOMPLETE"
            )
        sev = a.get("severity")
        if sev is not None and sev not in SEVERIDADES:
            raise ErroBifrost(
                f"finding {i}: invalid severity '{sev}'; use {sorted(SEVERIDADES)}",
                codigo="SEVERITY_INVALID",
            )
    return findings


def severidade_do_achado(a: dict[str, Any]) -> str:
    """The `severity` field; without it, the `BLOQUEANTE:`/`IMPORTANTE:`/`MENOR:` problem prefix."""
    if a.get("severity") in SEVERIDADES:
        return str(a["severity"])
    prefixo = str(a.get("problem", "")).split(":", 1)[0].strip().upper()
    return prefixo if prefixo in SEVERIDADES else "IMPORTANTE"


def _atualizar_base(repo: Path, base_branch: str) -> str | None:
    """`git fetch` of the base. Returns the error message, or None on success."""
    r = _git(repo, "fetch", "-q", "origin", base_branch, check=False)
    return (
        None if r.returncode == 0 else (r.stderr or r.stdout).strip() or "failure with no message"
    )


def _verificar_merge(repo: Path, base_branch: str, head_sha: str, fetch: bool) -> None:
    """Fail closed: if the fetch was requested and failed, do not confirm the merge against a local
    ref that may be stale. Whoever wants the local ref asks for `fetch=False` on purpose."""
    if fetch and (erro := _atualizar_base(repo, base_branch)) is not None:
        raise ErroBifrost(
            f"could not update origin/{base_branch} ({erro}); the merge cannot be "
            "verified against a possibly stale local ref",
            codigo="MERGE_NOT_VERIFIED",
        )
    ref = _ref_base(repo, base_branch)
    if _git(repo, "merge-base", "--is-ancestor", head_sha, ref, check=False).returncode != 0:
        raise ErroBifrost(
            f"{head_sha[:8]} is not an ancestor of {ref}: the merge was not verified",
            codigo="MERGE_NOT_VERIFIED",
        )


def _checar_veredito(  # noqa: PLR0913
    r: sqlite3.Row,
    f: sqlite3.Row,
    repo: Path,
    verdict: str,
    notes: str,
    findings: list[dict[str, Any]] | None,
    user_ok: bool,
    fetch: bool,
) -> list[dict[str, Any]]:
    """Requirements of each verdict; returns the findings to store (empty if there are none)."""
    if verdict == "changes_requested":
        return _validar_achados(findings)
    if verdict == "approved":
        achados = _checar_achados(findings or [])
        graves = [a for a in achados if severidade_do_achado(a) in GRAVES]
        if graves:
            raise ErroBifrost(
                f"approved refused: {len(graves)} open BLOQUEANTE/IMPORTANTE finding(s); "
                "use changes_requested or lower the severity",
                codigo="APPROVED_WITH_SEVERE_FINDING",
            )
        return achados
    if verdict == "blocked" and not notes.strip():
        raise ErroBifrost(
            "blocked requires `notes` with the reason", codigo="BLOCKED_WITHOUT_NOTES"
        )
    if verdict == "merged":
        if r["criticality"] == "critica" and not user_ok:
            raise ErroBifrost(
                "critical phase: the merge requires user_ok=true (the user's go-ahead)",
                codigo="CRITICAL_PHASE_WITHOUT_USER_OK",
            )
        _verificar_merge(repo, f["base_branch"], r["head_sha"], fetch)
    return []


def submit_review(  # noqa: PLR0913
    con: sqlite3.Connection,
    repo: Path,
    agent: str,
    review_id: int,
    verdict: str,
    *,
    notes: str = "",
    findings: list[dict[str, Any]] | None = None,
    user_ok: bool = False,
    fetch: bool = True,
    agora: float | None = None,
) -> dict[str, Any]:
    """Stores the verdict. `approved` tells the author the review passed and that only the owner's
    merge is missing (the phase holds the lane until then); after the merge the same reviewer
    stores `merged`. `merged` only holds if the phase's head is already an ancestor of ITS BASE
    branch (not of another integration branch), and a critical phase requires `user_ok`.
    `changes_requested` requires structured findings (file, line, problem, expected); `blocked`
    requires notes.

    git is checked outside the transaction, but the write only happens if the review is still
    exactly as it was validated: claimed by this reviewer, with the claim still valid and the same
    head_sha. If it changed (new request, another reviewer, expired claim), nothing is written."""
    agora = _agora(agora)
    if verdict not in VEREDITOS:
        raise ErroBifrost(
            f"invalid verdict '{verdict}'; use {sorted(VEREDITOS)}", codigo="VERDICT_INVALID"
        )
    r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise ErroBifrost(f"review {review_id} does not exist", codigo="REVIEW_NOT_FOUND")
    # approved -> merged: the same reviewer closes the cycle after the owner's merge (expired claim)
    # the same goes for changes_requested when another path fixed it and merged without a new
    # request: git (ancestor of BASE) and the critical phases' `user_ok` are still checked in
    # _checar_veredito
    promove = (
        verdict == "merged"
        and r["verdict"] in ("approved", "changes_requested")
        and r["claimed_by"] == agent
    )
    if not promove and (
        r["status"] != "CLAIMED" or r["claimed_by"] != agent or r["verdict"] is not None
    ):
        raise ErroBifrost(
            f"review {review_id} is not claimed by {agent}", codigo="REVIEW_NOT_CLAIMED"
        )
    if not promove and (r["claim_until"] or 0) < agora:
        raise ErroBifrost(
            f"the claim on review {review_id} expired; claim it again to decide",
            codigo="CLAIM_EXPIRED",
        )
    f = _fase(con, r["phase_id"])
    achados = _checar_veredito(r, f, repo, verdict, notes, findings, user_ok, fetch)
    with transacao(con):
        condicao = (
            "verdict IN ('approved','changes_requested')"
            if promove
            else "status='CLAIMED' AND verdict IS NULL AND claim_until>=?"
        )
        args = (verdict, notes, json.dumps(achados), review_id, agent, r["head_sha"])
        gravados = con.execute(
            f"""UPDATE reviews SET verdict=?, notes=?, findings=?, status='DONE', acked=0
                WHERE id=? AND claimed_by=? AND head_sha=? AND {condicao}""",
            args if promove else (*args, agora),
        ).rowcount
        if gravados == 0:
            raise ErroBifrost(
                f"review {review_id} changed since it was validated (new request, another reviewer "
                "or expired claim); nothing was stored. Re-read with list_pending and claim again",
                codigo="REVIEW_CHANGED",
            )
        if verdict == "merged":
            con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (r["head_sha"], f["id"]))
        _evento(con, "review_decided", agent, f["id"], agora, review=review_id, verdict=verdict)
    return {"review": review_id, "fase": f["id"], "veredito": verdict}


def inbox(
    con: sqlite3.Connection, agent: str, agora: float | None = None, *, renovar: bool = True
) -> list[dict[str, Any]]:
    """Verdicts not yet read. Reading does not remove them: only `ack` does (the message does not
    vanish if the session drops midway). `renovar=False` reads without touching the agent's claim
    (whoever waits from outside, like `bifrost wait`, must not keep another agent's phases
    alive)."""
    if renovar:
        _renovar(con, agent, _agora(agora))
    linhas = con.execute(
        "SELECT * FROM reviews WHERE implemented_by=? AND verdict IS NOT NULL AND acked=0"
        " ORDER BY id",
        (agent,),
    ).fetchall()
    return [
        {"review": r["id"], "fase": r["phase_id"], "veredito": r["verdict"], "notes": r["notes"],
         "findings": json.loads(r["findings"] or "[]")}
        for r in linhas
    ]  # fmt: skip


def ack(con: sqlite3.Connection, agent: str, review_id: int) -> None:
    n = con.execute(
        "UPDATE reviews SET acked=1 WHERE id=? AND implemented_by=? AND verdict IS NOT NULL",
        (review_id, agent),
    ).rowcount
    if n == 0:
        raise ErroBifrost(
            f"there is no verdict on review {review_id} for {agent} to acknowledge",
            codigo="NO_VERDICT_TO_ACK",
        )


def status(con: sqlite3.Connection, agora: float | None = None) -> dict[str, Any]:
    """Overview for the user (`bifrost status`)."""
    agora = _agora(agora)
    fases = [
        {"id": f["id"], "status": status_da_fase(con, f["id"], agora), "lane": f["lane"],
         "agente": f["claimed_by"], "branch": f["branch"]}
        for f in _fases(con)
    ]  # fmt: skip
    vivas = [f for f in fases if f["status"] != "DROPPED"]  # dropped phases leave the total
    return {
        "mescladas": f"{sum(1 for f in vivas if f['status'] == 'MERGED')}/{len(vivas)}",
        "fases": fases,
    }


def ficha_da_fase(
    con: sqlite3.Connection, fase_id: str, agora: float | None = None
) -> dict[str, Any]:
    """A phase's card (pure read): what was registered, the derived status and the dependencies
    still open. A phase that does not exist is refused like in any other operation."""
    agora = _agora(agora)
    f = _fase(con, fase_id)
    return {
        "id": f["id"], "plan": f["plan"], "phase": f["phase"], "title": f["title"],
        "instructions": f["instructions"], "branch": f["branch"], "base_branch": f["base_branch"],
        "lane": f["lane"], "touches": json.loads(f["touches"]), "priority": f["priority"],
        "critical": bool(f["critical"]), "agente": f["claimed_by"],
        "status": status_da_fase(con, fase_id, agora),
        "bloqueada_por": _bloqueadores_pendentes(con, fase_id, agora),
    }  # fmt: skip


def liberar_rodada(
    con: sqlite3.Connection, fase_id: str, n: int = 1, *, config: Config | None = None
) -> dict[str, Any]:
    """The owner allows `n` more returns on the phase (it went over the `max_rodadas` limit)."""
    _fase(con, fase_id)
    con.execute("UPDATE phases SET extra_rounds = extra_rounds + ? WHERE id=?", (n, fase_id))
    f = _fase(con, fase_id)
    return {"fase": fase_id, "teto": _cfg(config).max_rodadas + f["extra_rounds"]}


def abandonar(
    con: sqlite3.Connection, fase_id: str, motivo: str, agora: float | None = None
) -> dict[str, Any]:
    """Takes the phase out of the plan for good (status DROPPED): no review and no merge needed.
    Allowed from OPEN, ABANDONED (expired claim), CHANGES_REQUESTED and BLOCKED. Refused if the
    phase is merged or already dropped, if someone is working on it (IN_PROGRESS, IN_REVIEW,
    APPROVED) or if a live phase still depends on it: the owner removes that dependency first."""
    agora = _agora(agora)
    texto = motivo.strip()
    if not texto:
        raise ErroBifrost(
            "abandon needs a reason: say why the phase leaves the plan",
            codigo="DROP_REASON_REQUIRED",
        )
    with transacao(con):
        f = _fase(con, fase_id)
        if f["merged_sha"]:
            raise ErroBifrost(
                f"phase '{fase_id}' is already merged: it cannot be dropped",
                codigo="PHASE_ALREADY_MERGED",
            )
        st = status_da_fase(con, fase_id, agora)
        if st == "DROPPED":
            raise ErroBifrost(
                f"phase '{fase_id}' is already DROPPED", codigo="PHASE_ALREADY_DROPPED"
            )
        if st in ("IN_PROGRESS", "IN_REVIEW", "APPROVED"):
            raise ErroBifrost(
                f"phase '{fase_id}' is {st}: someone is working on it or the owner has not "
                "decided yet; drop it only after its review is decided and it is sent back",
                codigo="PHASE_IN_USE",
            )
        dependentes = [
            r["to_id"]
            for r in con.execute(
                "SELECT to_id FROM edges WHERE from_id=? AND relation='blocks' ORDER BY to_id",
                (fase_id,),
            ).fetchall()
            if status_da_fase(con, r["to_id"], agora) not in ("MERGED", "DROPPED")
        ]
        if dependentes:
            raise ErroBifrost(
                f"phase '{fase_id}' is a dependency of {', '.join(dependentes)} (not merged nor "
                "dropped): remove that dependency from the plan first",
                codigo="PHASE_HAS_DEPENDENTS",
            )
        con.execute(
            "UPDATE phases SET dropped_at=?, dropped_reason=? WHERE id=?", (agora, texto, fase_id)
        )
    return {"fase": fase_id, "status": "DROPPED", "motivo": texto}


def stats(con: sqlite3.Connection) -> dict[str, Any]:
    """Numbers per agent (who implemented): phases, reviews, returns, findings by severity."""
    agentes: dict[str, dict[str, Any]] = {}
    for r in con.execute("SELECT * FROM reviews ORDER BY id").fetchall():
        a = agentes.setdefault(
            r["implemented_by"],
            {"reviews": 0, "aprovados": 0, "devolvidos": 0, "bloqueados": 0, "fases": set(),
             "achados": {"BLOQUEANTE": 0, "IMPORTANTE": 0, "MENOR": 0}},
        )  # fmt: skip
        a["reviews"] += 1
        a["fases"].add(r["phase_id"])
        v = r["verdict"]
        a["aprovados"] += v in ("approved", "merged")
        a["devolvidos"] += v == "changes_requested"
        a["bloqueados"] += v == "blocked"
        if v == "changes_requested":
            for ach in json.loads(r["findings"] or "[]"):
                a["achados"][severidade_do_achado(ach)] += 1
    saida: dict[str, Any] = {}
    for nome, a in sorted(agentes.items()):
        fases = len(a.pop("fases"))
        mescladas = con.execute(
            "SELECT COUNT(DISTINCT p.id) FROM phases p JOIN reviews r ON r.phase_id=p.id"
            " WHERE r.implemented_by=? AND p.merged_sha IS NOT NULL",
            (nome,),
        ).fetchone()[0]
        por_fase = round(a["devolvidos"] / fases, 2) if fases else 0.0
        saida[nome] = {**a, "fases": fases, "mescladas": mescladas, "devolucoes_por_fase": por_fase}
    return saida


# ── administration: merge already done, export and seed ─────────────────────────────────────────


def mark_merged(
    con: sqlite3.Connection, repo: Path, fase_id: str, sha: str, *, fetch: bool = True
) -> None:
    """Marks the phase as merged (phases that entered the base before bifrost existed). The SHA only
    counts if it is an ancestor of the phase's base: the same test as `submit_review(merged)`."""
    f = _fase(con, fase_id)
    _verificar_merge(repo, f["base_branch"], sha, fetch)
    with transacao(con):
        con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, fase_id))


def exportar(con: sqlite3.Connection, agora: float | None = None) -> list[dict[str, Any]]:
    """One row per phase (JSON serializable) for human reading or a voluntary commit. Never read
    back: the database is the only source of truth."""
    agora = _agora(agora)
    saida: list[dict[str, Any]] = []
    for f in _fases(con):
        bloqueada_por = [
            r["from_id"]
            for r in con.execute(
                "SELECT from_id FROM edges WHERE to_id=? ORDER BY from_id", (f["id"],)
            ).fetchall()
        ]
        reviews = [
            {"review": r["id"], "head_sha": r["head_sha"], "autor": r["implemented_by"],
             "veredito": r["verdict"], "criticidade": r["criticality"]}
            for r in con.execute(
                "SELECT * FROM reviews WHERE phase_id=? ORDER BY id", (f["id"],)
            ).fetchall()
        ]  # fmt: skip
        saida.append(
            {"id": f["id"], "titulo": f["title"], "status": status_da_fase(con, f["id"], agora),
             "branch": f["branch"], "base_branch": f["base_branch"], "lane": f["lane"],
             "touches": json.loads(f["touches"]), "bloqueada_por": bloqueada_por,
             "agente": f["claimed_by"], "merged_sha": f["merged_sha"], "reviews": reviews}
        )  # fmt: skip
    return saida


_CAMPOS_SEED = frozenset(
    {"id", "plan", "phase", "slug", "title", "instructions", "base_branch", "branch", "plan_path",
     "priority", "critical", "lane", "touches", "blocked_by", "merged_sha"}
)  # fmt: skip


def semear(
    con: sqlite3.Connection, repo: Path, fases: list[dict[str, Any]], *, fetch: bool = True
) -> dict[str, Any]:
    """Registers a set of phases (in topological order, because the upsert requires the dependency
    to already exist) and marks as merged those carrying `merged_sha`, verifying in git.
    Idempotent."""
    por_id = {f["id"]: f for f in fases}
    for f in fases:
        extras = set(f) - _CAMPOS_SEED
        if extras:
            raise ErroBifrost(f"phase '{f['id']}' has unknown field: {', '.join(sorted(extras))}")
        for b in f.get("blocked_by", []):
            if b not in por_id:
                raise ErroBifrost(f"phase '{f['id']}' depends on '{b}', which is not in the seed")
    feitas: list[str] = []
    pendentes = list(fases)
    while pendentes:
        prontas = [f for f in pendentes if all(b in feitas for b in f.get("blocked_by", []))]
        if not prontas:
            raise ErroBifrost(
                "cycle among the seed phases: " + ", ".join(f["id"] for f in pendentes)
            )
        for f in prontas:
            dados = {k: v for k, v in f.items() if k not in ("merged_sha", "id")}
            upsert_phase(con, f["id"], **dados)
            feitas.append(f["id"])
        pendentes = [f for f in pendentes if f["id"] not in feitas]
    marcadas: list[str] = []
    for f in fases:
        if f.get("merged_sha"):
            mark_merged(con, repo, f["id"], f["merged_sha"], fetch=fetch)
            marcadas.append(f["id"])
    return {"fases": len(fases), "mescladas_verificadas": marcadas}


# ── presence and events ───────────────────────────────────────────────────────────────────────


def _evento(
    con: sqlite3.Connection,
    kind: str,
    agent: str | None = None,
    ref: str | None = None,
    agora: float | None = None,
    **dados: Any,
) -> None:
    """Records a fact for `bifrost watch` and for auditing. Never read back by the rules."""
    con.execute(
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (_agora(agora), kind, agent, ref, json.dumps(dados, ensure_ascii=False)),
    )


def eventos_desde(
    con: sqlite3.Connection, depois_de: int = 0, limite: int = 100
) -> list[dict[str, Any]]:
    linhas = con.execute(
        "SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (depois_de, limite)
    ).fetchall()
    return [
        {"id": r["id"], "ts": r["ts"], "kind": r["kind"], "agent": r["agent"], "ref": r["ref"],
         "data": json.loads(r["data"])}
        for r in linhas
    ]  # fmt: skip


def agent_connect(  # noqa: PLR0913
    con: sqlite3.Connection,
    agent: str,
    *,
    pid: int,
    cwd: str | None = None,
    client: str | None = None,
    agora: float | None = None,
) -> str:
    """Opens an agent session (the MCP server calls this on startup) and returns its id."""
    agora = _agora(agora)
    with transacao(con):
        return _inserir_sessao(con, agent, pid=pid, cwd=cwd, client=client, agora=agora)


def _inserir_sessao(  # noqa: PLR0913
    con: sqlite3.Connection,
    agent: str,
    *,
    pid: int,
    cwd: str | None,
    client: str | None,
    agora: float,
) -> str:
    """Inserts the session and its event. The caller must already hold the write lock."""
    sessao = uuid.uuid4().hex[:12]
    con.execute(
        "INSERT INTO agents (session, agent, pid, cwd, client, started_at, last_seen)"
        " VALUES (?,?,?,?,?,?,?)",
        (sessao, agent, pid, cwd, client, agora, agora),
    )
    _evento(con, "agent_connected", agent, sessao, agora, pid=pid, client=client)
    return sessao


_FAMILIA = re.compile(r"(?P<base>.+)-(?P<n>\d+)")


def familia_do_agente(valor: str) -> str | None:
    """`claude-1` -> `claude`: the family that gets numbered sessions. A value with no numeric
    suffix (`doctor`) is not a family: it is used exactly as it is."""
    casou = _FAMILIA.fullmatch(valor)
    return casou["base"] if casou else None


def _do_slot(agent: str, base: str) -> bool:
    """True when `agent` is `base-<digits>`, a number of this family."""
    return re.fullmatch(re.escape(base) + r"-\d+", agent) is not None


def agent_connect_slot(  # noqa: PLR0913
    con: sqlite3.Connection,
    base: str,
    *,
    pid: int,
    cwd: str | None = None,
    client: str | None = None,
    agora: float | None = None,
) -> tuple[str, str]:
    """Opens a session in the family `base` under the lowest free number (`base-1`, `base-2`...)
    and returns `(name, session id)`. Sessions of the family that were lost (no heartbeat, dead
    process) are closed first, so their number is free at once. The whole decision happens under
    the write lock: two concurrent connections never get the same name."""
    agora = _agora(agora)
    with transacao(con):
        ocupados: set[int] = set()
        for r in con.execute("SELECT * FROM agents WHERE ended_at IS NULL").fetchall():
            if not _do_slot(r["agent"], base):
                continue
            if _perdida(r, agora, SESSAO_VENCIDA_S, verificar_pid=True):
                _fechar_perdida(con, r, agora)
                continue
            ocupados.add(int(r["agent"].rsplit("-", 1)[1]))
        n = 1
        while n in ocupados:
            n += 1
        nome = f"{base}-{n}"
        sessao = _inserir_sessao(con, nome, pid=pid, cwd=cwd, client=client, agora=agora)
    return nome, sessao


def agent_heartbeat(con: sqlite3.Connection, sessao: str, agora: float | None = None) -> None:
    """Session heartbeat. While the agent's MCP server keeps beating, the phases it claimed stay
    its own: someone who spends more than 30 min implementing, without calling any tool, cannot be
    taken as gone. If the session drops, the heartbeats stop and the claim expires."""
    agora = _agora(agora)
    r = con.execute(
        "SELECT agent FROM agents WHERE session=? AND ended_at IS NULL", (sessao,)
    ).fetchone()
    if r is None:
        return
    con.execute("UPDATE agents SET last_seen=? WHERE session=?", (agora, sessao))
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1 AND merged_sha IS NULL",
        (agora + LEASE_FASE_S, r["agent"]),
    )


def agent_touch(con: sqlite3.Connection, agent: str, agora: float | None = None) -> None:
    """Every tool call also counts as a sign of life from the agent."""
    con.execute(
        "UPDATE agents SET last_seen=? WHERE agent=? AND ended_at IS NULL", (_agora(agora), agent)
    )


def agent_disconnect(con: sqlite3.Connection, sessao: str, agora: float | None = None) -> None:
    agora = _agora(agora)
    with transacao(con):
        r = con.execute(
            "SELECT agent FROM agents WHERE session=? AND ended_at IS NULL", (sessao,)
        ).fetchone()
        if r is None:
            return
        con.execute("UPDATE agents SET ended_at=? WHERE session=?", (agora, sessao))
        _evento(con, "agent_disconnected", r["agent"], sessao, agora)


def _pid_vivo(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _perdida(r: sqlite3.Row, agora: float, vencida_s: float, verificar_pid: bool) -> bool:
    """No heartbeat for `vencida_s`, or the process is gone."""
    return r["last_seen"] < agora - vencida_s or (verificar_pid and not _pid_vivo(r["pid"]))


def _fechar_perdida(con: sqlite3.Connection, r: sqlite3.Row, agora: float) -> None:
    """Closes a lost session as of its last sign of life. The caller must hold the write lock."""
    con.execute(
        "UPDATE agents SET ended_at=? WHERE session=? AND ended_at IS NULL",
        (r["last_seen"], r["session"]),
    )
    _evento(con, "agent_lost", r["agent"], r["session"], agora, pid=r["pid"])


def agents_online(
    con: sqlite3.Connection,
    agora: float | None = None,
    vencida_s: float = SESSAO_VENCIDA_S,
    verificar_pid: bool = True,
) -> list[dict[str, Any]]:
    """Agents connected right now. A session with no heartbeat for `vencida_s`, or whose process
    died, is closed right here and becomes the `agent_lost` event (the server went down without
    saying goodbye)."""
    agora = _agora(agora)
    online: list[dict[str, Any]] = []
    abertas = con.execute(
        "SELECT * FROM agents WHERE ended_at IS NULL ORDER BY started_at"
    ).fetchall()
    for r in abertas:
        if _perdida(r, agora, vencida_s, verificar_pid):
            with transacao(con):
                _fechar_perdida(con, r, agora)
            continue
        online.append(
            {"agent": r["agent"], "session": r["session"], "pid": r["pid"], "cwd": r["cwd"],
             "client": r["client"], "conectado_ha_s": int(agora - r["started_at"]),
             "ultimo_sinal_ha_s": int(agora - r["last_seen"])}
        )  # fmt: skip
    return online
