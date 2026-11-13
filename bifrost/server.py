"""bifrost MCP server (stdio): a thin shell over `bifrost.core`, with no business rules of its own.

Configured through the MCP client's environment (each agent has its own):
  BIFROST_REPO   path of the target repository (required)
  BIFROST_AGENT  agent id, for example `gemini-1` or `claude-1` (required)
  BIFROST_DB     database path (optional; default `core.caminho_estado(repo)`)
  BIFROST_ADMIN  `1` also exposes `upsert_phase` (only for whoever registers phases)
  BIFROST_CLIENT client name (optional, shown in `agents`), for example `gemini-cli`
  BIFROST_BATIMENTO_S  seconds between heartbeats (default 20)

Presence: on startup the server registers the agent's session, beats every BIFROST_BATIMENTO_S and
unregisters on exit. If the process dies without saying goodbye, the session is considered lost
(dead pid or 90 s without a signal). `bifrost watch` (CLI) follows these events.

The critical-phase merge's `user_ok` is NOT exposed here: an agent cannot authorize itself. The
user gives the go-ahead through the CLI (`bifrost submit --user-ok`).
"""

import functools
import json
import os
import subprocess
import time
from collections.abc import AsyncGenerator, Generator, Sized
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Any, TypedDict, cast

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, with_config
from pydantic.config import ConfigDict, JsonDict

from bifrost import config, core, memoria, sync
from bifrost.log import registrar

INSTRUCOES = """Phase coordination between agents.
Implementer: ready_work -> start_phase (returns worktree, branch and the `touches` scope) ->
work only inside the scope -> commit -> request_review (summary + tests) -> inbox until the
verdict arrives -> ack.
Reviewer: list_pending -> claim_review -> submit_review.
No agent merges: the project owner merges and bifrost verifies it in git."""


def _com_codigo(codigo: str, mensagem: str) -> str:
    """Tool error format: `[CODE] message`. The prefix is the only new part; the message follows
    whole and unchanged (old clients keep reading the text). SDK 2.3.0 wraps every `ToolError` in
    "Error executing tool <name>: ..." and does not let a structured field be attached to the error
    (only text `content`), which is why the code travels in the text."""
    return f"[{codigo}] {mensagem}"


@contextmanager
def _estado() -> Generator[tuple[Connection, Path, str]]:
    """Opens the agent's state. `ErroBifrost` becomes `ToolError`: in MCP 2.x any other exception
    reaches the client only as "Error executing tool", without the guard's message."""
    con: Connection | None = None
    try:
        repo, agent = os.environ.get("BIFROST_REPO"), os.environ.get("BIFROST_AGENT")
        if not repo or not agent:
            raise core.ErroBifrost(
                "set BIFROST_REPO and BIFROST_AGENT in the MCP client configuration",
                codigo="ENVIRONMENT_NOT_CONFIGURED",
            )
        caminho = Path(repo).resolve()
        con = core.abrir(os.environ.get("BIFROST_DB") or core.caminho_estado(caminho))
        core.agent_touch(con, agent)  # calling a tool is also a sign of life
        yield con, caminho, agent
    except core.ErroBifrost as e:
        raise ToolError(_com_codigo(e.codigo, str(e))) from e
    finally:
        if con is not None:
            con.close()


@contextmanager
def _estado_de_leitura() -> Generator[tuple[Connection, Path, str]]:
    """Like `_estado`, for resources: the refusal becomes `ResourceError` (with the guard's text)
    instead of `ToolError`, which the SDK would treat as a crash."""
    try:
        with _estado() as e:
            yield e
    except ToolError as e:
        raise ResourceError(str(e)) from e


async def _batimentos(caminho_db: str | Path, sessao: str, intervalo_s: float) -> None:
    con = core.abrir(caminho_db)
    try:
        while True:
            await anyio.sleep(intervalo_s)
            core.agent_heartbeat(con, sessao)
    finally:
        con.close()


def _iniciar_sync(repo: Path, caminho_db: str | Path) -> sync.EnvioAutomatico | None:
    """Starts the automatic sender when `[sync]` asks for one (`intervalo` > 0). Best effort: a
    broken config or destination is logged, never raised."""
    try:
        cfg = config.carregar(repo)
        if cfg.sync is None or cfg.sync.intervalo == 0:
            return None
        destino = sync.abrir_destino(cfg.sync, sync.chave_do_repo(repo, cfg.sync))
        envio = sync.EnvioAutomatico(
            Path(caminho_db), destino, reter=cfg.sync.reter, intervalo=cfg.sync.intervalo
        )
        envio.iniciar()
        return envio
    except core.ErroBifrost as e:
        registrar(f"sync: automatic push disabled: {e}")
        return None


