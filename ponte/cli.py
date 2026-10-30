"""CLI do ponte: inspeção, seed e as ações que só o usuário faz (ok de fase crítica)."""

import argparse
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

from ponte import conectar, core, estado, guarda, memoria, plano
from ponte import config as configuracao
from ponte import init as inicio
from ponte.log import registrar


def _terminal_interativo() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _confirmar_ok_humano(con: sqlite3.Connection, review_id: int) -> None:
    """O `--user-ok` só vale digitado por uma pessoa num terminal: exige stdin e stdout interativos
    e que a pessoa digite o id da fase. Barra o agente que chama a CLI por um shell sem terminal;
    NÃO é fronteira de segurança contra quem já tem o mesmo usuário do sistema (README, §10)."""
    if not _terminal_interativo():
        raise core.ErroPonte(
            "o ok do usuário exige um terminal interativo: rode este comando você mesmo"
        )
    r = con.execute("SELECT phase_id FROM reviews WHERE id=?", (review_id,)).fetchone()
    if r is None:
        raise core.ErroPonte(f"review {review_id} não existe")
    digitado = input(
        f"Autoriza o merge crítico do review {review_id}? Digite o id da fase ({r[0]}): "
    )
    if digitado.strip() != r[0]:
        raise core.ErroPonte("a confirmação não confere com a fase; nada foi gravado")


_AVISAR = {
    "agent_connected",
    "agent_disconnected",
    "agent_lost",
    "review_requested",
    "review_decided",
}


def _frase(e: dict[str, Any]) -> str:
    """Uma linha legível para um evento, usada no terminal e na notificação."""
    d, quem, ref = e["data"], e["agent"], e["ref"]
    textos = {
        "agent_connected": f"{quem} conectou",
        "agent_disconnected": f"{quem} desconectou",
        "agent_lost": f"{quem} sumiu (sessão perdida)",
        "phase_started": f"{quem} iniciou {ref}",
        "review_requested": f"{quem} pediu review de {ref}",
        "review_claimed": f"{quem} assumiu o review de {ref}",
        "review_decided": f"{quem} decidiu {ref}: {d.get('verdict')}",
    }
    return textos.get(e["kind"], f"{e['kind']} {quem or ''} {ref or ''}".strip())


