"""Conecta o ponte aos clientes MCP (Claude Code, Antigravity, Gemini CLI, Codex, opencode).

Cada cliente tem o seu `mcp add`, com flags e escopos próprios; aqui ficam os cinco (o opencode não
tem `mcp add`: o registro é a chave `mcp.ponte` do `opencode.json`), a detecção do que está
instalado e o diagnóstico. A execução dos comandos é injetável (`Executar`) para testar sem
tocar na configuração real de ninguém."""

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ponte.log import registrar

NOME = "ponte"
CLIENTES = ("claude", "agy", "gemini", "codex", "opencode")
ID_PADRAO = {"claude": "claude-1", "agy": "gemini-1", "gemini": "gemini-1", "codex": "codex-1",
             "opencode": "opencode-1"}  # fmt: skip
NOME_DO_CLIENTE = {"claude": "claude-code", "agy": "agy", "gemini": "gemini-cli", "codex": "codex",
                    "opencode": "opencode"}  # fmt: skip
LANCADOR = Path(__file__).resolve().parent.parent / "bin" / "ponte-server"

Executar = Callable[[Sequence[str], Path | None], tuple[int, str]]
Procurar = Callable[[str], str | None]


def _which(procurar: Procurar | None) -> Procurar:
    return procurar or shutil.which


def executar_real(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
    registrar(f"executando: {' '.join(cmd)}{f'  (em {cwd})' if cwd else ''}", quem="connect")
    r = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=False, timeout=90)
    registrar(
        f"  saiu com código {r.returncode}: {(r.stdout + r.stderr).strip()[:160]!r}", quem="connect"
    )
    return r.returncode, (r.stdout + r.stderr).strip()


@dataclass(frozen=True, slots=True)
class Resultado:
    cliente: str
    acao: str  # conectado | ja_conectado | simulado | removido | sem_registro | ausente | falhou
    detalhe: str = ""
    comandos: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Verificacao:
    nome: str
    ok: bool
    detalhe: str
    dica: str = ""


