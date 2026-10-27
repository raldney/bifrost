"""CLI do ponte: inspeção, seed e as ações que só o usuário faz (ok de fase crítica)."""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ponte import core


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


def _esperar(con: sqlite3.Connection, args: argparse.Namespace) -> Any:
    """Bloqueia até haver o que o chamador espera e imprime o achado (saída 0), ou até o tempo
    acabar (saída 2). Pensado para rodar em segundo plano: quando termina, quem o lançou é acordado.
    Só consulta; nunca renova reserva nem assume nada."""
    if not args.reviews and not args.inbox:
        raise core.ErroPonte("diga o que esperar: --reviews e/ou --inbox AGENTE")
    limite = time.time() + args.timeout if args.timeout else None
    while True:
        achado: dict[str, Any] = {}
        if args.reviews and (pendentes := core.list_pending(con)):
            achado["reviews_pendentes"] = pendentes
        if args.inbox and (msgs := core.inbox(con, args.inbox, renovar=False)):
            achado["inbox"] = {args.inbox: msgs}
        if achado:
            return achado
        if limite is not None and time.time() >= limite:
            raise _TempoEsgotado
        time.sleep(args.intervalo)


class _TempoEsgotado(Exception):
    """O `wait` chegou ao fim do tempo sem achar nada (saída 2, não é erro)."""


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
    repo = args.repo or os.environ.get("PONTE_REPO")
    if not repo:
        raise core.ErroPonte("informe --repo ou defina PONTE_REPO")
    return Path(repo).resolve()


def _imprimir(dado: Any) -> None:
    print(json.dumps(dado, ensure_ascii=False, indent=2))  # noqa: T201


def _executar(args: argparse.Namespace) -> Any:
    repo = _repo(args)
    con = core.abrir(args.db or os.environ.get("PONTE_DB") or core.caminho_estado(repo))
    try:
        match args.comando:
            case "status" | "pending" | "agents" | "watch":
                return _leitura(con, args)
            case "wait":
                return _esperar(con, args)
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


def montar_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ponte", description=__doc__)
    p.add_argument("--repo", help="repositório alvo (ou PONTE_REPO)")
    p.add_argument("--db", help="banco SQLite (ou PONTE_DB)")
    sub = p.add_subparsers(dest="comando", required=True)
    sub.add_parser("status", help="fases e status derivado")
    sub.add_parser("pending", help="reviews esperando revisor")
    sub.add_parser("agents", help="agentes conectados agora")
    esp = sub.add_parser(
        "wait",
        help="espera por review pendente e/ou veredito no inbox; saída 0 achou, 2 tempo esgotado",
    )
    esp.add_argument("--reviews", action="store_true", help="espera um review pendente de revisor")
    esp.add_argument("--inbox", metavar="AGENTE", help="espera um veredito no inbox desse agente")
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