@asynccontextmanager
async def _ciclo_de_vida(_server: MCPServer) -> AsyncGenerator[None]:
    """Presence: registers the session on startup and closes it on exit. Without
    BIFROST_REPO/BIFROST_AGENT it registers nothing (every tool already returns the configuration
    error with a clear text)."""
    repo, agent = os.environ.get("BIFROST_REPO"), os.environ.get("BIFROST_AGENT")
    if not repo or not agent:
        yield
        return
    caminho_db = os.environ.get("BIFROST_DB") or core.caminho_estado(Path(repo).resolve())
    con = core.abrir(caminho_db)
    pid, cwd, client = os.getpid(), os.getcwd(), os.environ.get("BIFROST_CLIENT")
    if (base := core.familia_do_agente(agent)) is None:
        sessao = core.agent_connect(con, agent, pid=pid, cwd=cwd, client=client)
    else:  # a family (`claude-1`): this session takes the lowest free number of the family
        agent, sessao = core.agent_connect_slot(con, base, pid=pid, cwd=cwd, client=client)
        os.environ["BIFROST_AGENT"] = agent  # whoami, heartbeats and all tools use this name
    intervalo = float(os.environ.get("BIFROST_BATIMENTO_S", "20"))
    envio = _iniciar_sync(Path(repo).resolve(), caminho_db)
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_batimentos, caminho_db, sessao, intervalo)
            try:
                yield
            finally:
                tg.cancel_scope.cancel()
    finally:
        core.agent_disconnect(con, sessao)
        con.close()
        if envio is not None:  # one last push with the disconnect event, if anything is pending
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(envio.parar)


_INICIO = time.time()
_FERRAMENTAS: list[str] = []
_AVISO_REINICIAR = (
    "the bifrost code changed after this server started: restart the client session "
    "to load the new tools"
)


def _codigo_mudou() -> bool:
    """Some bifrost .py was changed after this process started (stale server)."""
    try:
        return max(p.stat().st_mtime for p in Path(__file__).parent.glob("*.py")) > _INICIO
    except OSError:
        return False