def raiz_do_repo(a_partir_de: Path) -> Path | None:
    """Raiz do repositório git (o checkout principal, mesmo se o diretório for um worktree)."""
    r = subprocess.run(
        ["git", "-C", str(a_partir_de), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode != 0 or not r.stdout.strip():
        return None
    comum = Path(r.stdout.strip())
    return comum.parent if comum.name == ".git" else comum


def detectar(procurar: Procurar | None = None) -> list[str]:
    """Clientes MCP instalados na máquina."""
    achar = _which(procurar)
    return [c for c in CLIENTES if achar(c)]


def _ambiente(cliente: str, repo: Path, agente: str) -> list[str]:
    return [
        f"PONTE_REPO={repo}",
        f"PONTE_AGENT={agente}",
        f"PONTE_CLIENT={NOME_DO_CLIENTE[cliente]}",
    ]


def _flags(flag: str, valores: Sequence[str]) -> list[str]:
    return [x for v in valores for x in (flag, v)]


def arquivo_opencode() -> Path:
    """A configuração GLOBAL do opencode (`PONTE_OPENCODE_CONFIG` sobrescreve, para teste)."""
    if env := os.environ.get("PONTE_OPENCODE_CONFIG"):
        return Path(env)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "opencode" / "opencode.json"


def _ler_opencode(arquivo: Path) -> dict[str, Any]:
    if not arquivo.exists():
        return {"$schema": "https://opencode.ai/config.json"}
    try:
        dado = json.loads(arquivo.read_text(encoding="utf-8"))
    except ValueError as e:  # JSONC com comentário: reescrever apagaria os comentários
        raise ValueError(f"{arquivo} não é JSON puro ({e}); registre à mão") from e
    if not isinstance(dado, dict):
        raise ValueError(f"{arquivo} não é um objeto JSON")
    return cast(dict[str, Any], dado)  # objeto JSON: as chaves são sempre texto


def _entrada_opencode(repo: Path, agente: str, lancador: Path) -> dict[str, Any]:
    return {
        "type": "local",
        "command": [str(lancador)],
        "environment": dict(e.split("=", 1) for e in _ambiente("opencode", repo, agente)),
        "enabled": True,
        "timeout": 30000,
    }


def _gravar_opencode(arquivo: Path, dado: dict[str, Any]) -> None:
    """Escreve com cópia `.ponte.bak` do arquivo anterior (uma vez), sem tocar no resto."""
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    bak = arquivo.with_name(arquivo.name + ".ponte.bak")
    if arquivo.exists() and not bak.exists():
        bak.write_text(arquivo.read_text(encoding="utf-8"), encoding="utf-8")
    arquivo.write_text(json.dumps(dado, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _conectar_opencode(repo: Path, agente: str, lancador: Path, forcar: bool) -> Resultado:
    arquivo = arquivo_opencode()
    registrar(f"lendo {arquivo} (o opencode não tem `mcp add`)", quem="connect")
    try:
        dado = _ler_opencode(arquivo)
    except ValueError as e:
        return Resultado("opencode", "falhou", str(e))
    novo = _entrada_opencode(repo, agente, lancador)
    if not forcar and dado.get("mcp", {}).get(NOME) == novo:
        return Resultado("opencode", "ja_conectado", f"agente {agente}")
    dado.setdefault("mcp", {})[NOME] = novo
    _gravar_opencode(arquivo, dado)
    registrar(
        f"gravado mcp.{NOME} em {arquivo} (cópia em {arquivo.name}.ponte.bak)", quem="connect"
    )
    return Resultado("opencode", "conectado", f"agente {agente} ({arquivo})")


def _desconectar_opencode() -> Resultado:
    arquivo = arquivo_opencode()
    try:
        dado = _ler_opencode(arquivo)
    except ValueError as e:
        return Resultado("opencode", "sem_registro", str(e))
    if NOME not in dado.get("mcp", {}):
        return Resultado("opencode", "sem_registro", "ponte não está em mcp")
    del dado["mcp"][NOME]
    _gravar_opencode(arquivo, dado)
    return Resultado("opencode", "removido")


def comando_de_adicao(cliente: str, repo: Path, agente: str, lancador: Path) -> list[str]:
    """O `mcp add` de cada cliente (a ordem de flags e nome varia de um para o outro)."""
    env, bin_ = _ambiente(cliente, repo, agente), str(lancador)
    match cliente:
        case "claude":  # escopo local do projeto: vale só para você e não vai para o repositório
            return ["claude", "mcp", "add", NOME, *_flags("-e", env), "--", bin_]
        case "agy":  # "add or update": já é idempotente
            return ["agy", "mcp", "add", *_flags("-e", env), NOME, bin_]
        case "gemini":
            return ["gemini", "mcp", "add", NOME, bin_, "-s", "user", *_flags("-e", env),
                    "--timeout", "30000"]  # fmt: skip
        case "opencode":  # sem `mcp add`: descrição do que `_conectar_opencode` grava no JSON
            return ["opencode.json", f"mcp.{NOME}", "<-", bin_, *env]
        case _:  # codex
            return ["codex", "mcp", "add", *_flags("--env", env), NOME, "--", bin_]


def comando_de_remocao(cliente: str) -> list[str]:
    match cliente:
        case "claude":
            return ["claude", "mcp", "remove", NOME, "-s", "local"]
        case "gemini":
            return ["gemini", "mcp", "remove", NOME, "-s", "user"]
        case "agy":
            return ["agy", "mcp", "remove", NOME]
        case _:  # codex
            return ["codex", "mcp", "remove", NOME]


def _cwd(cliente: str, repo: Path) -> Path | None:
    # o escopo local do Claude Code pertence ao projeto em que o comando roda
    return repo if cliente == "claude" else None


def _ja_conectado(
    cliente: str, repo: Path, agente: str, lancador: Path, executar: Executar
) -> bool:
    """Só Claude Code e Codex mostram a configuração salva; nos outros, atualizar é idempotente."""
    if cliente not in ("claude", "codex"):
        return False
    rc, saida = executar([cliente, "mcp", "get", NOME], _cwd(cliente, repo))
    return (
        rc == 0
        and str(lancador) in saida
        and f"PONTE_REPO={repo}" in saida
        and f"PONTE_AGENT={agente}" in saida
    )


def _conectar_um(  # noqa: PLR0913
    cliente: str, repo: Path, agente: str, lancador: Path, executar: Executar, forcar: bool
) -> Resultado:
    if cliente == "opencode":
        return _conectar_opencode(repo, agente, lancador, forcar)
    if not forcar and _ja_conectado(cliente, repo, agente, lancador, executar):
        return Resultado(cliente, "ja_conectado", f"agente {agente}")
    cwd = _cwd(cliente, repo)
    removido = executar(comando_de_remocao(cliente), cwd)[0] == 0
    rc, saida = executar(comando_de_adicao(cliente, repo, agente, lancador), cwd)
    if rc != 0:
        aviso = " O registro anterior foi removido." if removido else ""
        return Resultado(cliente, "falhou", f"{saida[:300]}{aviso}".strip())
    return Resultado(cliente, "conectado", f"agente {agente}")


def conectar(  # noqa: PLR0913
    repo: Path,
    clientes: Sequence[str],
    *,
    agente: str | None = None,
    lancador: Path = LANCADOR,
    executar: Executar = executar_real,
    procurar: Procurar | None = None,
    simular: bool = False,
    forcar: bool = False,
) -> list[Resultado]:
    """Registra o ponte em cada cliente pedido (e instalado). `agente` só vale para um cliente."""
    if agente and len(clientes) != 1:
        raise ValueError("--agent só vale com um único --client")
    achar = _which(procurar)
    saida: list[Resultado] = []
    for c in clientes:
        quem = agente or ID_PADRAO[c]
        if not achar(c):
            saida.append(Resultado(c, "ausente", "cliente não instalado"))
        elif simular:
            cmd = comando_de_adicao(c, repo, quem, lancador)
            saida.append(Resultado(c, "simulado", f"agente {quem}", (" ".join(cmd),)))
        else:
            saida.append(_conectar_um(c, repo, quem, lancador, executar, forcar))
    return saida


def desconectar(
    repo: Path,
    clientes: Sequence[str],
    *,
    executar: Executar = executar_real,
    procurar: Procurar | None = None,
) -> list[Resultado]:
    achar = _which(procurar)
    saida: list[Resultado] = []
    for c in clientes:
        if not achar(c):
            saida.append(Resultado(c, "ausente", "cliente não instalado"))
            continue
        if c == "opencode":
            saida.append(_desconectar_opencode())
            continue
        rc, texto = executar(comando_de_remocao(c), _cwd(c, repo))
        saida.append(
            Resultado(c, "removido") if rc == 0 else Resultado(c, "sem_registro", texto[:200])
        )
    return saida


# ── diagnóstico ──────────────────────────────────────────────────────────────────────────────


def _registrado(cliente: str, repo: Path, executar: Executar) -> Verificacao:
    if cliente == "opencode":
        try:
            entrada: dict[str, Any] = (
                _ler_opencode(arquivo_opencode()).get("mcp", {}).get(NOME) or {}
            )
        except ValueError as e:
            return Verificacao("opencode: registro", False, str(e)[:120])
        env: dict[str, Any] = entrada.get("environment", {})
        ok = bool(entrada) and env.get("PONTE_REPO") == str(repo)
        dica = "" if ok else "ponte connect --client opencode"
        if entrada and not ok:
            return Verificacao(
                "opencode: registro", False, f"aponta para {env.get('PONTE_REPO')}", dica
            )
        return Verificacao("opencode: registro", ok, "registrado" if ok else "não registrado", dica)
    mostra = cliente in ("claude", "codex")  # os outros só listam todos os servidores
    cmd = [cliente, "mcp", "get", NOME] if mostra else [cliente, "mcp", "list"]
    rc, saida = executar(cmd, _cwd(cliente, repo))
    achou = rc == 0 and (mostra or NOME in saida)
    nome = f"{cliente}: registro"
    if achou and "disabled" in saida.lower():
        dica = "o cliente desativa servidores MCP em pasta não confiável; confie a pasta nele"
        return Verificacao(nome, False, "registrado, mas DESATIVADO", dica)
    dica = "" if achou else f"ponte connect --client {cliente}"
    return Verificacao(nome, achou, "registrado" if achou else "não registrado", dica)


def diagnosticar(
    repo: Path,
    *,
    caminho_db: Path,
    lancador: Path = LANCADOR,
    executar: Executar = executar_real,
    procurar: Procurar | None = None,
) -> list[Verificacao]:
    """O que precisa estar de pé para o ponte funcionar, com a dica de conserto de cada falha."""
    v: list[Verificacao] = []
    v.append(
        Verificacao("lançador", lancador.is_file() and os.access(lancador, os.X_OK), str(lancador),
                    f"chmod +x {lancador}")
    )  # fmt: skip
    achar = _which(procurar)
    uv = achar("uv")
    v.append(
        Verificacao("uv", bool(uv), uv or "não encontrado", "instale o uv (docs.astral.sh/uv)")
    )
    git = executar(["git", "-C", str(repo), "remote", "get-url", "origin"], None)
    v.append(Verificacao("repositório alvo", git[0] == 0, f"{repo} (origin: {git[1] or 'ausente'})",
                         "o repositório precisa ser git e ter `origin`"))  # fmt: skip
    v.append(_banco(caminho_db))
    v.extend(_registrado(c, repo, executar) for c in detectar(achar))
    return v


def _banco(caminho_db: Path) -> Verificacao:
    if not caminho_db.exists():
        return Verificacao("banco de fases", False, f"{caminho_db} não existe",
                           "ponte seed <arquivo.json>")  # fmt: skip
    con = sqlite3.connect(f"file:{caminho_db}?mode=ro", uri=True)
    try:
        n = con.execute("SELECT count(*) FROM phases").fetchone()[0]
    finally:
        con.close()
    return Verificacao("banco de fases", n > 0, f"{n} fases", "ponte seed <arquivo.json>")


async def _conversar(repo: Path, agente: str, banco: Path, lancador: Path) -> list[str]:
    from mcp import ClientSession  # o núcleo não depende do SDK
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {"PONTE_REPO": str(repo), "PONTE_AGENT": agente, "PONTE_DB": str(banco),
           "PONTE_CLIENT": "doctor", "PATH": os.environ.get("PATH", ""),
           "HOME": os.environ.get("HOME", "")}  # fmt: skip
    params = StdioServerParameters(command=str(lancador), args=[], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        return [t.name for t in (await s.list_tools()).tools]


def sondar_servidor(
    repo: Path, *, agente: str = "doctor", banco: Path, lancador: Path = LANCADOR
) -> Verificacao:
    """Sobe o servidor de verdade, faz o handshake MCP e lista as ferramentas."""
    try:
        nomes = asyncio.run(asyncio.wait_for(_conversar(repo, agente, banco, lancador), 60))
    except Exception as e:  # qualquer falha aqui é o diagnóstico
        return Verificacao("servidor MCP", False, f"{type(e).__name__}: {e}"[:200],
                           "rode `uv sync --extra server` no projeto do ponte")  # fmt: skip
    detalhe = f"sobe e responde ({len(nomes)} ferramentas)"
    return Verificacao("servidor MCP", len(nomes) >= 9, detalhe, "versão do servidor inesperada")
