"""Núcleo do ponte: grafo de fases, reviews e travas de git, sem dependência do SDK MCP.

Tudo recebe a conexão SQLite e, quando precisa de git, o caminho do repositório alvo. O estado vive
fora do repositório (`caminho_estado`). `agora` (epoch, em segundos) é injetável para os testes.

Papéis: quem implementa pede review (`request_review`); outro agente o assume (`claim_review`) e
decide (`submit_review`). O ponte não chama LLM nenhum: é um banco mais regras determinísticas que
respondem "o que está destravado agora" (`ready_work`).
"""

import hashlib
import json
import os
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ponte.config import Config
from ponte.erros import ErroPonte
from ponte.globs import casa

LEASE_FASE_S = 30 * 60
CLAIM_REVIEW_S = 2 * 60 * 60
VEREDITOS = frozenset({"approved", "merged", "changes_requested", "blocked"})
SEVERIDADES = frozenset({"BLOQUEANTE", "IMPORTANTE", "MENOR"})
GRAVES = frozenset({"BLOQUEANTE", "IMPORTANTE"})
STATUS_ATIVOS = frozenset({"IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED"})
SESSAO_VENCIDA_S = 90  # sem batimento por tanto tempo, a sessão do agente é dada como perdida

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
    lease_until REAL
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
    """`<nome>-<hash>`: o hash vem do diretório git COMUM (o mesmo para o checkout principal e para
    todos os worktrees), então dois repositórios com o mesmo nome em pastas diferentes não dividem o
    banco, e um worktree usa o mesmo banco do repositório dele."""
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    comum = Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else repo
    comum = comum.resolve()
    nome = comum.parent.name if comum.name == ".git" else comum.name.removesuffix(".git")
    return f"{nome}-{hashlib.sha1(str(comum).encode()).hexdigest()[:8]}"


def caminho_estado(repo: Path) -> Path:
    """`~/.local/state/ponte/<nome>-<hash>/state.db`: fora da árvore, igual para todos os worktrees
    do repositório e sem versionar."""
    return Path.home() / ".local" / "state" / "ponte" / _identidade_repo(repo) / "state.db"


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
    """Colunas novas em bancos já existentes (o `CREATE TABLE IF NOT EXISTS` não as acrescenta)."""
    colunas = {r["name"] for r in con.execute("PRAGMA table_info(phases)")}
    if "extra_rounds" not in colunas:
        con.execute("ALTER TABLE phases ADD COLUMN extra_rounds INTEGER NOT NULL DEFAULT 0")


@contextmanager
def transacao(con: sqlite3.Connection) -> Generator[None]:
    """Transação que já trava a escrita (dois agentes não vencem a mesma disputa)."""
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
        raise ErroPonte(f"git {' '.join(args)} falhou: {(r.stderr or r.stdout).strip()}")
    return r


