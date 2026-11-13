"""bifrost CLI: inspection, seed and the actions only the user takes (critical-phase go-ahead)."""

import argparse
import getpass
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bifrost import (
    conectar,
    core,
    docscheck,
    estado,
    guarda,
    memoria,
    mesclar,
    migrar,
    plano,
    specs,
    sync,
)
from bifrost import config as configuracao
from bifrost import init as inicio
from bifrost.log import registrar


def _terminal_interativo() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _confirmar_ok_humano(
    con: sqlite3.Connection,
    review_id: int,
    *,
    acao: str = "the critical merge",
    codigo: str = "BIFROST_ERROR",
) -> None:
    """`--user-ok` only counts when answered by a person at a terminal: it requires interactive
    stdin and stdout and a `y` at the prompt. It stops an agent that calls the CLI from a shell
    with no terminal; it is NOT a security boundary against whoever already has the same system
    user (README, §10)."""
    if not _terminal_interativo():
        raise core.ErroBifrost(
            f"{'' if codigo == 'BIFROST_ERROR' else f'[{codigo}] '}"
            "the user go-ahead requires an interactive terminal: run this command yourself, in "
            "the owner's terminal",
            codigo=codigo,
        )
    r = con.execute("SELECT phase_id FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise core.ErroBifrost(f"review {review_id} does not exist")
    resposta = input(f"Authorize {acao} of review {review_id} (phase {r[0]})? [y/N]: ")
    if resposta.strip().lower() not in ("y", "yes", "s", "sim"):
        raise core.ErroBifrost("not confirmed; nothing was stored")


def _usuario_do_sistema() -> str:
    try:
        return getpass.getuser()
    except KeyError, OSError:
        return "unknown"


_AVISAR = {
    "agent_connected",
    "agent_disconnected",
    "agent_lost",
    "review_requested",
    "review_decided",
}


def _frase(e: dict[str, Any]) -> str:
    """A readable line for an event, used in the terminal and in the notification."""
    d, quem, ref = e["data"], e["agent"], e["ref"]
    textos = {
        "agent_connected": f"{quem} connected",
        "agent_disconnected": f"{quem} disconnected",
        "agent_lost": f"{quem} lost session",
        "phase_started": f"{quem} started {ref}",
        "review_requested": f"{quem} requested review of {ref}",
        "review_claimed": f"{quem} claimed review of {ref}",
        "review_decided": f"{quem} decided {ref}: {d.get('verdict')}",
        "merge_confirmed": f"{quem} owner confirmed merge of {ref}",
    }
    return textos.get(e["kind"], f"{e['kind']} {quem or ''} {ref or ''}".strip())


def _notificar(titulo: str, texto: str) -> None:
    """Desktop notification (notify-send); without it, does nothing."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "bifrost", titulo, texto], check=False)


def _acompanhar(con: sqlite3.Connection, args: argparse.Namespace) -> None:
    ultimo = args.desde
    if ultimo is None:  # default: only what happens from now on
        linhas = core.eventos_desde(con, 0, 1_000_000)
        ultimo = linhas[-1]["id"] if linhas else 0
    while True:
        for e in core.eventos_desde(con, ultimo):
            ultimo = e["id"]
            hora = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
            print(f"{hora}  {_frase(e)}", flush=True)  # noqa: T201
            if args.notify and e["kind"] in _AVISAR:
                _notificar("bifrost", _frase(e))
        if args.uma_vez:
            return
        core.agents_online(
            con
        )  # sweeps lost sessions: emits `agent_lost` without depending on anyone
        time.sleep(args.intervalo)


def _esperar(
    con: sqlite3.Connection, args: argparse.Namespace, cfg: configuracao.Config | None
) -> Any:
    """Blocks until there is what the caller waits for and prints the finding (exit 0), or until
    time runs out (exit 2). Meant to run in the background: when it ends, whoever launched it is
    woken up. Read-only; never renews a claim nor takes anything."""
    if not args.reviews and not args.inbox and not args.ready:
        raise core.ErroBifrost(
            "say what to wait for: --reviews, --inbox AGENT and/or --ready AGENT"
        )
    limite = time.time() + args.timeout if args.timeout else None
    inicio = time.time()
    quer = [n for n, v in (("reviews", args.reviews), (f"inbox {args.inbox}", args.inbox),
                           (f"queue of {args.ready}", args.ready)) if v]  # fmt: skip
    registrar(
        f"wait: waiting for {', '.join(quer)} (polling every {args.intervalo}s; "
        f"{'no limit' if limite is None else f'limit {args.timeout}s'})"
    )
    ultimo_aviso = inicio
    while True:
        achado: dict[str, Any] = {}
        if args.reviews and (pendentes := core.list_pending(con)):
            achado["reviews_pendentes"] = pendentes
        if args.inbox and (msgs := core.inbox(con, args.inbox, renovar=False)):
            achado["inbox"] = {args.inbox: msgs}
        if args.ready and (
            fila := core.ready_work(con, args.ready, renovar=False, config=cfg)["fila"]
        ):
            achado["fila"] = {args.ready: fila}
        if achado:
            registrar(f"wait: found {', '.join(achado)} after {int(time.time() - inicio)}s")
            return achado
        if limite is not None and time.time() >= limite:
            registrar(f"wait: timed out ({int(time.time() - inicio)}s) with nothing new")
            raise _TempoEsgotado
        if time.time() - ultimo_aviso >= 60:
            ultimo_aviso = time.time()
            registrar(f"wait: nothing yet ({int(ultimo_aviso - inicio)}s of waiting)")
        time.sleep(args.intervalo)


class _TempoEsgotado(Exception):
    """`wait` reached the end of the time without finding anything (exit 2, not an error)."""


_CABECALHO_INDICE = "# Specs index\n\nGenerated by `bifrost plan index`; do not edit by hand.\n\n"


def _plano(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`plan sync`: the plan's fichas become the queue and the state goes back to the plan table."""
    cfg = configuracao.carregar(repo)
    if args.acao == "index":
        texto = plano.indice(con, Path(args.dir), config=cfg)
        if args.out:
            Path(args.out).write_text(_CABECALHO_INDICE + texto + "\n", encoding="utf-8")
            return {"indice": args.out}
        print(texto)  # noqa: T201
        return None
    specs = [Path(d) for d in args.specs or ()] or plano.descobrir_specs(Path(args.dir), cfg)
    registrar(
        f"plan {args.acao}: fichas from {args.dir}; specs from "
        f"{', '.join(str(s) for s in specs) if specs else '(no specs folder)'}"
    )
    fichas = plano.ler_fichas(Path(args.dir), specs, config=cfg)
    registrar(f"plan {args.acao}: {len(fichas)} units in the plan")
    if args.acao == "sync":
        ref = str(Path(args.plan)) if args.plan else "plano"
        apagadas: list[str] | None = None
        if args.prune:  # before the sync: the sync recreates the dependencies of what is left
            apagadas = plano.podar(con, fichas)
            registrar(f"plan sync: pruned {len(apagadas)} phases outside the plan {apagadas or ''}")
        resumo = plano.sincronizar(
            con,
            repo,
            fichas,
            base_branch=args.base_branch,
            plano=ref,
            comum=Path(args.dir) / cfg.comum,
            config=cfg,
        )
        if apagadas is not None:
            resumo["podadas"] = apagadas
        if args.plan:
            resumo["plano_atualizado"] = plano.gravar_tabela(
                Path(args.plan), plano.tabela(con, fichas)
            )
            registrar(
                f"plan sync: plan table {args.plan} "
                f"{'UPDATED' if resumo['plano_atualizado'] else 'unchanged'}"
            )
        return resumo
    texto: str = plano.tabela(con, fichas)
    print(texto)  # noqa: T201
    return None


def _memoria(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`remember`/`forget`/`prime`: the durable memory, mirrored in `.bifrost/memoria.jsonl`."""
    registrar(f"{args.comando}: syncing {repo / memoria.ARQUIVO} with the database")
    memoria.sincronizar(con, repo)
    if args.comando == "prime":
        print(memoria.prime(con, repo))  # noqa: T201
        return None
    if args.comando == "remember":
        mid = memoria.lembrar(con, args.texto, tag=args.tag, autor=os.environ.get("BIFROST_AGENT"))
    else:
        memoria.esquecer(con, args.id)
        mid = args.id
    memoria.sincronizar(con, repo)
    registrar(f"{args.comando}: fact {mid} stored and mirrored in {memoria.ARQUIVO}")
    return {"id": mid, "arquivo": str(memoria.ARQUIVO)}


def _leitura(con: sqlite3.Connection, args: argparse.Namespace) -> Any:
    match args.comando:
        case "status":
            return core.status(con)
        case "pending":
            return core.list_pending(con)
        case "agents":
            return core.agents_online(con)
        case _:
            _acompanhar(con, args)
            return None


def _repo(args: argparse.Namespace) -> Path:
    """`--repo`, `BIFROST_REPO` or the current directory's git repository (also in a worktree)."""
    repo = args.repo or os.environ.get("BIFROST_REPO")
    if repo:
        return Path(repo).resolve()
    raiz = conectar.raiz_do_repo(Path.cwd())
    if raiz is None:
        raise core.ErroBifrost(
            "could not find the repository: run inside it, use --repo or set BIFROST_REPO"
        )
    return raiz.resolve()


def _imprimir(dado: Any) -> None:
    print(json.dumps(dado, ensure_ascii=False, indent=2))  # noqa: T201


def _extras(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    match args.comando:
        case "liberar-rodada":
            return core.liberar_rodada(con, args.fase, args.n, config=configuracao.carregar(repo))
        case "abandon":
            return core.abandonar(con, args.fase, args.reason)
        case "stats":
            return _stats(con)
        case "merge":
            return _mesclar(con, repo, args)
        case _:
            return _estado(con, repo, args)


def _stats(con: sqlite3.Connection) -> Any:
    s = core.stats(con)
    cab = (
        f"{'agent':14} {'phases':>5} {'merged':>6} {'reviews':>7} {'returned':>8} {'ret/phase':>9}"
        "  BLOQ IMPORT MENOR"
    )
    print(cab)  # noqa: T201
    for nome, a in s.items():
        x = a["achados"]
        print(  # noqa: T201
            f"{nome:14} {a['fases']:>5} {a['mescladas']:>6} {a['reviews']:>7} {a['devolvidos']:>8} "
            f"{a['devolucoes_por_fase']:>9}  "
            f"{x['BLOQUEANTE']:>4} {x['IMPORTANTE']:>6} {x['MENOR']:>5}"
        )
    return None


def _mesclar(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost merge FASE`: runs the integration script of the APPROVED phase with the right
    review.

    Native (default, when neither `integrar` nor `--script` is set): see `bifrost/mesclar.py` and
    the `[merge]` table (checks, worktree, depois). Legacy script (config `integrar` or `--script`;
    the script does the whole merge itself; runs with cwd in the repo): three positional
    arguments, `$1` = phase suffix (the `fase` group of `branch_padrao`), `$2` = approved review
    id, `$3` = merge message. An exit code other than 0 is a failure.

    Legacy environment (besides `$1`..`$3`): `BIFROST_FASE`, `BIFROST_BRANCH` (stored in the
    database), `BIFROST_BASE_BRANCH` (stored in the database), `BIFROST_MERGE_CONFIRMADO`."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (args.fase,)).fetchone()
    if f is None:
        raise core.ErroBifrost(f"phase '{args.fase}' does not exist")
    st = core.status_da_fase(con, args.fase)
    if st != "APPROVED":
        raise core.ErroBifrost(f"phase {args.fase} is {st}; only APPROVED can be merged")
    r = con.execute(
        "SELECT id, criticality FROM reviews WHERE phase_id=? AND verdict='approved'"
        " ORDER BY id DESC LIMIT 1",
        (args.fase,),
    ).fetchone()
    if (f["critical"] or r["criticality"] == "critica") and not args.user_ok:
        raise core.ErroBifrost(
            "critical phase: the merge requires --user-ok (the owner's go-ahead)"
        )
    cfg = configuracao.carregar(repo)
    nativo = not args.script and cfg.integrar is None
    if nativo:
        mesclar.preparar(con, repo, args.fase)  # head == approved review, before asking the owner
        _confirmar_ok_humano(con, r["id"], acao="the merge", codigo="MERGE_NEEDS_OWNER")
        core._evento(  # pyright: ignore[reportPrivateUsage]
            con, "merge_confirmed", _usuario_do_sistema(), args.fase,
            review=r["id"], tty=_terminal_interativo(),
        )  # fmt: skip
        registrar(f"merge {args.fase}: native")
        return mesclar.mesclar_fase(con, repo, cfg, args.fase, mensagem=args.mensagem or "")
    m = re.fullmatch(cfg.branch_padrao, f["branch"])
    if m is None:
        raise core.ErroBifrost(
            f"branch {f['branch']!r} does not match branch_padrao = {cfg.branch_padrao!r}"
        )
    if args.script:
        script = Path(args.script)
    else:
        assert cfg.integrar is not None  # `nativo` is False without --script, so it is set
        script = repo / cfg.integrar
        if not script.resolve().is_relative_to(repo.resolve()):
            raise core.ErroBifrost(
                f"`integrar = {str(cfg.integrar)!r}` in {repo / configuracao.ARQUIVO} resolves to "
                f"{script.resolve()}, outside the repository; use a script inside the repo or "
                "--script"
            )
    msg = args.mensagem or f"merge: UT {f['phase']} {f['title']}"
    fase = m.group("fase")
    # Nobody merges but the owner: any phase needs a person answering `y` at a terminal.
    _confirmar_ok_humano(con, r["id"], acao="the merge", codigo="MERGE_NEEDS_OWNER")
    core._evento(  # pyright: ignore[reportPrivateUsage]
        con, "merge_confirmed", _usuario_do_sistema(), args.fase,
        review=r["id"], tty=_terminal_interativo(),
    )  # fmt: skip
    registrar(f"merge {args.fase}: {script.name} {fase} {r['id']}")
    env = {
        **os.environ,
        "BIFROST_MERGE_CONFIRMADO": f"{args.fase}:{r['id']}",
        "BIFROST_FASE": args.fase,
        "BIFROST_BRANCH": f["branch"],
        "BIFROST_BASE_BRANCH": f["base_branch"],
    }
    rc = subprocess.run(
        [str(script), fase, str(r["id"]), msg], cwd=repo, check=False, env=env
    ).returncode
    if rc != 0:
        raise core.ErroBifrost(f"the integration script {script.name} exited with code {rc}")
    return {"fase": args.fase, "review": r["id"], "merge": "ok"}


def _estado(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    arquivo = Path(args.arquivo) if args.arquivo else repo / estado.ARQUIVO
    if args.acao == "export":
        n = estado.exportar(con, arquivo)
        registrar(f"state: {n} rows written to {arquivo}")
        return {"linhas": n, "arquivo": str(arquivo)}
    novos = estado.importar(con, arquivo)
    registrar(f"state: imported from {arquivo}: {novos}")
    return novos


def _mescladas(args: argparse.Namespace, repo: Path) -> set[str]:
    """Ids das fases já mescladas no estado do bifrost; sem banco, nenhuma (não cria o banco)."""
    banco = Path(args.db or os.environ.get("BIFROST_DB") or core.caminho_estado(repo))
    if not banco.exists():
        return set()
    con = core.abrir(banco)
    try:
        return {r[0] for r in con.execute("SELECT id FROM phases WHERE merged_sha IS NOT NULL")}
    finally:
        con.close()


def _specs(args: argparse.Namespace) -> int:
    """`specs check`: checks fichas and specs; exit 1 if there is an error."""
    pastas = [Path(s) for s in args.specs] if args.specs else None
    repo = _repo(args)
    rel = specs.verificar(repo, Path(args.dir), pastas, _mescladas(args, repo))
    if args.json:
        _imprimir(specs.para_json(rel))
    else:
        for p in rel.problemas:
            rotulo = {"erro": "error", "aviso": "warning"}[p.nivel]
            print(f"{rotulo}: {p.mensagem}")  # noqa: T201
        print(f"{rel.unidades} specs, {rel.erros} errors, {rel.avisos} warnings")  # noqa: T201
    return rel.codigo()


def _docs(args: argparse.Namespace) -> int:
    """`docs check`: validates the plan documents by kind; read-only. Exit 1 on an error (or on a
    warning with --strict)."""
    repo = _repo(args)
    caminhos = [Path(c) for c in args.caminhos]
    rel = docscheck.verificar(repo, caminhos, estrito=args.strict, mescladas=_mescladas(args, repo))
    if args.json:
        _imprimir(docscheck.para_json(rel))
    else:
        for linha in docscheck.linhas(rel):
            print(linha)  # noqa: T201
    return rel.codigo(estrito=args.strict)


def _executar(args: argparse.Namespace) -> Any:  # noqa: C901
    repo = _repo(args)
    con = core.abrir(args.db or os.environ.get("BIFROST_DB") or core.caminho_estado(repo))
    try:
        match args.comando:
            case "status" | "pending" | "agents" | "watch":
                return _leitura(con, args)
            case "guard":
                guarda.verificar(con, Path.cwd(), configuracao.carregar(repo))
                return None
            case "wait":
                return _esperar(con, args, configuracao.carregar(repo) if args.ready else None)
            case "plan" | "remember" | "forget" | "prime":
                return (_plano if args.comando == "plan" else _memoria)(con, repo, args)
            case "liberar-rodada" | "abandon" | "stats" | "merge" | "state":
                return _extras(con, repo, args)
            case "seed":
                fases = json.loads(Path(args.arquivo).read_text())["fases"]
                return core.semear(con, repo, fases, fetch=not args.sem_fetch)
            case "export":
                linhas = core.exportar(con)
                texto = "\n".join(json.dumps(x, ensure_ascii=False) for x in linhas) + "\n"
                if args.out:
                    Path(args.out).write_text(texto)
                    return {"exportadas": len(linhas), "arquivo": args.out}
                sys.stdout.write(texto)
                return None
            case "claim":
                core.claim_review(con, args.agent, args.review)
                return {"review": args.review, "assumido_por": args.agent}
            case "submit":
                findings = json.loads(args.findings) if args.findings else None
                if args.user_ok:
                    _confirmar_ok_humano(con, args.review)
                return core.submit_review(
                    con, repo, args.agent, args.review, args.verdict, notes=args.notes,
                    findings=findings, user_ok=args.user_ok, fetch=not args.sem_fetch,
                )  # fmt: skip
            case _:
                raise core.ErroBifrost(f"unknown command: {args.comando}")
    finally:
        con.close()


_MARCA = {"conectado": "ok ", "ja_conectado": "ok ", "simulado": "-> ", "removido": "ok "}


def _repo_ou_git(args: argparse.Namespace) -> Path:
    return _repo(args)


def _clientes(args: argparse.Namespace) -> list[str]:
    return args.client or conectar.detectar()


def _imprimir_resultados(resultados: list[conectar.Resultado]) -> int:
    texto = {
        "conectado": "connected", "ja_conectado": "already connected", "simulado": "simulated",
        "removido": "removed", "sem_registro": "was not registered", "ausente": "not installed",
        "falhou": "FAILED",
    }  # fmt: skip
    for r in resultados:
        marca = _MARCA.get(r.acao, "-- " if r.acao != "falhou" else "XX ")
        print(f"{marca}{r.cliente:7} {texto[r.acao]}  {r.detalhe}".rstrip())  # noqa: T201
        for cmd in r.comandos:
            print(f"      {cmd}")  # noqa: T201
    return 1 if any(r.acao == "falhou" for r in resultados) else 0


def _gerenciar(args: argparse.Namespace) -> int:
    """connect, disconnect and doctor: they talk to the clients, not to the database."""
    repo = _repo_ou_git(args)
    if args.comando == "disconnect":
        return _imprimir_resultados(conectar.desconectar(repo, _clientes(args)))
    if args.comando == "connect":
        clientes = _clientes(args)
        if not clientes:
            raise core.ErroBifrost("no MCP client found (claude, agy, gemini, codex)")
        try:
            resultados = conectar.conectar(
                repo, clientes, agente=args.agent, simular=args.dry_run, forcar=args.force
            )
        except ValueError as e:
            raise core.ErroBifrost(str(e)) from e
        return _imprimir_resultados(resultados)
    banco = Path(args.db or os.environ.get("BIFROST_DB") or core.caminho_estado(repo))
    if args.reparar and banco.exists():
        con = core.abrir(banco)
        try:
            for fid, ids in core.reparar_reviews_abertos(con).items():
                print(f"repaired {fid}: reviews {ids} marked SUPERSEDED")  # noqa: T201
        finally:
            con.close()
    verificacoes = conectar.diagnosticar(repo, caminho_db=banco)
    verificacoes += _verificar_sync(repo, banco)
    verificacoes += _verificar_legado(repo)
    if args.sondar:
        verificacoes.append(conectar.sondar_servidor(repo, banco=banco))
    for v in verificacoes:
        marca = "!!" if v.ok and v.aviso else "ok" if v.ok else "XX"
        print(f"{marca}  {v.nome:22} {v.detalhe}")  # noqa: T201
        if not v.ok and v.dica:
            print(f"      -> {v.dica}")  # noqa: T201
    return 0 if all(v.ok for v in verificacoes) else 1


def _destino_sync(
    repo: Path, cfg: configuracao.Config
) -> tuple[configuracao.SyncCfg, sync.Destino]:
    if cfg.sync is None:
        raise core.ErroBifrost(
            "no [sync] table in .bifrost/config.toml (add `[sync]` with a `destino`)",
            codigo="SYNC_NOT_CONFIGURED",
        )
    return cfg.sync, sync.abrir_destino(cfg.sync, sync.chave_do_repo(repo, cfg.sync))


def _banco_de(args: argparse.Namespace, repo: Path) -> Path:
    return Path(args.db or os.environ.get("BIFROST_DB") or core.caminho_estado(repo))


def _sincronizar(args: argparse.Namespace) -> Any:
    """`sync status|push|pull`: no `core.abrir` here, because `pull` replaces the database file."""
    repo = _repo(args)
    cfg, destino = _destino_sync(repo, configuracao.carregar(repo))
    banco = _banco_de(args, repo)
    match args.acao:
        case "status":
            return sync.status(banco, destino)
        case "push":
            return sync.push(banco, destino, reter=cfg.reter, forcar=args.forcar)
        case _:
            return sync.pull(banco, destino, forcar=args.forcar)


def _verificar_sync(repo: Path, banco: Path) -> list[conectar.Verificacao]:
    """Doctor's `sync` check: only when `[sync]` is configured; never raises."""
    try:
        cfg = configuracao.carregar(repo)
        if cfg.sync is None:
            return []
        sincronia, destino = _destino_sync(repo, cfg)
        if not banco.is_file():
            return [conectar.Verificacao("sync", True, "no local database yet", "bifrost sync pull",
                                         aviso=True)]  # fmt: skip
        return [sync.verificar(banco, destino, sincronia)]
    except core.ErroBifrost as e:
        return [conectar.Verificacao("sync", False, str(e)[:200])]


def _iniciar(args: argparse.Namespace) -> int:
    """init: only writes inside the target repository (`--repo`, default the current directory)."""
    resultado = inicio.iniciar(
        Path(args.repo or os.environ.get("BIFROST_REPO") or ".").resolve(), forcar=args.force
    )
    for aviso in resultado.avisos:
        print(f"warning: {aviso}", file=sys.stderr)  # noqa: T201
    situacao = "created" if resultado.config_criada else "already exists (use --force to redo it)"
    print(f"{situacao}: {configuracao.ARQUIVO}")  # noqa: T201
    if resultado.gitignore_alterado:
        print(f".gitignore: added {inicio.LINHA_IGNORADA}")  # noqa: T201
    print(  # noqa: T201
        "\nNext steps:\n"
        "  1. bifrost connect                  # registers bifrost in the installed MCP clients\n"
        "  2. bifrost plan sync <fichas-dir> --plan <plan.md> --base-branch <integration>\n"
        "                                    # builds the queue from the ut-*.md fichas\n"
        "  3. bifrost doctor                   # checks the installation and the registrations"
    )
    return 0


def _migrar(args: argparse.Namespace) -> int:
    """migrate: no `core.abrir` here, because opening would create the new, empty database."""
    repo = _repo(args)
    passos = migrar.migrar(repo, simular=args.dry_run)
    marca = {"migrado": "ok ", "simulado": "-> ", "nada": "-- ", "aviso": "!! ", "falhou": "XX "}
    texto = {"migrado": "migrated", "simulado": "would migrate", "nada": "nothing to do",
             "aviso": "WARNING", "falhou": "FAILED"}  # fmt: skip
    for p in passos:
        print(f"{marca[p.acao]}{p.nome:22} {texto[p.acao]}  {p.detalhe}".rstrip())  # noqa: T201
    return 1 if any(p.acao == "falhou" for p in passos) else 0


def _verificar_legado(repo: Path) -> list[conectar.Verificacao]:
    """Doctor's check for what is still under the tool's old name; silent when there is none."""
    sobras = migrar.pendente(repo)
    if not sobras:
        return []
    return [
        conectar.Verificacao(
            "old name (ponte)", False, f"not migrated: {', '.join(sobras)}"[:200], "bifrost migrate"
        )
    ]


def _instalar_hook(args: argparse.Namespace) -> int:
    repo = Path(args.repo or os.environ.get("BIFROST_REPO") or ".").resolve()
    hook, mudou = guarda.instalar_hook(repo)
    print(f"{'installed' if mudou else 'already installed'}: {hook}")  # noqa: T201
    return 0


def montar_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="bifrost", description=__doc__)
    p.add_argument("--repo", help="target repository (or BIFROST_REPO)")
    p.add_argument("--db", help="SQLite database (or BIFROST_DB)")
    sub = p.add_subparsers(dest="comando", required=True)
    ini = sub.add_parser(
        "init", help="prepares the repository: .bifrost/config.toml and .gitignore"
    )
    ini.add_argument("--force", action="store_true", help="redoes the existing config.toml")
    mg = sub.add_parser(
        "migrate", help="carries the repository over from the tool's old name (ponte)"
    )
    mg.add_argument("--dry-run", action="store_true", help="only shows what would be migrated")
    sub.add_parser("guard", help="pre-commit: refuses a staged file outside the phase's `touches`")
    sub.add_parser("install-hook", help="writes .git/hooks/pre-commit calling `bifrost guard`")
    sub.add_parser("status", help="phases and derived status")
    sub.add_parser("pending", help="reviews waiting for a reviewer")
    sub.add_parser("agents", help="agents connected right now")
    pl = sub.add_parser(
        "plan",
        help="the plan as the source of the queue (fichas with front matter; default fichas_glob)",
    )
    pl.add_argument(
        "acao",
        choices=("sync", "show", "index"),
        help="sync: fichas -> queue and state -> plan; index: index of all the specs",
    )
    pl.add_argument("dir", help="fichas directory (`fichas_glob`); for `index`, the specs root")
    pl.add_argument(
        "--specs",
        action="append",
        help="specs folder (`specs_glob`), repeatable: they override the ficha",
    )
    pl.add_argument(
        "--prune", action="store_true",
        help="`sync` only: deletes the phases that left the plan (no merge, review or claim)",
    )  # fmt: skip
    pl.add_argument("--out", help="`index` only: file to write the index to")
    pl.add_argument("--plan", help="plan file with the queue markers (writes the table)")
    pl.add_argument("--base-branch", default="main", help="integration branch of the phases")
    sp = sub.add_parser("specs", help="checks fichas and specs (fields, graph, project rules)")
    sp_sub = sp.add_subparsers(dest="acao_specs", required=True)
    ck = sp_sub.add_parser("check", help="lists the problems; exit 1 if there is an error")
    ck.add_argument("dir", nargs="?", default=".", help="directory of the fichas (ut-*.md)")
    ck.add_argument("--specs", action="append", help="specs folder (SPEC-*.md), repeatable")
    ck.add_argument("--json", action="store_true", help="prints the result as JSON")
    dc = sub.add_parser(
        "docs", help="checks plans, units, specs, decisions and runbooks (front matter, links)"
    )
    dc_sub = dc.add_subparsers(dest="acao_docs", required=True)
    dk = dc_sub.add_parser("check", help="lists the findings; exit 1 on an error (read-only)")
    dk.add_argument("caminhos", nargs="*", help="files or folders; default: the [docs] globs")
    dk.add_argument("--strict", action="store_true", help="warnings also fail (exit 1)")
    dk.add_argument("--json", action="store_true", help="prints the result as JSON")
    lr = sub.add_parser("liberar-rodada", help="allows more returns on a phase that hit the limit")
    lr.add_argument("fase")
    lr.add_argument("--n", type=int, default=1)
    ab = sub.add_parser(
        "abandon", help="takes a phase out of the plan for good (DROPPED): no review, no merge"
    )
    ab.add_argument("fase")
    ab.add_argument("--reason", required=True, help="why the phase leaves the plan")
    sub.add_parser("stats", help="numbers per agent: phases, returns, findings by severity")
    mg = sub.add_parser(
        "merge",
        help="merges the APPROVED phase (native; `integrar`/--script = legacy script)",
    )
    mg.add_argument("fase")
    mg.add_argument(
        "--script",
        help="LEGACY integration script (replaces the native merge; also the `integrar` key)",
    )
    mg.add_argument("--mensagem")
    mg.add_argument("--user-ok", action="store_true", help="owner's go-ahead for a critical phase")
    stt = sub.add_parser(
        "state", help="mirror of the state in .bifrost/estado.jsonl (to resume on another PC)"
    )
    stt.add_argument("acao", choices=("export", "import"))
    stt.add_argument("--arquivo")
    sy = sub.add_parser(
        "sync", help="backup/sync of the state database (needs [sync] in the config)"
    )
    sy.add_argument("acao", choices=("status", "push", "pull"))
    sy.add_argument(
        "--forcar", action="store_true", help="ignore the divergence guard (single-writer rule)"
    )
    rm = sub.add_parser("remember", help="stores a durable project fact")
    rm.add_argument("texto")
    rm.add_argument("--tag", help="groups the fact in `prime` (e.g. decisao, preferencia)")
    fg = sub.add_parser("forget", help="deletes a fact (the id shows in `prime`)")
    fg.add_argument("id")
    sub.add_parser("prime", help="prints the memory and the queue state to open a session")
    cx = sub.add_parser("connect", help="registers bifrost in the installed MCP clients")
    cx.add_argument("--client", action="append", choices=conectar.CLIENTES, help="repeatable")
    cx.add_argument("--agent", help="agent id (only with a single --client; default per client)")
    cx.add_argument(
        "--dry-run", action="store_true", help="shows the commands without running them"
    )
    cx.add_argument(
        "--force",
        action="store_true",
        help="redoes the registration even if it is already identical",
    )
    dx = sub.add_parser("disconnect", help="removes bifrost's registration from the clients")
    dx.add_argument("--client", action="append", choices=conectar.CLIENTES, help="repeatable")
    dg = sub.add_parser("doctor", help="diagnoses the installation and the registrations")
    dg.add_argument(
        "--reparar",
        action="store_true",
        help="phases with more than 1 open review: marks the older ones SUPERSEDED (keeps history)",
    )
    dg.add_argument(
        "--sondar", action="store_true", help="starts the server and does the MCP handshake"
    )
    esp = sub.add_parser(
        "wait",
        help="waits for a pending review and/or a verdict in the inbox; exit 0 found, 2 timed out",
    )
    esp.add_argument(
        "--reviews", action="store_true", help="waits for a pending review needing a reviewer"
    )
    esp.add_argument("--inbox", metavar="AGENT", help="waits for a verdict in that agent's inbox")
    esp.add_argument("--ready", metavar="AGENT", help="waits for new work in that agent's queue")
    esp.add_argument("--timeout", type=float, default=0, help="seconds (0 = no limit)")
    esp.add_argument("--intervalo", type=float, default=2.0, help="seconds between polls")
    w = sub.add_parser("watch", help="follows events (connections, reviews); Ctrl+C exits")
    w.add_argument("--notify", action="store_true", help="notifies through notify-send")
    w.add_argument(
        "--desde", type=int, help="id of the last event already seen (default: only the new ones)"
    )
    w.add_argument("--intervalo", type=float, default=2.0, help="seconds between polls")
    w.add_argument(
        "--uma-vez", action="store_true", help="prints what there is and exits (for tests)"
    )
    s = sub.add_parser(
        "seed", help="registers the phases of a JSON and verifies the already merged ones"
    )
    s.add_argument("arquivo")
    s.add_argument("--sem-fetch", action="store_true", help="do not fetch origin before verifying")
    e = sub.add_parser("export", help="graph as JSONL")
    e.add_argument("--out")
    c = sub.add_parser("claim", help="claims a review")
    c.add_argument("review", type=int)
    c.add_argument("--agent", required=True)
    v = sub.add_parser("submit", help="verdict (use --user-ok for a critical phase)")
    v.add_argument("review", type=int)
    v.add_argument("--agent", required=True)
    v.add_argument("--verdict", required=True)
    v.add_argument("--notes", default="")
    v.add_argument("--findings", help="JSON: list of {file, line, problem, expected}")
    v.add_argument(
        "--user-ok",
        action="store_true",
        help="the user authorizes the critical merge (asks for confirmation)",
    )
    v.add_argument("--sem-fetch", action="store_true")
    return p


# Commands that never open the state database.
_SEM_BANCO = {
    "install-hook": _instalar_hook,
    "init": _iniciar,
    "migrate": _migrar,
    "specs": _specs,
    "docs": _docs,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = montar_parser().parse_args(argv)
    try:
        if args.comando in _SEM_BANCO:
            return _SEM_BANCO[args.comando](args)
        if args.comando == "sync":
            _imprimir(_sincronizar(args))
            return 0
        if args.comando in ("connect", "disconnect", "doctor"):
            return _gerenciar(args)
        resultado = _executar(args)
    except _TempoEsgotado:
        print("bifrost: timed out with nothing new", file=sys.stderr)  # noqa: T201
        return 2
    except core.ErroBifrost as e:
        print(f"bifrost: {e}", file=sys.stderr)  # noqa: T201
        return 1
    if resultado is not None:
        _imprimir(resultado)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
