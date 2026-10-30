"""Servidor MCP do ponte (stdio): casca fina sobre `ponte.core`, sem regra de negócio própria.

Configuração pelo ambiente do cliente MCP (cada agente tem o seu):
  PONTE_REPO   caminho do repositório alvo (obrigatório)
  PONTE_AGENT  id do agente, por exemplo `gemini-1` ou `claude-1` (obrigatório)
  PONTE_DB     caminho do banco (opcional; padrão `core.caminho_estado(repo)`)
  PONTE_ADMIN  `1` expõe também `upsert_phase` (só para quem cadastra fases)
  PONTE_CLIENT nome do cliente (opcional, aparece em `agents`), por exemplo `gemini-cli`
  PONTE_BATIMENTO_S  segundos entre batimentos (padrão 20)

Presença: ao subir, o servidor registra a sessão do agente, bate ponto a cada PONTE_BATIMENTO_S e se
desregistra ao sair. Se o processo cair sem se despedir, a sessão é dada como perdida (pid morto ou
90 s sem sinal). `ponte watch` (CLI) acompanha esses eventos.

O `user_ok` do merge de fase crítica NÃO é exposto aqui: um agente não pode se autorizar. Quem dá o
ok é o usuário, pela CLI (`ponte submit --user-ok`).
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

from ponte import config, core, memoria
from ponte.log import registrar

INSTRUCOES = """Coordenação de fases entre agentes.
Quem implementa: ready_work -> start_phase (devolve worktree, branch e o escopo `touches`) ->
trabalhar só dentro do escopo -> commitar -> request_review (summary + tests) -> inbox até chegar
o veredito -> ack.
Quem revisa: list_pending -> claim_review -> submit_review.
Nenhum agente faz merge: o dono do projeto mescla e o ponte verifica no git."""


def _com_codigo(codigo: str, mensagem: str) -> str:
    """Formato do erro de ferramenta: `[CODIGO] mensagem`. O prefixo é a única parte nova; a
    mensagem vai inteira e inalterada depois dele (clientes antigos continuam lendo o texto). O SDK
    2.3.0 embrulha todo `ToolError` em "Error executing tool <nome>: ..." e não deixa anexar campo
    estruturado ao erro (só `content` de texto), por isso o código viaja no texto."""
    return f"[{codigo}] {mensagem}"


@contextmanager
def _estado() -> Generator[tuple[Connection, Path, str]]:
    """Abre o estado do agente. `ErroPonte` vira `ToolError`: no MCP 2.x qualquer outra exceção
    chega ao cliente só como "Error executing tool", sem a mensagem da trava."""
    con: Connection | None = None
    try:
        repo, agent = os.environ.get("PONTE_REPO"), os.environ.get("PONTE_AGENT")
        if not repo or not agent:
            raise core.ErroPonte(
                "defina PONTE_REPO e PONTE_AGENT na configuração do cliente MCP",
                codigo="ENVIRONMENT_NOT_CONFIGURED",
            )
        caminho = Path(repo).resolve()
        con = core.abrir(os.environ.get("PONTE_DB") or core.caminho_estado(caminho))
        core.agent_touch(con, agent)  # chamar uma ferramenta também é sinal de vida
        yield con, caminho, agent
    except core.ErroPonte as e:
        raise ToolError(_com_codigo(e.codigo, str(e))) from e
    finally:
        if con is not None:
            con.close()


@contextmanager
def _estado_de_leitura() -> Generator[tuple[Connection, Path, str]]:
    """Como `_estado`, para resources: a recusa vira `ResourceError` (com o texto da trava) em vez
    de `ToolError`, que o SDK trataria como queda."""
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


@asynccontextmanager
async def _ciclo_de_vida(_server: MCPServer) -> AsyncGenerator[None]:
    """Presença: registra a sessão ao subir e a encerra ao sair. Sem PONTE_REPO/PONTE_AGENT não
    registra nada (cada ferramenta já devolve o erro de configuração com o texto claro)."""
    repo, agent = os.environ.get("PONTE_REPO"), os.environ.get("PONTE_AGENT")
    if not repo or not agent:
        yield
        return
    caminho_db = os.environ.get("PONTE_DB") or core.caminho_estado(Path(repo).resolve())
    con = core.abrir(caminho_db)
    sessao = core.agent_connect(
        con, agent, pid=os.getpid(), cwd=os.getcwd(), client=os.environ.get("PONTE_CLIENT")
    )
    intervalo = float(os.environ.get("PONTE_BATIMENTO_S", "20"))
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


_INICIO = time.time()
_FERRAMENTAS: list[str] = []
_AVISO_REINICIAR = (
    "o código do ponte mudou depois que este servidor subiu: reinicie a sessão do cliente "
    "para carregar as ferramentas novas"
)


def _codigo_mudou() -> bool:
    """Algum .py do ponte foi alterado depois que este processo começou (servidor desatualizado)."""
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
    """Uma linha do que a ferramenta devolveu, para o log (sem despejar o conteúdo inteiro)."""
    if isinstance(valor, dict):
        campos = cast(dict[str, Any], valor)  # retorno de ferramenta: chaves de texto
        partes: list[str] = []
        for k, v in campos.items():
            if isinstance(v, (list, dict)):
                # v é list/dict de conteúdo desconhecido; só o tamanho interessa
                partes.append(f"{k}={len(cast(Sized, v))} itens")
            else:
                partes.append(f"{k}={v}")
        return ", ".join(partes)[:200]
    return str(valor)[:200]


def _avisar(r: Any) -> Any:
    """Aviso de servidor desatualizado no retorno (dict ganha a chave, texto ganha a nota)."""
    if isinstance(r, dict):
        corpo = cast(dict[str, Any], r)  # retorno de ferramenta: chaves de texto
        return {**corpo, "aviso": _AVISO_REINICIAR}
    if isinstance(r, str):
        return f"{r}\n\nAVISO: {_AVISO_REINICIAR}"
    return r


def _com_log(server: MCPServer) -> None:
    """Cada chamada de ferramenta vira uma linha no log do servidor: quem chamou, com quê, e o que
    voltou. É o que permite entender o que um agente está fazendo (ou tentando fazer)."""
    registrar_tool = server.tool

    def tool(*a: Any, **k: Any) -> Any:
        deco = registrar_tool(*a, **k)

        def embrulho(fn: Any) -> Any:
            _FERRAMENTAS.append(fn.__name__)

            @functools.wraps(fn)
            def chamada(*args: Any, **kw: Any) -> Any:
                quem = os.environ.get("PONTE_AGENT", "?")
                registrar(f"{fn.__name__}({_resumo(kw) if kw else ''})", quem=f"mcp[{quem}]")
                try:
                    r: Any = fn(*args, **kw)
                except Exception as e:
                    registrar(f"  {fn.__name__} FALHOU: {e}", quem=f"mcp[{quem}]")
                    raise
                registrar(f"  {fn.__name__} -> {_resumo(r)}", quem=f"mcp[{quem}]")
                return _avisar(r) if _codigo_mudou() else r

            return deco(chamada)

        return embrulho

    server.tool = tool  # type: ignore[method-assign]


def _anota(*, leitura: bool = False, idempotente: bool = False, mundo_aberto: bool = False,
           destrutiva: bool = False) -> ToolAnnotations:  # fmt: skip
    """Annotations MCP (dicas ao cliente, não garantias). `leitura`: não grava nada no ponte;
    `destrutiva`: sobrescreve dado existente; `mundo_aberto`: fala com o remoto git (fetch)."""
    if leitura:
        return ToolAnnotations(read_only_hint=True, open_world_hint=mundo_aberto)
    return ToolAnnotations(
        read_only_hint=False, destructive_hint=destrutiva, idempotent_hint=idempotente,
        open_world_hint=mundo_aberto,
    )  # fmt: skip


# Valores fechados entram no JSON Schema por `json_schema_extra`, não por `Literal`: com `Literal` o
# pydantic recusaria o valor antes do core e a mensagem de erro de hoje mudaria para os clientes.
# A validação de verdade continua no core (segunda barreira, com o texto de sempre).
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

# Retornos de forma estável viram TypedDict: o SDK publica o `outputSchema` e o valor devolvido
# continua sendo o mesmo dict. `extra="allow"` mantém chaves a mais (o `aviso` de servidor
# desatualizado, de `_com_log`); sem isso o pydantic as descartaria.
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
# Renova a reserva do agente ou sincroniza a memória: grava no ponte, mas sem apagar e repetível.
_RENOVA = _anota(idempotente=True)
# Cria estado novo a cada chamada (não repetível), sem apagar nada.
_GRAVA = _anota()


def criar_servidor() -> MCPServer:
    server = MCPServer("ponte", instructions=INSTRUCOES, lifespan=_ciclo_de_vida)
    _com_log(server)
    _registrar_implementador(server)
    _registrar_revisor(server)
    _registrar_memoria(server)
    _registrar_diagnostico(server)
    _registrar_leitura(server)
    if os.environ.get("PONTE_ADMIN") == "1":
        _registrar_admin(server)
    return server


def _registrar_implementador(server: MCPServer) -> None:
    @server.tool(annotations=_RENOVA)
    def ready_work() -> dict[str, Any]:
        """Fila do agente: P1 corrigir o que o revisor devolveu; P2 iniciar uma fase destravada
        (dependências mescladas, sem disputa de raia ou arquivos, dentro do limite de agentes)."""
        with _estado() as (con, repo, agent):
            return core.ready_work(con, agent, config=config.carregar(repo))

    @server.tool(annotations=_anota(mundo_aberto=True))  # fetch da base
    def start_phase(phase_id: str) -> dict[str, Any]:
        """Reserva a fase e cria o worktree a partir da base dela. Devolve branch, worktree,
        escopo (`touches`), instruções e as variáveis de ambiente de isolamento."""
        with _estado() as (con, repo, agent):
            return core.start_phase(con, repo, agent, phase_id, config=config.carregar(repo))

    @server.tool(annotations=_GRAVA)
    def request_review(summary: str, tests: str, cwd: str | None = None) -> dict[str, Any]:
        """Pede review da fase do branch em que o worktree está. `tests`: comandos rodados e
        resultado. `cwd`: o worktree da fase (padrão: o diretório do servidor)."""
        with _estado() as (con, repo, agent):
            return core.request_review(
                con, Path(cwd or os.getcwd()), agent, summary, tests, config=config.carregar(repo)
            )

    @server.tool(annotations=_RENOVA)
    def inbox() -> Mensagens:
        """Vereditos ainda não confirmados. Ler não os remove; só o `ack`."""
        with _estado() as (con, _repo, agent):
            return {"mensagens": core.inbox(con, agent)}

    @server.tool(annotations=_anota(idempotente=True))
    def ack(review_id: int) -> Confirmacao:
        """Confirma a leitura do veredito de um review seu."""
        with _estado() as (con, _repo, agent):
            core.ack(con, agent, review_id)
            return {"review": review_id, "confirmado": True}

    @server.tool(annotations=_LEITURA)
    def status() -> Visao:
        """Visão geral: fases, status derivado, raias e agentes."""
        with _estado() as (con, _repo, _agent):
            # core.status devolve as chaves de `Visao`; o core não importa pydantic para tipá-lo
            return cast(Visao, core.status(con))

    @server.tool(annotations=_LEITURA)
    def agents() -> Online:
        """Agentes conectados agora (id, cliente, há quanto tempo, último sinal). Útil para saber se
        o revisor ou o implementador está de pé antes de pedir algo a ele."""
        with _estado() as (con, _repo, _agent):
            return {"online": core.agents_online(con)}


def _registrar_diagnostico(server: MCPServer) -> None:
    @server.tool(annotations=_LEITURA)
    def whoami() -> dict[str, Any]:
        """Quem sou eu para o ponte: agente, repositório, versão do código, se o servidor está
        desatualizado (reinicie a sessão) e as ferramentas que este servidor expõe."""
        with _estado() as (_con, repo, agent):
            return {
                "agente": agent, "repo": str(repo), "versao": _versao_do_codigo(),
                "iniciado_em": time.strftime("%H:%M:%S", time.localtime(_INICIO)),
                "codigo_mudou": _codigo_mudou(), "ferramentas": sorted(_FERRAMENTAS),
            }  # fmt: skip

    @server.tool(annotations=_LEITURA)
    def wait_for(what: Espera, timeout_s: int = 20) -> Resultado:
        """Espera (até `timeout_s`, no máximo 25) por `inbox` (veredito para mim), `fila` (trabalho
        novo para mim) ou `reviews` (review pendente para revisar). Devolve {achou, dados}. Se
        `achou` for falso, chame de novo: o limite é curto porque o cliente MCP corta chamadas
        longas (30 s). Só consulta; nunca renova reserva nem assume nada."""
        if what not in ("inbox", "fila", "reviews"):
            raise ToolError(
                _com_codigo("PARAMETER_INVALID", "what deve ser 'inbox', 'fila' ou 'reviews'")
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
    """Prompt e resources somente leitura. As ferramentas equivalentes continuam existindo: nem
    todo cliente MCP expõe prompts e resources."""

    @server.prompt(name="prime", description="A memória do projeto e o estado da fila.")
    def prime_prompt() -> str:
        with _estado() as (con, repo, _agent):
            return memoria.prime(con, repo)

    @server.resource("ponte://status", mime_type="application/json")
    def status_resource() -> str:
        """Visão geral: fases, status derivado, raias e agentes."""
        with _estado_de_leitura() as (con, _repo, _agent):
            return json.dumps(core.status(con), ensure_ascii=False)

    @server.resource("ponte://queue", mime_type="application/json")
    def fila_resource() -> str:
        """A fila do agente, só consulta: não renova reserva nem assume fase."""
        with _estado_de_leitura() as (con, repo, agent):
            fila = core.ready_work(con, agent, renovar=False, config=config.carregar(repo))
            return json.dumps(fila, ensure_ascii=False)

    @server.resource("ponte://phase/{phase_id}", mime_type="application/json")
    def fase_resource(phase_id: str) -> str:
        """A ficha da fase: escopo, instruções, status derivado e dependências abertas."""
        with _estado_de_leitura() as (con, _repo, _agent):
            return json.dumps(core.ficha_da_fase(con, phase_id), ensure_ascii=False)


def _registrar_memoria(server: MCPServer) -> None:
    @server.tool(annotations=_anota(idempotente=True))
    def remember(fact: str, tag: str | None = None) -> FatoGuardado:
        """Guarda um fato durável do projeto (decisão, preferência, armadilha) para as próximas
        sessões. Versionado em `.ponte/memoria.jsonl`; o mesmo fato dito duas vezes é um só."""
        with _estado() as (con, repo, agent):
            memoria.sincronizar(con, repo)
            mid = memoria.lembrar(con, fact, tag=tag, autor=agent)
            memoria.sincronizar(con, repo)
            return {"id": mid}

    @server.tool(annotations=_RENOVA)
    def prime() -> str:
        """A memória do projeto e o estado da fila: leia ao abrir uma sessão."""
        with _estado() as (con, repo, _agent):
            return memoria.prime(con, repo)


def _registrar_revisor(server: MCPServer) -> None:
    @server.tool(annotations=_LEITURA)
    def list_pending() -> Pendentes:
        """Reviews esperando revisor, com resumo, arquivos e stat (nunca o diff inteiro)."""
        with _estado() as (con, _repo, _agent):
            return {"reviews": core.list_pending(con)}

    @server.tool(annotations=_GRAVA)
    def claim_review(review_id: int) -> Assuncao:
        """Assume o review de forma atômica. Recusa se o revisor for o autor da fase."""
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
        """Veredito: `merged` (só vale se o head já estiver na base da fase), `changes_requested`
        (exige findings com file, line, problem, expected), `blocked` (exige notes) ou `approved`
        (passou: o autor é avisado e só falta o merge do dono, que fecha o ciclo com `merged`)."""
        with _estado() as (con, repo, agent):
            return core.submit_review(
                con, repo, agent, review_id, verdict, notes=notes, findings=findings
            )


def _registrar_admin(server: MCPServer) -> None:
    @server.tool(annotations=_anota(idempotente=True, destrutiva=True))  # sobrescreve a fase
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
        """Cadastra ou atualiza uma fase e as dependências dela. Não altera o estado da fase."""
        with _estado() as (con, _repo, _agent):
            core.upsert_phase(
                con, id, plan=plan, phase=phase, slug=slug, title=title,
                instructions=instructions, base_branch=base_branch, branch=branch,
                plan_path=plan_path, priority=priority, critical=critical, lane=lane,
                touches=touches or [], blocked_by=blocked_by or [],
            )  # fmt: skip
            return {"fase": id}


def main() -> None:
    if repo := os.environ.get("PONTE_REPO"):  # log persistente: o stderr do servidor some na sessão
        os.environ.setdefault(
            "PONTE_LOG_ARQUIVO",
            str(core.caminho_estado(Path(repo).resolve()).with_name("servidor.log")),
        )
    registrar(f"servidor MCP iniciado (agente {os.environ.get('PONTE_AGENT', '?')}, repo {repo})")
    criar_servidor().run("stdio")


if __name__ == "__main__":
    main()