def _versao_do_codigo() -> str:
    r = subprocess.run(
        ["git", "-C", str(Path(__file__).parent), "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return r.stdout.strip() or "?"


def _resumo(valor: Any) -> str:
    """One line of what the tool returned, for the log (without dumping the whole content)."""
    if isinstance(valor, dict):
        campos = cast(dict[str, Any], valor)  # tool return: text keys
        partes: list[str] = []
        for k, v in campos.items():
            if isinstance(v, (list, dict)):
                # v is a list/dict of unknown content; only the size matters
                partes.append(f"{k}={len(cast(Sized, v))} items")
            else:
                partes.append(f"{k}={v}")
        return ", ".join(partes)[:200]
    return str(valor)[:200]


def _avisar(r: Any) -> Any:
    """Stale-server warning in the return (a dict gets the key, a text gets the note)."""
    if isinstance(r, dict):
        corpo = cast(dict[str, Any], r)  # tool return: text keys
        return {**corpo, "aviso": _AVISO_REINICIAR}
    if isinstance(r, str):
        return f"{r}\n\nWARNING: {_AVISO_REINICIAR}"
    return r


def _com_log(server: MCPServer) -> None:
    """Every tool call becomes a line in the server log: who called, with what, and what came
    back. This is what lets you understand what an agent is doing (or trying to do)."""
    registrar_tool = server.tool

    def tool(*a: Any, **k: Any) -> Any:
        deco = registrar_tool(*a, **k)

        def embrulho(fn: Any) -> Any:
            _FERRAMENTAS.append(fn.__name__)

            @functools.wraps(fn)
            def chamada(*args: Any, **kw: Any) -> Any:
                quem = os.environ.get("BIFROST_AGENT", "?")
                registrar(f"{fn.__name__}({_resumo(kw) if kw else ''})", quem=f"mcp[{quem}]")
                try:
                    r: Any = fn(*args, **kw)
                except Exception as e:
                    registrar(f"  {fn.__name__} FAILED: {e}", quem=f"mcp[{quem}]")
                    raise
                registrar(f"  {fn.__name__} -> {_resumo(r)}", quem=f"mcp[{quem}]")
                return _avisar(r) if _codigo_mudou() else r

            return deco(chamada)

        return embrulho

    server.tool = tool  # type: ignore[method-assign]


def _anota(*, leitura: bool = False, idempotente: bool = False, mundo_aberto: bool = False,
           destrutiva: bool = False) -> ToolAnnotations:  # fmt: skip
    """MCP annotations (hints to the client, not guarantees). `leitura`: writes nothing in bifrost;
    `destrutiva`: overwrites existing data; `mundo_aberto`: talks to the git remote (fetch)."""
    if leitura:
        return ToolAnnotations(read_only_hint=True, open_world_hint=mundo_aberto)
    return ToolAnnotations(
        read_only_hint=False, destructive_hint=destrutiva, idempotent_hint=idempotente,
        open_world_hint=mundo_aberto,
    )  # fmt: skip


# Closed values enter the JSON Schema through `json_schema_extra`, not `Literal`: with `Literal`
# pydantic would refuse the value before the core and the error message would change for clients.
# The real validation stays in the core (second barrier, with the usual text).
_ENUM_VEREDITO: JsonDict = {"enum": [*sorted(core.VEREDITOS)]}
_ENUM_ESPERA: JsonDict = {"enum": ["fila", "inbox", "reviews"]}
Veredito = Annotated[str, Field(json_schema_extra=_ENUM_VEREDITO)]
Espera = Annotated[str, Field(json_schema_extra=_ENUM_ESPERA)]
_ACHADO: JsonDict = {
    "type": "object",
    "properties": {
        "file": {"type": "string"}, "line": {"type": "integer"},
        "problem": {"type": "string"}, "expected": {"type": "string"},
        "severity": {"type": "string", "enum": ["BLOQUEANTE", "IMPORTANTE", "MENOR"]},
    },
    "required": ["file", "line", "problem", "expected"],
}  # fmt: skip
Achado = Annotated[dict[str, Any], Field(json_schema_extra=_ACHADO)]
Achados = list[Achado] | None

# Stable-shaped returns become TypedDict: the SDK publishes the `outputSchema` and the returned
# value is still the same dict. `extra="allow"` keeps extra keys (the stale-server `aviso`, from
# `_com_log`); without it pydantic would drop them.
_ABERTO = ConfigDict(extra="allow")


@with_config(_ABERTO)
class Confirmacao(TypedDict):
    review: int
    confirmado: bool


@with_config(_ABERTO)
class Assuncao(TypedDict):
    review: int
    assumido_por: str


@with_config(_ABERTO)
class FatoGuardado(TypedDict):
    id: str


@with_config(_ABERTO)
class Mensagens(TypedDict):
    mensagens: list[dict[str, Any]]


@with_config(_ABERTO)
class Online(TypedDict):
    online: list[dict[str, Any]]


@with_config(_ABERTO)
class Pendentes(TypedDict):
    reviews: list[dict[str, Any]]


@with_config(_ABERTO)
class Resultado(TypedDict):
    achou: bool
    dados: Any


@with_config(_ABERTO)
class Visao(TypedDict):
    mescladas: str
    fases: list[dict[str, Any]]


_LEITURA = _anota(leitura=True)
# Renews the agent's claim or syncs the memory: writes to bifrost, but deletes nothing and can be
# repeated.
_RENOVA = _anota(idempotente=True)
# Creates new state on every call (not repeatable), deleting nothing.
_GRAVA = _anota()


def criar_servidor() -> MCPServer:
    server = MCPServer("bifrost", instructions=INSTRUCOES, lifespan=_ciclo_de_vida)
    _com_log(server)
    _registrar_implementador(server)
    _registrar_revisor(server)
    _registrar_memoria(server)
    _registrar_diagnostico(server)
    _registrar_leitura(server)
    if os.environ.get("BIFROST_ADMIN") == "1":
        _registrar_admin(server)
    return server


def _registrar_implementador(server: MCPServer) -> None:
    @server.tool(annotations=_RENOVA)
    def ready_work() -> dict[str, Any]:
        """The agent's queue: P1 fix what the reviewer sent back; P2 start an unblocked phase
        (dependencies merged, no lane or file contention, within the agent limit)."""
        with _estado() as (con, repo, agent):
            return core.ready_work(con, agent, config=config.carregar(repo))

    @server.tool(annotations=_anota(mundo_aberto=True))  # fetch of the base
    def start_phase(phase_id: str) -> dict[str, Any]:
        """Claims the phase and creates the worktree from its base. Returns branch, worktree, scope
        (`touches`), instructions and the isolation environment variables."""
        with _estado() as (con, repo, agent):
            return core.start_phase(con, repo, agent, phase_id, config=config.carregar(repo))

    @server.tool(annotations=_GRAVA)
    def request_review(summary: str, tests: str, cwd: str | None = None) -> dict[str, Any]:
        """Asks for a review of the phase of the branch the worktree is on. `tests`: commands run
        and their result. `cwd`: the phase's worktree (default: the server's directory)."""
        with _estado() as (con, repo, agent):
            return core.request_review(
                con, Path(cwd or os.getcwd()), agent, summary, tests, config=config.carregar(repo)
            )

    @server.tool(annotations=_RENOVA)
    def inbox() -> Mensagens:
        """Verdicts not yet acknowledged. Reading does not remove them; only `ack` does."""
        with _estado() as (con, _repo, agent):
            return {"mensagens": core.inbox(con, agent)}

    @server.tool(annotations=_anota(idempotente=True))
    def ack(review_id: int) -> Confirmacao:
        """Acknowledges you read the verdict of one of your reviews."""
        with _estado() as (con, _repo, agent):
            core.ack(con, agent, review_id)
            return {"review": review_id, "confirmado": True}

    @server.tool(annotations=_LEITURA)
    def status() -> Visao:
        """Overview: phases, derived status, lanes and agents."""
        with _estado() as (con, _repo, _agent):
            # core.status returns the keys of `Visao`; the core does not import pydantic to type it
            return cast(Visao, core.status(con))

    @server.tool(annotations=_LEITURA)
    def agents() -> Online:
        """Agents connected right now (id, client, for how long, last signal). Useful to know
        whether the reviewer or the implementer is up before asking something of them."""
        with _estado() as (con, _repo, _agent):
            return {"online": core.agents_online(con)}


def _registrar_diagnostico(server: MCPServer) -> None:
    @server.tool(annotations=_LEITURA)
    def whoami() -> dict[str, Any]:
        """Who I am to bifrost: agent, repository, code version, whether the server is stale
        (restart the session) and the tools this server exposes."""
        with _estado() as (_con, repo, agent):
            return {
                "agente": agent, "repo": str(repo), "versao": _versao_do_codigo(),
                "iniciado_em": time.strftime("%H:%M:%S", time.localtime(_INICIO)),
                "codigo_mudou": _codigo_mudou(), "ferramentas": sorted(_FERRAMENTAS),
            }  # fmt: skip

    @server.tool(annotations=_LEITURA)
    def wait_for(what: Espera, timeout_s: int = 20) -> Resultado:
        """Waits (up to `timeout_s`, at most 25) for `inbox` (a verdict for me), `fila` (new work
        for me) or `reviews` (a pending review to review). Returns {achou, dados}. If `achou` is
        false, call again: the limit is short because the MCP client cuts long calls (30 s).
        Read-only; never renews a claim nor takes anything."""
        if what not in ("inbox", "fila", "reviews"):
            raise ToolError(
                _com_codigo("PARAMETER_INVALID", "what must be 'inbox', 'fila' or 'reviews'")
            )
        limite = time.time() + max(1, min(timeout_s, 25))
        with _estado() as (con, repo, agent):
            cfg = config.carregar(repo) if what == "fila" else None
            while True:
                if what == "inbox":
                    dados: Any = core.inbox(con, agent, renovar=False)
                elif what == "fila":
                    dados = core.ready_work(con, agent, renovar=False, config=cfg)["fila"]
                else:
                    dados = core.list_pending(con)
                if dados or time.time() >= limite:
                    return {"achou": bool(dados), "dados": dados}
                time.sleep(2)


def _registrar_leitura(server: MCPServer) -> None:
    """Read-only prompt and resources. The equivalent tools still exist: not every MCP client
    exposes prompts and resources."""

    @server.prompt(name="prime", description="The project memory and the queue state.")
    def prime_prompt() -> str:
        with _estado() as (con, repo, _agent):
            return memoria.prime(con, repo)

    @server.resource("bifrost://status", mime_type="application/json")
    def status_resource() -> str:
        """Overview: phases, derived status, lanes and agents."""
        with _estado_de_leitura() as (con, _repo, _agent):
            return json.dumps(core.status(con), ensure_ascii=False)

    @server.resource("bifrost://queue", mime_type="application/json")
    def fila_resource() -> str:
        """The agent's queue, read-only: renews no claim and takes no phase."""
        with _estado_de_leitura() as (con, repo, agent):
            fila = core.ready_work(con, agent, renovar=False, config=config.carregar(repo))
            return json.dumps(fila, ensure_ascii=False)

    @server.resource("bifrost://phase/{phase_id}", mime_type="application/json")
    def fase_resource(phase_id: str) -> str:
        """The phase card: scope, instructions, derived status and open dependencies."""
        with _estado_de_leitura() as (con, _repo, _agent):
            return json.dumps(core.ficha_da_fase(con, phase_id), ensure_ascii=False)


def _registrar_memoria(server: MCPServer) -> None:
    @server.tool(annotations=_anota(idempotente=True))
    def remember(fact: str, tag: str | None = None) -> FatoGuardado:
        """Stores a durable project fact (decision, preference, pitfall) for the next sessions.
        Versioned in `.bifrost/memoria.jsonl`; the same fact said twice is just one."""
        with _estado() as (con, repo, agent):
            memoria.sincronizar(con, repo)
            mid = memoria.lembrar(con, fact, tag=tag, autor=agent)
            memoria.sincronizar(con, repo)
            return {"id": mid}

    @server.tool(annotations=_RENOVA)
    def prime() -> str:
        """The project memory and the queue state: read it when opening a session."""
        with _estado() as (con, repo, _agent):
            return memoria.prime(con, repo)


def _registrar_revisor(server: MCPServer) -> None:
    @server.tool(annotations=_LEITURA)
    def list_pending() -> Pendentes:
        """Reviews waiting for a reviewer, with summary, files and stat (never the whole diff)."""
        with _estado() as (con, _repo, _agent):
            return {"reviews": core.list_pending(con)}

    @server.tool(annotations=_GRAVA)
    def claim_review(review_id: int) -> Assuncao:
        """Claims the review atomically. Refused if the reviewer is the phase's author."""
        with _estado() as (con, _repo, agent):
            core.claim_review(con, agent, review_id)
            return {"review": review_id, "assumido_por": agent}

    @server.tool(annotations=_anota(mundo_aberto=True))  # merged: fetch
    def submit_review(
        review_id: int,
        verdict: Veredito,
        notes: str = "",
        findings: Achados = None,
    ) -> dict[str, Any]:
        """Verdict: `merged` (only holds if the head is already in the phase's base),
        `changes_requested` (requires findings with file, line, problem, expected), `blocked`
        (requires notes) or `approved` (passed: the author is told and only the owner's merge is
        missing, which closes the cycle with `merged`)."""
        with _estado() as (con, repo, agent):
            return core.submit_review(
                con, repo, agent, review_id, verdict, notes=notes, findings=findings
            )


def _registrar_admin(server: MCPServer) -> None:
    @server.tool(annotations=_anota(idempotente=True, destrutiva=True))  # overwrites the phase
    def upsert_phase(  # noqa: PLR0913
        id: str,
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
        touches: list[str] | None = None,
        blocked_by: list[str] | None = None,
    ) -> dict[str, Any]:
        """Registers or updates a phase and its dependencies. Does not change the phase's state."""
        with _estado() as (con, _repo, _agent):
            core.upsert_phase(
                con, id, plan=plan, phase=phase, slug=slug, title=title,
                instructions=instructions, base_branch=base_branch, branch=branch,
                plan_path=plan_path, priority=priority, critical=critical, lane=lane,
                touches=touches or [], blocked_by=blocked_by or [],
            )  # fmt: skip
            return {"fase": id}


def main() -> None:
    if repo := os.environ.get(
        "BIFROST_REPO"
    ):  # persistent log: the server's stderr vanishes inside the session
        os.environ.setdefault(
            "BIFROST_LOG_ARQUIVO",
            str(core.caminho_estado(Path(repo).resolve()).with_name("servidor.log")),
        )
    registrar(f"MCP server started (agent {os.environ.get('BIFROST_AGENT', '?')}, repo {repo})")
    criar_servidor().run("stdio")


if __name__ == "__main__":
    main()