def _notificar(titulo: str, texto: str) -> None:
    """Notificação de desktop (notify-send); sem ele, não faz nada."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "ponte", titulo, texto], check=False)


def _acompanhar(con: sqlite3.Connection, args: argparse.Namespace) -> None:
    ultimo = args.desde
    if ultimo is None:  # padrão: só o que acontecer daqui para a frente
        linhas = core.eventos_desde(con, 0, 1_000_000)
        ultimo = linhas[-1]["id"] if linhas else 0
    while True:
        for e in core.eventos_desde(con, ultimo):
            ultimo = e["id"]
            hora = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
            print(f"{hora}  {_frase(e)}", flush=True)  # noqa: T201
            if args.notify and e["kind"] in _AVISAR:
                _notificar("ponte", _frase(e))
        if args.uma_vez:
            return
        core.agents_online(con)  # varre sessões perdidas: gera `agent_lost` sem depender de alguém
        time.sleep(args.intervalo)


def _esperar(
    con: sqlite3.Connection, args: argparse.Namespace, cfg: configuracao.Config | None
) -> Any:
    """Bloqueia até haver o que o chamador espera e imprime o achado (saída 0), ou até o tempo
    acabar (saída 2). Pensado para rodar em segundo plano: quando termina, quem o lançou é acordado.
    Só consulta; nunca renova reserva nem assume nada."""
    if not args.reviews and not args.inbox and not args.ready:
        raise core.ErroPonte("diga o que esperar: --reviews, --inbox AGENTE e/ou --ready AGENTE")
    limite = time.time() + args.timeout if args.timeout else None
    inicio = time.time()
    quer = [n for n, v in (("reviews", args.reviews), (f"inbox {args.inbox}", args.inbox),
                           (f"fila de {args.ready}", args.ready)) if v]  # fmt: skip
    registrar(
        f"wait: esperando {', '.join(quer)} (consulta a cada {args.intervalo}s; "
        f"{'sem limite' if limite is None else f'limite {args.timeout}s'})"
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
            registrar(f"wait: achou {', '.join(achado)} depois de {int(time.time() - inicio)}s")
            return achado
        if limite is not None and time.time() >= limite:
            registrar(f"wait: tempo esgotado ({int(time.time() - inicio)}s) sem novidade")
            raise _TempoEsgotado
        if time.time() - ultimo_aviso >= 60:
            ultimo_aviso = time.time()
            registrar(f"wait: nada ainda ({int(ultimo_aviso - inicio)}s de espera)")
        time.sleep(args.intervalo)


class _TempoEsgotado(Exception):
    """O `wait` chegou ao fim do tempo sem achar nada (saída 2, não é erro)."""


_CABECALHO_INDICE = "# Índice de specs\n\nGerado por `ponte plan index`; não edite à mão.\n\n"


def _plano(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`plan sync`: as fichas do plano viram a fila e o estado volta para a tabela do plano."""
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
        f"plan {args.acao}: fichas de {args.dir}; specs de "
        f"{', '.join(str(s) for s in specs) if specs else '(nenhuma pasta de specs)'}"
    )
    fichas = plano.ler_fichas(Path(args.dir), specs, config=cfg)
    registrar(f"plan {args.acao}: {len(fichas)} unidades no plano")
    if args.acao == "sync":
        ref = str(Path(args.plan)) if args.plan else "plano"
        if args.prune:  # antes do sync: o sync recria as dependências do que sobrou
            apagadas = plano.podar(con, fichas)
            registrar(f"plan sync: podadas {len(apagadas)} fases fora do plano {apagadas or ''}")
        resumo = plano.sincronizar(
            con,
            repo,
            fichas,
            base_branch=args.base_branch,
            plano=ref,
            comum=Path(args.dir) / cfg.comum,
            config=cfg,
        )
        if args.prune:
            resumo["podadas"] = apagadas
        if args.plan:
            resumo["plano_atualizado"] = plano.gravar_tabela(
                Path(args.plan), plano.tabela(con, fichas)
            )
            registrar(
                f"plan sync: tabela do plano {args.plan} "
                f"{'ATUALIZADA' if resumo['plano_atualizado'] else 'sem mudança'}"
            )
        return resumo
    texto: str = plano.tabela(con, fichas)
    print(texto)  # noqa: T201
    return None