def _ref_base(cwd: Path, base_branch: str) -> str:
    for ref in (f"origin/{base_branch}", base_branch):
        if _git(cwd, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0:
            return ref
    raise ErroPonte(f"base '{base_branch}' não existe (nem origin/{base_branch}) neste repositório")


def _prefixo(padrao: str) -> str:
    cortes = [i for i, c in enumerate(padrao) if c in "*?["]
    return padrao[: cortes[0]] if cortes else padrao


def _sobrepoe(a: Iterable[str], b: Iterable[str]) -> bool:
    return any(
        _prefixo(x).startswith(_prefixo(y)) or _prefixo(y).startswith(_prefixo(x))
        for x in a
        for y in b
    )


# ── fases e arestas ──────────────────────────────────────────────────────────────────────────


def _fase(con: sqlite3.Connection, fase_id: str) -> sqlite3.Row:
    f = con.execute("SELECT * FROM phases WHERE id=?", (fase_id,)).fetchone()
    if f is None:
        raise ErroPonte(f"fase '{fase_id}' não existe", codigo="FASE_INEXISTENTE")
    return f


def _alcanca(con: sqlite3.Connection, origem: str, alvo: str) -> bool:
    """Existe caminho `origem -> ... -> alvo` pelas arestas (quem bloqueia -> quem é bloqueado)?"""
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
    """Cadastra ou atualiza uma fase e as suas dependências (`blocked_by`). O estado (iniciada,
    mesclada, reserva) nunca é tocado por um upsert. Ciclos são recusados."""
    blocked_by = list(blocked_by)
    branch = branch or f"feat/{plan}-{phase}".replace(".", "-")
    with transacao(con):
        for b in blocked_by:
            _fase(con, b)
            if b == id or _alcanca(con, id, b):
                raise ErroPonte(f"ciclo: '{b}' já depende de '{id}'", codigo="CICLO_DE_FASES")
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
    """OPEN, IN_PROGRESS, IN_REVIEW, CHANGES_REQUESTED, APPROVED (aprovada, esperando o merge do
    dono; segura a raia e os arquivos), BLOCKED, ABANDONED (reserva vencida) ou MERGED. Derivado,
    nunca gravado: não há estado duplicado entre `phases` e `reviews`."""
    agora = _agora(agora)
    f = _fase(con, fase_id)
    if f["merged_sha"]:
        return "MERGED"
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
    return [i for i in ids if status_da_fase(con, i, agora) != "MERGED"]


def bloqueios(con: sqlite3.Connection, fase_id: str, agora: float | None = None) -> list[str]:
    """Ids das dependências da fase que ainda não estão mescladas."""
    return _bloqueadores_pendentes(con, fase_id, _agora(agora))


def _conflito(con: sqlite3.Connection, fase: sqlite3.Row, agora: float) -> str | None:
    """Raia ou arquivos já em uso por uma fase ativa (as UT da mesma raia não rodam juntas)."""
    meus = json.loads(fase["touches"])
    for outra in _fases(con):
        if (
            outra["id"] == fase["id"]
            or status_da_fase(con, outra["id"], agora) not in STATUS_ATIVOS
        ):
            continue
        if fase["lane"] and fase["lane"] == outra["lane"]:
            return f"raia {fase['lane']} ocupada por {outra['id']}"
        if _sobrepoe(meus, json.loads(outra["touches"])):
            return f"arquivos em disputa com {outra['id']}"
    return None


def _ativas(con: sqlite3.Connection, agora: float) -> list[str]:
    return [f["id"] for f in _fases(con) if status_da_fase(con, f["id"], agora) in STATUS_ATIVOS]


def _cfg(config: Config | None) -> Config:
    """A configuração do repositório; sem ela, os padrões genéricos."""
    return config or Config()


def _motivo_inelegivel(
    con: sqlite3.Connection, fase: sqlite3.Row, agora: float, limite: int
) -> str | None:
    pend = _bloqueadores_pendentes(con, fase["id"], agora)
    if pend:
        return "aguarda " + ", ".join(pend)
    if (c := _conflito(con, fase, agora)) is not None:
        return c
    if len(_ativas(con, agora)) >= limite:
        return f"limite de {limite} agentes em paralelo"
    return None


def _renovar(con: sqlite3.Connection, agent: str, agora: float) -> None:
    """Cada chamada do agente renova a reserva das fases dele que ainda estão de pé."""
    con.execute(
        "UPDATE phases SET lease_until=? WHERE claimed_by=? AND started=1 AND merged_sha IS NULL"
        " AND lease_until>=?",
        (agora + LEASE_FASE_S, agent, agora),
    )


def _limitar_candidatas(
    candidatas: list[dict[str, Any]], lanes: dict[str, str | None], vagas: int
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Das fases que podem começar, só uma por raia (as da mesma raia não rodam juntas) e no máximo
    as vagas livres de agente. As demais viram `aguardando`, com o motivo."""
    fila: list[dict[str, Any]] = []
    adiadas: list[dict[str, str]] = []
    raias: dict[str, str] = {}
    for c in candidatas:
        raia = lanes[c["fase"]]
        if raia and raia in raias:
            adiadas.append({"fase": c["fase"], "motivo": f"mesma raia {raia} de {raias[raia]}"})
        elif len(fila) >= vagas:
            adiadas.append({"fase": c["fase"], "motivo": f"sem vaga: cabem mais {vagas} agente(s)"})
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
    """Fila do agente: P1 corrigir o que o revisor devolveu; P2 iniciar fase destravada (todas as
    dependências MERGED, sem disputa de raia ou de arquivos). A P2 traz no máximo uma fase por raia
    e só as vagas que ainda cabem no limite de agentes em paralelo. `renovar=False` só consulta
    (quem espera por fora não pode manter vivas as fases de outro agente)."""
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
    """Reserva a fase e cria o worktree `<repo>/.claude/worktrees/<branch>` a partir da base dela
    (não da branch padrão do repositório). Devolve as variáveis de isolamento do agente."""
    agora = _agora(agora)
    limite = _cfg(config).limite_agentes
    with transacao(con):
        f = _fase(con, fase_id)
        st = status_da_fase(con, fase_id, agora)
        if st not in ("OPEN", "ABANDONED"):
            raise ErroPonte(
                f"fase '{fase_id}' está {st}; só OPEN ou ABANDONED pode ser iniciada",
                codigo="FASE_STATUS_INVALIDO",
            )
        motivo = _motivo_inelegivel(con, f, agora, limite)
        if motivo is not None:
            codigo = "LIMITE_AGENTES" if motivo.startswith("limite de ") else "FASE_BLOQUEADA"
            raise ErroPonte(f"fase '{fase_id}' não está destravada: {motivo}", codigo=codigo)
        anterior = (f["started"], f["claimed_by"], f["lease_until"], f["worktree"])
        con.execute(
            "UPDATE phases SET started=1, claimed_by=?, lease_until=? WHERE id=?",
            (agent, agora + LEASE_FASE_S, fase_id),
        )
    try:
        destino, reaproveitado, aviso = _preparar_worktree(repo, f, fetch)
    except BaseException:
        # o git falhou depois de a reserva ser gravada: devolve a fase ao estado de antes, para a
        # raia e a vaga de agente não ficarem presas até a reserva expirar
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
        "env": {"PONTE_AGENT": agent, "S3_PREFIXO_CHAVES": f"dev-{agent}"},
    }
    if aviso:
        saida["aviso"] = aviso
    return saida


def _preparar_worktree(repo: Path, f: sqlite3.Row, fetch: bool) -> tuple[Path, bool, str | None]:
    """Cria (ou reaproveita) o worktree da fase. O fetch que falha não impede o trabalho, mas vira
    aviso: o branch nasce da referência local da base, que pode estar atrás do remoto."""
    aviso = None
    if fetch and (erro := _atualizar_base(repo, f["base_branch"])) is not None:
        aviso = (
            f"fetch de origin/{f['base_branch']} falhou ({erro}); o branch usa a referência local, "
            "que pode estar desatualizada"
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
        raise ErroPonte(
            f"o branch '{branch}' não é de nenhuma fase cadastrada", codigo="BRANCH_SEM_FASE"
        )
    return f


def _checar_escopo(f: sqlite3.Row, arquivos: list[str], cfg: Config) -> None:
    """Recusa `touches` vazio (salvo `touches_vazio = "livre"`) e arquivos fora do `touches`."""
    escopo = json.loads(f["touches"])
    if not escopo and arquivos and cfg.touches_vazio == "recusar":
        raise ErroPonte(
            f"a fase '{f['id']}' não declara `touches` e o review tem arquivos alterados: sem "
            "escopo declarado, qualquer mudança passaria. Declare `toca` na ficha da fase ou, no "
            '.ponte/config.toml do repo, use touches_vazio = "livre" para liberar',
            codigo="TOUCHES_VAZIO",
        )
    fora = [a for a in arquivos if escopo and not any(casa(a, p) for p in escopo)]
    if fora:
        raise ErroPonte(
            "arquivos fora do escopo (touches) da fase: " + ", ".join(fora), codigo="ESCOPO_VIOLADO"
        )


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
    """Abre (ou substitui, na mesma rodada) o review da fase do branch atual. Recusa: árvore suja,
    zero commits sobre a base, branch protegido ou de integração, arquivos fora do `touches`."""
    agora = _agora(agora)
    cfg = _cfg(config)
    if not summary.strip() or not tests.strip():
        raise ErroPonte(
            "summary e tests são obrigatórios (tests: comandos rodados e resultado)",
            codigo="REVIEW_DADOS_OBRIGATORIOS",
        )
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    bases = {r["base_branch"] for r in _fases(con)}
    if branch in cfg.branches_protegidas or branch in bases:
        raise ErroPonte(
            f"'{branch}' é branch protegido ou de integração; peça review do branch da fase",
            codigo="BRANCH_PROTEGIDO",
        )
    f = _fase_do_branch(con, branch)
    if f["claimed_by"] != agent:
        raise ErroPonte(
            f"a fase '{f['id']}' está reservada para {f['claimed_by']}, não para {agent}",
            codigo="FASE_RESERVADA_OUTRO_AGENTE",
        )
    devolvidas = con.execute(
        "SELECT COUNT(*) FROM reviews WHERE phase_id=? AND verdict='changes_requested'", (f["id"],)
    ).fetchone()[0]
    if devolvidas >= cfg.max_rodadas + f["extra_rounds"]:
        teto = cfg.max_rodadas + f["extra_rounds"]
        raise ErroPonte(
            f"teto de {teto} devoluções atingido em '{f['id']}': pare e "
            f"relate ao dono; ele libera mais uma com `ponte liberar-rodada {f['id']}`",
            codigo="TETO_DEVOLUCOES",
        )
    sujo = _git(cwd, "status", "--porcelain").stdout.strip()
    if sujo:
        raise ErroPonte("há arquivos sem commit; commite no branch antes do review:\n" + sujo)
    ref = _ref_base(cwd, f["base_branch"])
    commits = int(_git(cwd, "rev-list", "--count", f"{ref}..HEAD").stdout.strip())
    if commits == 0:
        raise ErroPonte(f"0 commits em {ref}..HEAD: não há nada para revisar")
    saida = _git(cwd, "diff", "--no-renames", "--name-only", "-z", f"{ref}...HEAD").stdout
    arquivos = [a for a in saida.split("\0") if a]  # -z: sem aspas nem quebra em espaço/acento
    _checar_escopo(f, arquivos, cfg)
    critica = f["critical"] or any(cfg.e_critico(a) for a in arquivos)
    stat = _git(cwd, "diff", "--shortstat", f"{ref}...HEAD").stdout.strip()
    head = _git(cwd, "rev-parse", "HEAD").stdout.strip()
    dados = (head, summary.strip(), tests.strip(), json.dumps(arquivos), commits, stat,
             "critica" if critica else "normal")  # fmt: skip
    with transacao(con):
        pend = con.execute(
            "SELECT id, status, claimed_by, claim_until FROM reviews"
            " WHERE phase_id=? AND verdict IS NULL",
            (f["id"],),
        ).fetchone()
        if pend is not None and pend["status"] == "CLAIMED" and (pend["claim_until"] or 0) >= agora:
            raise ErroPonte(
                f"o review {pend['id']} está sendo revisado por {pend['claimed_by']}; "
                "aguarde o veredito (ou a reserva do revisor expirar) antes de pedir de novo",
                codigo="REVIEW_EM_ANDAMENTO",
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
        _renovar(con, agent, agora)
        _evento(con, "review_requested", agent, f["id"], agora, review=review_id, commits=commits)
    return {"review": review_id, "fase": f["id"], "head_sha": head, "commits": commits,
            "arquivos": arquivos, "criticidade": dados[-1]}  # fmt: skip


def list_pending(con: sqlite3.Connection, agora: float | None = None) -> list[dict[str, Any]]:
    """Reviews esperando revisor (PENDING, ou assumidos com a reserva vencida). Só o resumo."""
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
    """Assume o review de forma atômica; recusa quando o revisor é o autor."""
    agora = _agora(agora)
    with transacao(con):
        r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
        if r is None:
            raise ErroPonte(f"review {review_id} não existe", codigo="REVIEW_INEXISTENTE")
        if r["implemented_by"] == agent:
            raise ErroPonte("o revisor não pode ser o autor da fase", codigo="REVISOR_IGUAL_AUTOR")
        livre = r["verdict"] is None and (
            r["status"] == "PENDING" or (r["claim_until"] or 0) < agora
        )
        if not livre:
            raise ErroPonte(
                f"review {review_id} não está disponível (já assumido ou decidido)",
                codigo="REVIEW_INDISPONIVEL",
            )
        con.execute(
            "UPDATE reviews SET status='CLAIMED', claimed_by=?, claim_until=? WHERE id=?",
            (agent, agora + CLAIM_REVIEW_S, review_id),
        )
        _evento(con, "review_claimed", agent, r["phase_id"], agora, review=review_id)


def _validar_achados(findings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not findings:
        raise ErroPonte(
            "changes_requested exige `findings` não vazio", codigo="FINDINGS_OBRIGATORIOS"
        )
    return _checar_achados(findings)


def _checar_achados(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for i, a in enumerate(findings):
        faltam = {"file", "line", "problem", "expected"} - set(a)
        if faltam:
            raise ErroPonte(
                f"finding {i} sem: {', '.join(sorted(faltam))}", codigo="FINDING_INCOMPLETO"
            )
        sev = a.get("severity")
        if sev is not None and sev not in SEVERIDADES:
            raise ErroPonte(
                f"finding {i}: severity '{sev}' inválida; use {sorted(SEVERIDADES)}",
                codigo="SEVERIDADE_INVALIDA",
            )
    return findings


def severidade_do_achado(a: dict[str, Any]) -> str:
    """O campo `severity`; sem ele, o prefixo `BLOQUEANTE:`/`IMPORTANTE:`/`MENOR:` do problema."""
    if a.get("severity") in SEVERIDADES:
        return str(a["severity"])
    prefixo = str(a.get("problem", "")).split(":", 1)[0].strip().upper()
    return prefixo if prefixo in SEVERIDADES else "IMPORTANTE"


def _atualizar_base(repo: Path, base_branch: str) -> str | None:
    """`git fetch` da base. Devolve a mensagem de erro, ou None se deu certo."""
    r = _git(repo, "fetch", "-q", "origin", base_branch, check=False)
    return None if r.returncode == 0 else (r.stderr or r.stdout).strip() or "falha sem mensagem"


def _verificar_merge(repo: Path, base_branch: str, head_sha: str, fetch: bool) -> None:
    """Falha fechada: se o fetch foi pedido e falhou, não confirma o merge contra uma referência
    local que pode estar velha. Quem quer a referência local pede `fetch=False` de propósito."""
    if fetch and (erro := _atualizar_base(repo, base_branch)) is not None:
        raise ErroPonte(
            f"não consegui atualizar origin/{base_branch} ({erro}); o merge não pode ser "
            "verificado contra uma referência local possivelmente desatualizada",
            codigo="MERGE_NAO_VERIFICADO",
        )
    ref = _ref_base(repo, base_branch)
    if _git(repo, "merge-base", "--is-ancestor", head_sha, ref, check=False).returncode != 0:
        raise ErroPonte(
            f"{head_sha[:8]} não é ancestral de {ref}: o merge não foi verificado",
            codigo="MERGE_NAO_VERIFICADO",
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
    """Exigências de cada veredito; devolve os achados a gravar (vazio se não houver)."""
    if verdict == "changes_requested":
        return _validar_achados(findings)
    if verdict == "approved":
        achados = _checar_achados(findings or [])
        graves = [a for a in achados if severidade_do_achado(a) in GRAVES]
        if graves:
            raise ErroPonte(
                f"approved recusado: {len(graves)} achado(s) BLOQUEANTE/IMPORTANTE em aberto; "
                "use changes_requested ou rebaixe a severidade",
                codigo="APPROVED_COM_ACHADO_GRAVE",
            )
        return achados
    if verdict == "blocked" and not notes.strip():
        raise ErroPonte("blocked exige `notes` com o motivo", codigo="BLOCKED_SEM_NOTAS")
    if verdict == "merged":
        if r["criticality"] == "critica" and not user_ok:
            raise ErroPonte(
                "fase crítica: o merge exige user_ok=true (ok do usuário)",
                codigo="FASE_CRITICA_SEM_USER_OK",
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
    """Grava o veredito. `approved` avisa o autor que o review passou e que só falta o merge do
    dono (a fase segura a raia até lá); depois do merge o mesmo revisor grava `merged`. `merged` só
    vale se o head da fase já for ancestral do branch BASE dela (não de outro branch de integração),
    e fase crítica exige `user_ok`. `changes_requested` exige achados
    estruturados (file, line, problem, expected); `blocked` exige notas.

    O git é conferido fora da transação, mas a gravação só acontece se o review continuar exatamente
    como foi validado: assumido por este revisor, com a reserva ainda valendo e o mesmo head_sha. Se
    mudou (novo pedido, outro revisor, reserva vencida), nada é gravado."""
    agora = _agora(agora)
    if verdict not in VEREDITOS:
        raise ErroPonte(
            f"veredito '{verdict}' inválido; use {sorted(VEREDITOS)}", codigo="VEREDITO_INVALIDO"
        )
    r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise ErroPonte(f"review {review_id} não existe", codigo="REVIEW_INEXISTENTE")
    # approved -> merged: o mesmo revisor fecha o ciclo depois do merge do dono (reserva vencida)
    # o mesmo vale para changes_requested quando outro caminho corrigiu e mesclou sem novo pedido:
    # o git (ancestral do BASE) e o `user_ok` das fases críticas seguem conferidos em
    # _checar_veredito
    promove = (
        verdict == "merged"
        and r["verdict"] in ("approved", "changes_requested")
        and r["claimed_by"] == agent
    )
    if not promove and (
        r["status"] != "CLAIMED" or r["claimed_by"] != agent or r["verdict"] is not None
    ):
        raise ErroPonte(
            f"o review {review_id} não está assumido por {agent}", codigo="REVIEW_NAO_ASSUMIDO"
        )
    if not promove and (r["claim_until"] or 0) < agora:
        raise ErroPonte(
            f"a reserva do review {review_id} expirou; assuma de novo para decidir",
            codigo="RESERVA_EXPIRADA",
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
            raise ErroPonte(
                f"o review {review_id} mudou desde que foi validado (novo pedido, outro revisor ou "
                "reserva vencida); nada foi gravado. Releia com list_pending e assuma de novo",
                codigo="REVIEW_MUDOU",
            )
        if verdict == "merged":
            con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (r["head_sha"], f["id"]))
        _evento(con, "review_decided", agent, f["id"], agora, review=review_id, verdict=verdict)
    return {"review": review_id, "fase": f["id"], "veredito": verdict}


def inbox(
    con: sqlite3.Connection, agent: str, agora: float | None = None, *, renovar: bool = True
) -> list[dict[str, Any]]:
    """Vereditos ainda não lidos. A leitura não os remove: só o `ack` (a mensagem não some se a
    sessão cair no meio). `renovar=False` consulta sem tocar na reserva do agente (quem espera por
    fora, como o `ponte wait`, não pode manter vivas as fases de outro)."""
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
        raise ErroPonte(
            f"não há veredito do review {review_id} para {agent} confirmar",
            codigo="SEM_VEREDITO_PARA_CONFIRMAR",
        )


def status(con: sqlite3.Connection, agora: float | None = None) -> dict[str, Any]:
    """Visão geral para o usuário (`ponte status`)."""
    agora = _agora(agora)
    fases = [
        {"id": f["id"], "status": status_da_fase(con, f["id"], agora), "lane": f["lane"],
         "agente": f["claimed_by"], "branch": f["branch"]}
        for f in _fases(con)
    ]  # fmt: skip
    return {
        "mescladas": f"{sum(1 for f in fases if f['status'] == 'MERGED')}/{len(fases)}",
        "fases": fases,
    }


def ficha_da_fase(
    con: sqlite3.Connection, fase_id: str, agora: float | None = None
) -> dict[str, Any]:
    """A ficha de uma fase (leitura pura): o que foi cadastrado, o status derivado e as
    dependências ainda abertas. Quem não existe é recusado como em qualquer outra operação."""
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
    """O dono autoriza `n` devoluções a mais na fase (passou do teto de `max_rodadas`)."""
    _fase(con, fase_id)
    con.execute("UPDATE phases SET extra_rounds = extra_rounds + ? WHERE id=?", (n, fase_id))
    f = _fase(con, fase_id)
    return {"fase": fase_id, "teto": _cfg(config).max_rodadas + f["extra_rounds"]}


def stats(con: sqlite3.Connection) -> dict[str, Any]:
    """Números por agente (quem implementou): fases, reviews, devoluções, achados por severidade."""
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


# ── administração: merge já feito, exportação e seed ─────────────────────────────────────────


def mark_merged(
    con: sqlite3.Connection, repo: Path, fase_id: str, sha: str, *, fetch: bool = True
) -> None:
    """Marca a fase como mesclada (fases que já entraram na base antes do ponte existir). O SHA só
    vale se for ancestral da base da fase: o mesmo teste do `submit_review(merged)`."""
    f = _fase(con, fase_id)
    _verificar_merge(repo, f["base_branch"], sha, fetch)
    with transacao(con):
        con.execute("UPDATE phases SET merged_sha=? WHERE id=?", (sha, fase_id))


def exportar(con: sqlite3.Connection, agora: float | None = None) -> list[dict[str, Any]]:
    """Uma linha por fase (JSON serializável) para leitura humana ou commit voluntário. Nunca é lido
    de volta: o banco é a única fonte da verdade."""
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
    """Cadastra um conjunto de fases (em ordem topológica, porque o upsert exige que a dependência
    já exista) e marca como mescladas as que trazem `merged_sha`, verificando no git.
    Idempotente."""
    por_id = {f["id"]: f for f in fases}
    for f in fases:
        extras = set(f) - _CAMPOS_SEED
        if extras:
            raise ErroPonte(f"fase '{f['id']}' com campo desconhecido: {', '.join(sorted(extras))}")
        for b in f.get("blocked_by", []):
            if b not in por_id:
                raise ErroPonte(f"fase '{f['id']}' depende de '{b}', que não está no seed")
    feitas: list[str] = []
    pendentes = list(fases)
    while pendentes:
        prontas = [f for f in pendentes if all(b in feitas for b in f.get("blocked_by", []))]
        if not prontas:
            raise ErroPonte(
                "ciclo entre as fases do seed: " + ", ".join(f["id"] for f in pendentes)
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


# ── presença e eventos ───────────────────────────────────────────────────────────────────────


def _evento(
    con: sqlite3.Connection,
    kind: str,
    agent: str | None = None,
    ref: str | None = None,
    agora: float | None = None,
    **dados: Any,
) -> None:
    """Registra um fato para `ponte watch` e para auditoria. Nunca é lido de volta pelas regras."""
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
    """Abre uma sessão do agente (o servidor MCP chama ao subir) e devolve o id dela."""
    agora = _agora(agora)
    sessao = uuid.uuid4().hex[:12]
    with transacao(con):
        con.execute(
            "INSERT INTO agents (session, agent, pid, cwd, client, started_at, last_seen)"
            " VALUES (?,?,?,?,?,?,?)",
            (sessao, agent, pid, cwd, client, agora, agora),
        )
        _evento(con, "agent_connected", agent, sessao, agora, pid=pid, client=client)
    return sessao


def agent_heartbeat(con: sqlite3.Connection, sessao: str, agora: float | None = None) -> None:
    """Sinal de vida da sessão. Enquanto o servidor MCP do agente bate ponto, as fases que ele
    reservou continuam dele: quem passa mais de 30 min implementando, sem chamar nenhuma ferramenta,
    não pode ser dado como sumido. Se a sessão cair, os batimentos param e a reserva expira."""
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
    """Toda chamada de ferramenta também conta como sinal de vida do agente."""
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


def agents_online(
    con: sqlite3.Connection,
    agora: float | None = None,
    vencida_s: float = SESSAO_VENCIDA_S,
    verificar_pid: bool = True,
) -> list[dict[str, Any]]:
    """Agentes conectados agora. Sessão sem batimento por `vencida_s`, ou cujo processo morreu, é
    encerrada aqui mesmo e vira o evento `agent_lost` (o servidor caiu sem se despedir)."""
    agora = _agora(agora)
    online: list[dict[str, Any]] = []
    abertas = con.execute(
        "SELECT * FROM agents WHERE ended_at IS NULL ORDER BY started_at"
    ).fetchall()
    for r in abertas:
        perdida = r["last_seen"] < agora - vencida_s or (verificar_pid and not _pid_vivo(r["pid"]))
        if perdida:
            with transacao(con):
                con.execute(
                    "UPDATE agents SET ended_at=? WHERE session=? AND ended_at IS NULL",
                    (r["last_seen"], r["session"]),
                )
                _evento(con, "agent_lost", r["agent"], r["session"], agora, pid=r["pid"])
            continue
        online.append(
            {"agent": r["agent"], "session": r["session"], "pid": r["pid"], "cwd": r["cwd"],
             "client": r["client"], "conectado_ha_s": int(agora - r["started_at"]),
             "ultimo_sinal_ha_s": int(agora - r["last_seen"])}
        )  # fmt: skip
    return online