def _memoria(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`remember`/`forget`/`prime`: a memória durável, espelhada em `.ponte/memoria.jsonl`."""
    registrar(f"{args.comando}: sincronizando {repo / memoria.ARQUIVO} com o banco")
    memoria.sincronizar(con, repo)
    if args.comando == "prime":
        print(memoria.prime(con, repo))  # noqa: T201
        return None
    if args.comando == "remember":
        mid = memoria.lembrar(con, args.texto, tag=args.tag, autor=os.environ.get("PONTE_AGENT"))
    else:
        memoria.esquecer(con, args.id)
        mid = args.id
    memoria.sincronizar(con, repo)
    registrar(f"{args.comando}: fato {mid} gravado e espelhado em {memoria.ARQUIVO}")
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
    """`--repo`, `PONTE_REPO` ou o repositório git do diretório atual (também num worktree)."""
    repo = args.repo or os.environ.get("PONTE_REPO")
    if repo:
        return Path(repo).resolve()
    raiz = conectar.raiz_do_repo(Path.cwd())
    if raiz is None:
        raise core.ErroPonte(
            "não achei o repositório: rode dentro dele, use --repo ou defina PONTE_REPO"
        )
    return raiz.resolve()


def _imprimir(dado: Any) -> None:
    print(json.dumps(dado, ensure_ascii=False, indent=2))  # noqa: T201


def _extras(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    match args.comando:
        case "liberar-rodada":
            return core.liberar_rodada(con, args.fase, args.n, config=configuracao.carregar(repo))
        case "stats":
            return _stats(con)
        case "merge":
            return _mesclar(con, repo, args)
        case _:
            return _estado(con, repo, args)


def _stats(con: sqlite3.Connection) -> Any:
    s = core.stats(con)
    cab = (
        f"{'agente':14} {'fases':>5} {'mesc.':>5} {'reviews':>7} {'devolv.':>7} {'dev/fase':>8}"
        "  BLOQ IMPORT MENOR"
    )
    print(cab)  # noqa: T201
    for nome, a in s.items():
        x = a["achados"]
        print(  # noqa: T201
            f"{nome:14} {a['fases']:>5} {a['mescladas']:>5} {a['reviews']:>7} {a['devolvidos']:>7} "
            f"{a['devolucoes_por_fase']:>8}  "
            f"{x['BLOQUEANTE']:>4} {x['IMPORTANTE']:>6} {x['MENOR']:>5}"
        )
    return None


def _mesclar(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`ponte merge FASE`: roda o script de integração da fase APROVADA com o review certo.

    Contrato do script (config `integrar` ou `--script`; roda com cwd no repo): três argumentos
    posicionais, `$1` = sufixo da fase (grupo `fase` de `branch_padrao`), `$2` = id do review
    aprovado, `$3` = mensagem do merge. Código de saída diferente de 0 é falha."""
    f = con.execute("SELECT * FROM phases WHERE id=?", (args.fase,)).fetchone()
    if f is None:
        raise core.ErroPonte(f"fase '{args.fase}' não existe")
    st = core.status_da_fase(con, args.fase)
    if st != "APPROVED":
        raise core.ErroPonte(f"a fase {args.fase} está {st}; só APPROVED pode ser mesclada")
    r = con.execute(
        "SELECT id, criticality FROM reviews WHERE phase_id=? AND verdict='approved'"
        " ORDER BY id DESC LIMIT 1",
        (args.fase,),
    ).fetchone()
    if f["critical"] or r["criticality"] == "critica":
        if not args.user_ok:
            raise core.ErroPonte("fase crítica: o merge exige --user-ok (o OK do dono)")
        # --user-ok é a intenção; quem autoriza é o dono, digitando no terminal
        _confirmar_ok_humano(con, r["id"])
    cfg = configuracao.carregar(repo)
    m = re.fullmatch(cfg.branch_padrao, f["branch"])
    if m is None:
        raise core.ErroPonte(
            f"branch {f['branch']!r} fora do padrão branch_padrao = {cfg.branch_padrao!r}"
        )
    if args.script:
        script = Path(args.script)
    elif cfg.integrar is not None:
        script = repo / cfg.integrar
        if not script.resolve().is_relative_to(repo.resolve()):
            raise core.ErroPonte(
                f"`integrar = {str(cfg.integrar)!r}` em {repo / configuracao.ARQUIVO} resolve para "
                f"{script.resolve()}, fora do repositório; use um script dentro do repo ou --script"
            )
    else:
        raise core.ErroPonte(
            'não sei qual script integra a fase: defina `integrar = "caminho/do/script"` em '
            f"{repo / configuracao.ARQUIVO} (caminho relativo ao repo) ou passe --script"
        )
    msg = args.mensagem or f"merge: UT {f['phase']} {f['title']}"
    fase = m.group("fase")
    registrar(f"merge {args.fase}: {script.name} {fase} {r['id']}")
    rc = subprocess.run([str(script), fase, str(r["id"]), msg], cwd=repo, check=False).returncode
    if rc != 0:
        raise core.ErroPonte(f"o script de integração {script.name} terminou com código {rc}")
    return {"fase": args.fase, "review": r["id"], "merge": "ok"}


def _estado(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    arquivo = Path(args.arquivo) if args.arquivo else repo / estado.ARQUIVO
    if args.acao == "export":
        n = estado.exportar(con, arquivo)
        registrar(f"state: {n} linhas gravadas em {arquivo}")
        return {"linhas": n, "arquivo": str(arquivo)}
    novos = estado.importar(con, arquivo)
    registrar(f"state: importado de {arquivo}: {novos}")
    return novos


def _servicos(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """plan e memória: comandos que trabalham sobre o banco e o repositório."""
    return (_plano if args.comando == "plan" else _memoria)(con, repo, args)


def _executar(args: argparse.Namespace) -> Any:  # noqa: C901
    repo = _repo(args)
    con = core.abrir(args.db or os.environ.get("PONTE_DB") or core.caminho_estado(repo))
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
            case "liberar-rodada" | "stats" | "merge" | "state":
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
                raise core.ErroPonte(f"comando desconhecido: {args.comando}")
    finally:
        con.close()


_MARCA = {"conectado": "ok ", "ja_conectado": "ok ", "simulado": "-> ", "removido": "ok "}


def _repo_ou_git(args: argparse.Namespace) -> Path:
    return _repo(args)


def _clientes(args: argparse.Namespace) -> list[str]:
    return args.client or conectar.detectar()


def _imprimir_resultados(resultados: list[conectar.Resultado]) -> int:
    texto = {
        "conectado": "conectado", "ja_conectado": "já estava conectado", "simulado": "simulado",
        "removido": "removido", "sem_registro": "não tinha registro", "ausente": "não instalado",
        "falhou": "FALHOU",
    }  # fmt: skip
    for r in resultados:
        marca = _MARCA.get(r.acao, "-- " if r.acao != "falhou" else "XX ")
        print(f"{marca}{r.cliente:7} {texto[r.acao]}  {r.detalhe}".rstrip())  # noqa: T201
        for cmd in r.comandos:
            print(f"      {cmd}")  # noqa: T201
    return 1 if any(r.acao == "falhou" for r in resultados) else 0


def _gerenciar(args: argparse.Namespace) -> int:
    """connect, disconnect e doctor: falam com os clientes, não com o banco."""
    repo = _repo_ou_git(args)
    if args.comando == "disconnect":
        return _imprimir_resultados(conectar.desconectar(repo, _clientes(args)))
    if args.comando == "connect":
        clientes = _clientes(args)
        if not clientes:
            raise core.ErroPonte("nenhum cliente MCP encontrado (claude, agy, gemini, codex)")
        try:
            resultados = conectar.conectar(
                repo, clientes, agente=args.agent, simular=args.dry_run, forcar=args.force
            )
        except ValueError as e:
            raise core.ErroPonte(str(e)) from e
        return _imprimir_resultados(resultados)
    banco = Path(args.db or os.environ.get("PONTE_DB") or core.caminho_estado(repo))
    verificacoes = conectar.diagnosticar(repo, caminho_db=banco)
    if args.sondar:
        verificacoes.append(conectar.sondar_servidor(repo, banco=banco))
    for v in verificacoes:
        print(f"{'ok' if v.ok else 'XX'}  {v.nome:22} {v.detalhe}")  # noqa: T201
        if not v.ok and v.dica:
            print(f"      -> {v.dica}")  # noqa: T201
    return 0 if all(v.ok for v in verificacoes) else 1


def _iniciar(args: argparse.Namespace) -> int:
    """init: só escreve dentro do repositório alvo (`--repo`, padrão o diretório atual)."""
    resultado = inicio.iniciar(
        Path(args.repo or os.environ.get("PONTE_REPO") or ".").resolve(), forcar=args.force
    )
    for aviso in resultado.avisos:
        print(f"aviso: {aviso}", file=sys.stderr)  # noqa: T201
    situacao = "criado" if resultado.config_criada else "já existe (use --force para refazer)"
    print(f"{situacao}: {configuracao.ARQUIVO}")  # noqa: T201
    if resultado.gitignore_alterado:
        print(f".gitignore: acrescentado {inicio.LINHA_IGNORADA}")  # noqa: T201
    print(  # noqa: T201
        "\nPróximos passos:\n"
        "  1. ponte connect                  # registra o ponte nos clientes MCP instalados\n"
        "  2. ponte plan sync <dir-fichas> --plan <plano.md> --base-branch <integração>\n"
        "                                    # cria a fila a partir das fichas ut-*.md\n"
        "  3. ponte doctor                   # confere a instalação e os registros"
    )
    return 0


def _instalar_hook(args: argparse.Namespace) -> int:
    repo = Path(args.repo or os.environ.get("PONTE_REPO") or ".").resolve()
    hook, mudou = guarda.instalar_hook(repo)
    print(f"{'instalado' if mudou else 'já instalado'}: {hook}")  # noqa: T201
    return 0


def montar_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ponte", description=__doc__)
    p.add_argument("--repo", help="repositório alvo (ou PONTE_REPO)")
    p.add_argument("--db", help="banco SQLite (ou PONTE_DB)")
    sub = p.add_subparsers(dest="comando", required=True)
    ini = sub.add_parser("init", help="prepara o repositório: .ponte/config.toml e .gitignore")
    ini.add_argument("--force", action="store_true", help="refaz o config.toml existente")
    sub.add_parser("guard", help="pre-commit: recusa arquivo em stage fora do `touches` da fase")
    sub.add_parser("install-hook", help="grava .git/hooks/pre-commit chamando `ponte guard`")
    sub.add_parser("status", help="fases e status derivado")
    sub.add_parser("pending", help="reviews esperando revisor")
    sub.add_parser("agents", help="agentes conectados agora")
    pl = sub.add_parser(
        "plan", help="o plano como fonte da fila (fichas com front matter; padrão fichas_glob)"
    )
    pl.add_argument(
        "acao",
        choices=("sync", "show", "index"),
        help="sync: fichas -> fila e estado -> plano; index: índice de todas as specs",
    )
    pl.add_argument(
        "dir", help="diretório das fichas (`fichas_glob`); no `index`, a raiz das specs"
    )
    pl.add_argument(
        "--specs", action="append", help="pasta de specs (`specs_glob`), repetível: mandam na ficha"
    )
    pl.add_argument(
        "--prune", action="store_true",
        help="só no `sync`: apaga as fases que saíram do plano (sem merge, review ou reserva)",
    )  # fmt: skip
    pl.add_argument("--out", help="só no `index`: arquivo onde gravar o índice")
    pl.add_argument("--plan", help="arquivo do plano com os marcadores da fila (grava a tabela)")
    pl.add_argument("--base-branch", default="main", help="branch de integração das fases")
    lr = sub.add_parser(
        "liberar-rodada", help="autoriza mais devoluções numa fase que bateu o teto"
    )
    lr.add_argument("fase")
    lr.add_argument("--n", type=int, default=1)
    sub.add_parser("stats", help="números por agente: fases, devoluções, achados por severidade")
    mg = sub.add_parser(
        "merge", help="roda o script de integração (config `integrar`) da fase APROVADA"
    )
    mg.add_argument("fase")
    mg.add_argument(
        "--script", help="script de integração (padrão: a chave `integrar` de .ponte/config.toml)"
    )
    mg.add_argument("--mensagem")
    mg.add_argument("--user-ok", action="store_true", help="OK do dono para fase crítica")
    stt = sub.add_parser(
        "state", help="espelho do estado em .ponte/estado.jsonl (retomar em outro PC)"
    )
    stt.add_argument("acao", choices=("export", "import"))
    stt.add_argument("--arquivo")
    rm = sub.add_parser("remember", help="guarda um fato durável do projeto")
    rm.add_argument("texto")
    rm.add_argument("--tag", help="agrupa o fato no `prime` (ex.: decisao, preferencia)")
    fg = sub.add_parser("forget", help="apaga um fato (o id aparece no `prime`)")
    fg.add_argument("id")
    sub.add_parser("prime", help="imprime a memória e o estado da fila para abrir uma sessão")
    cx = sub.add_parser("connect", help="registra o ponte nos clientes MCP instalados")
    cx.add_argument("--client", action="append", choices=conectar.CLIENTES, help="repetível")
    cx.add_argument("--agent", help="id do agente (só com um --client; padrão por cliente)")
    cx.add_argument("--dry-run", action="store_true", help="mostra os comandos sem executar")
    cx.add_argument(
        "--force", action="store_true", help="refaz o registro mesmo se já estiver igual"
    )
    dx = sub.add_parser("disconnect", help="remove o registro do ponte nos clientes")
    dx.add_argument("--client", action="append", choices=conectar.CLIENTES, help="repetível")
    dg = sub.add_parser("doctor", help="diagnostica a instalação e os registros")
    dg.add_argument("--sondar", action="store_true", help="sobe o servidor e faz o handshake MCP")
    esp = sub.add_parser(
        "wait",
        help="espera por review pendente e/ou veredito no inbox; saída 0 achou, 2 tempo esgotado",
    )
    esp.add_argument("--reviews", action="store_true", help="espera um review pendente de revisor")
    esp.add_argument("--inbox", metavar="AGENTE", help="espera um veredito no inbox desse agente")
    esp.add_argument("--ready", metavar="AGENTE", help="espera trabalho novo na fila desse agente")
    esp.add_argument("--timeout", type=float, default=0, help="segundos (0 = sem limite)")
    esp.add_argument("--intervalo", type=float, default=2.0, help="segundos entre consultas")
    w = sub.add_parser("watch", help="acompanha eventos (conexões, reviews); Ctrl+C sai")
    w.add_argument("--notify", action="store_true", help="avisa por notify-send")
    w.add_argument("--desde", type=int, help="id do último evento já visto (padrão: só os novos)")
    w.add_argument("--intervalo", type=float, default=2.0, help="segundos entre consultas")
    w.add_argument("--uma-vez", action="store_true", help="imprime o que há e sai (para testes)")
    s = sub.add_parser("seed", help="cadastra as fases de um JSON e verifica as já mescladas")
    s.add_argument("arquivo")
    s.add_argument("--sem-fetch", action="store_true", help="não buscar origin antes de verificar")
    e = sub.add_parser("export", help="grafo em JSONL")
    e.add_argument("--out")
    c = sub.add_parser("claim", help="assume um review")
    c.add_argument("review", type=int)
    c.add_argument("--agent", required=True)
    v = sub.add_parser("submit", help="veredito (use --user-ok para fase crítica)")
    v.add_argument("review", type=int)
    v.add_argument("--agent", required=True)
    v.add_argument("--verdict", required=True)
    v.add_argument("--notes", default="")
    v.add_argument("--findings", help="JSON: lista de {file, line, problem, expected}")
    v.add_argument(
        "--user-ok",
        action="store_true",
        help="o usuário autoriza o merge crítico (pede confirmação)",
    )
    v.add_argument("--sem-fetch", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = montar_parser().parse_args(argv)
    try:
        if args.comando == "install-hook":
            return _instalar_hook(args)
        if args.comando == "init":
            return _iniciar(args)
        if args.comando in ("connect", "disconnect", "doctor"):
            return _gerenciar(args)
        resultado = _executar(args)
    except _TempoEsgotado:
        print("ponte: tempo esgotado sem nada novo", file=sys.stderr)  # noqa: T201
        return 2
    except core.ErroPonte as e:
        print(f"ponte: {e}", file=sys.stderr)  # noqa: T201
        return 1
    if resultado is not None:
        _imprimir(resultado)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
