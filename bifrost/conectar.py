"""Connects bifrost to the MCP clients (Claude Code, Antigravity, Gemini CLI, Codex, opencode).

Each client has its own `mcp add`, with its own flags and scopes; the five live here (opencode has
no `mcp add`: the registration is the `mcp.bifrost` key of `opencode.json`), along with detection of
what is installed and the diagnosis. Command execution is injectable (`Executar`) so it can be
tested without touching anyone's real configuration."""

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

from bifrost import core
from bifrost.log import registrar

NOME = "bifrost"
CLIENTES = ("claude", "agy", "gemini", "codex", "opencode")
ID_PADRAO = {"claude": "claude-1", "agy": "gemini-1", "gemini": "gemini-1", "codex": "codex-1",
             "opencode": "opencode-1"}  # fmt: skip
NOME_DO_CLIENTE = {"claude": "claude-code", "agy": "agy", "gemini": "gemini-cli", "codex": "codex",
                    "opencode": "opencode"}  # fmt: skip
LANCADOR = Path(__file__).resolve().parent.parent / "bin" / "bifrost-server"

Executar = Callable[[Sequence[str], Path | None], tuple[int, str]]
Procurar = Callable[[str], str | None]


def _which(procurar: Procurar | None) -> Procurar:
    return procurar or shutil.which


def executar_real(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
    registrar(f"running: {' '.join(cmd)}{f'  (in {cwd})' if cwd else ''}", quem="connect")
    r = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=False, timeout=90)
    registrar(
        f"  exited with code {r.returncode}: {(r.stdout + r.stderr).strip()[:160]!r}",
        quem="connect",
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
    aviso: bool = False  # passes (`ok`), but worth a look: printed as `!!`, exit code unaffected


def raiz_do_repo(a_partir_de: Path) -> Path | None:
    """Root of the git repository (the main checkout, even if the directory is a worktree)."""
    r = subprocess.run(
        ["git", "-C", str(a_partir_de), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode != 0 or not r.stdout.strip():
        return None
    comum = Path(r.stdout.strip())
    return comum.parent if comum.name == ".git" else comum


def detectar(procurar: Procurar | None = None) -> list[str]:
    """MCP clients installed on the machine."""
    achar = _which(procurar)
    return [c for c in CLIENTES if achar(c)]


def _ambiente(cliente: str, repo: Path, agente: str) -> list[str]:
    return [
        f"BIFROST_REPO={repo}",
        f"BIFROST_AGENT={agente}",
        f"BIFROST_CLIENT={NOME_DO_CLIENTE[cliente]}",
    ]


def _flags(flag: str, valores: Sequence[str]) -> list[str]:
    return [x for v in valores for x in (flag, v)]


def arquivo_opencode() -> Path:
    """opencode's GLOBAL configuration (`BIFROST_OPENCODE_CONFIG` overrides it, for tests)."""
    if env := os.environ.get("BIFROST_OPENCODE_CONFIG"):
        return Path(env)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "opencode" / "opencode.json"


def ler_opencode(arquivo: Path) -> dict[str, Any]:
    if not arquivo.exists():
        return {"$schema": "https://opencode.ai/config.json"}
    try:
        dado = json.loads(arquivo.read_text(encoding="utf-8"))
    except ValueError as e:  # JSONC with comments: rewriting would erase the comments
        raise ValueError(f"{arquivo} is not plain JSON ({e}); register it by hand") from e
    if not isinstance(dado, dict):
        raise ValueError(f"{arquivo} is not a JSON object")
    return cast(dict[str, Any], dado)  # JSON object: keys are always strings


def _entrada_opencode(repo: Path, agente: str, lancador: Path) -> dict[str, Any]:
    return {
        "type": "local",
        "command": [str(lancador)],
        "environment": dict(e.split("=", 1) for e in _ambiente("opencode", repo, agente)),
        "enabled": True,
        "timeout": 30000,
    }


def _gravar_opencode(arquivo: Path, dado: dict[str, Any]) -> None:
    """Writes with a `.bifrost.bak` copy of the previous file (once), without touching the rest."""
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    bak = arquivo.with_name(arquivo.name + ".bifrost.bak")
    if arquivo.exists() and not bak.exists():
        bak.write_text(arquivo.read_text(encoding="utf-8"), encoding="utf-8")
    arquivo.write_text(json.dumps(dado, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _conectar_opencode(repo: Path, agente: str, lancador: Path, forcar: bool) -> Resultado:
    arquivo = arquivo_opencode()
    registrar(f"reading {arquivo} (opencode has no `mcp add`)", quem="connect")
    try:
        dado = ler_opencode(arquivo)
    except ValueError as e:
        return Resultado("opencode", "falhou", str(e))
    novo = _entrada_opencode(repo, agente, lancador)
    if not forcar and dado.get("mcp", {}).get(NOME) == novo:
        return Resultado("opencode", "ja_conectado", f"agent {agente}")
    dado.setdefault("mcp", {})[NOME] = novo
    _gravar_opencode(arquivo, dado)
    registrar(f"wrote mcp.{NOME} to {arquivo} (copy in {arquivo.name}.bifrost.bak)", quem="connect")
    return Resultado("opencode", "conectado", f"agent {agente} ({arquivo})")


def _desconectar_opencode(nome: str = NOME) -> Resultado:
    arquivo = arquivo_opencode()
    try:
        dado = ler_opencode(arquivo)
    except ValueError as e:
        return Resultado("opencode", "sem_registro", str(e))
    if nome not in dado.get("mcp", {}):
        return Resultado("opencode", "sem_registro", f"{nome} is not in mcp")
    del dado["mcp"][nome]
    _gravar_opencode(arquivo, dado)
    return Resultado("opencode", "removido")


def comando_de_adicao(cliente: str, repo: Path, agente: str, lancador: Path) -> list[str]:
    """Each client's `mcp add` (the order of flags and name varies from one to another)."""
    env, bin_ = _ambiente(cliente, repo, agente), str(lancador)
    match cliente:
        case (
            "claude"
        ):  # project-local scope: it holds only for you and does not go into the repository
            return ["claude", "mcp", "add", NOME, *_flags("-e", env), "--", bin_]
        case "agy":  # "add or update": already idempotent
            return ["agy", "mcp", "add", *_flags("-e", env), NOME, bin_]
        case "gemini":
            return ["gemini", "mcp", "add", NOME, bin_, "-s", "user", *_flags("-e", env),
                    "--timeout", "30000"]  # fmt: skip
        case (
            "opencode"
        ):  # no `mcp add`: a description of what `_conectar_opencode` writes to the JSON
            return ["opencode.json", f"mcp.{NOME}", "<-", bin_, *env]
        case _:  # codex
            return ["codex", "mcp", "add", *_flags("--env", env), NOME, "--", bin_]


def comando_de_remocao(cliente: str, nome: str = NOME) -> list[str]:
    match cliente:
        case "claude":
            return ["claude", "mcp", "remove", nome, "-s", "local"]
        case "gemini":
            return ["gemini", "mcp", "remove", nome, "-s", "user"]
        case "agy":
            return ["agy", "mcp", "remove", nome]
        case _:  # codex
            return ["codex", "mcp", "remove", nome]


def cwd_do_cliente(cliente: str, repo: Path) -> Path | None:
    # Claude Code's local scope belongs to the project the command runs in
    return repo if cliente == "claude" else None


def _ja_conectado(
    cliente: str, repo: Path, agente: str, lancador: Path, executar: Executar
) -> bool:
    """Only Claude Code and Codex show the saved config; for the others, updating is idempotent."""
    if cliente not in ("claude", "codex"):
        return False
    rc, saida = executar([cliente, "mcp", "get", NOME], cwd_do_cliente(cliente, repo))
    return (
        rc == 0
        and str(lancador) in saida
        and f"BIFROST_REPO={repo}" in saida
        and f"BIFROST_AGENT={agente}" in saida
    )


def _conectar_um(  # noqa: PLR0913
    cliente: str, repo: Path, agente: str, lancador: Path, executar: Executar, forcar: bool
) -> Resultado:
    if cliente == "opencode":
        return _conectar_opencode(repo, agente, lancador, forcar)
    if not forcar and _ja_conectado(cliente, repo, agente, lancador, executar):
        return Resultado(cliente, "ja_conectado", f"agent {agente}")
    cwd = cwd_do_cliente(cliente, repo)
    removido = executar(comando_de_remocao(cliente), cwd)[0] == 0
    rc, saida = executar(comando_de_adicao(cliente, repo, agente, lancador), cwd)
    if rc != 0:
        aviso = " The previous registration was removed." if removido else ""
        return Resultado(cliente, "falhou", f"{saida[:300]}{aviso}".strip())
    return Resultado(cliente, "conectado", f"agent {agente}")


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
    """Registers bifrost in each requested (and installed) client.

    `agente` needs a single client."""
    if agente and len(clientes) != 1:
        raise ValueError("--agent only works with a single --client")
    achar = _which(procurar)
    saida: list[Resultado] = []
    for c in clientes:
        quem = agente or ID_PADRAO[c]
        if not achar(c):
            saida.append(Resultado(c, "ausente", "client not installed"))
        elif simular:
            cmd = comando_de_adicao(c, repo, quem, lancador)
            saida.append(Resultado(c, "simulado", f"agent {quem}", (" ".join(cmd),)))
        else:
            saida.append(_conectar_um(c, repo, quem, lancador, executar, forcar))
    return saida


def desconectar(
    repo: Path,
    clientes: Sequence[str],
    *,
    executar: Executar = executar_real,
    procurar: Procurar | None = None,
    nome: str = NOME,
) -> list[Resultado]:
    """Removes the registration called `nome` (the old name too, for `bifrost migrate`)."""
    achar = _which(procurar)
    saida: list[Resultado] = []
    for c in clientes:
        if not achar(c):
            saida.append(Resultado(c, "ausente", "client not installed"))
            continue
        if c == "opencode":
            saida.append(_desconectar_opencode(nome))
            continue
        rc, texto = executar(comando_de_remocao(c, nome), cwd_do_cliente(c, repo))
        saida.append(
            Resultado(c, "removido") if rc == 0 else Resultado(c, "sem_registro", texto[:200])
        )
    return saida


# ── diagnosis ──────────────────────────────────────────────────────────────────────────────


def _registrado(cliente: str, repo: Path, executar: Executar) -> Verificacao:
    if cliente == "opencode":
        try:
            entrada: dict[str, Any] = (
                ler_opencode(arquivo_opencode()).get("mcp", {}).get(NOME) or {}
            )
        except ValueError as e:
            return Verificacao("opencode: registration", False, str(e)[:120])
        env: dict[str, Any] = entrada.get("environment", {})
        ok = bool(entrada) and env.get("BIFROST_REPO") == str(repo)
        dica = "" if ok else "bifrost connect --client opencode"
        if entrada and not ok:
            return Verificacao(
                "opencode: registration", False, f"points to {env.get('BIFROST_REPO')}", dica
            )
        return Verificacao(
            "opencode: registration", ok, "registered" if ok else "not registered", dica
        )
    mostra = cliente in ("claude", "codex")  # the others only list all the servers
    cmd = [cliente, "mcp", "get", NOME] if mostra else [cliente, "mcp", "list"]
    rc, saida = executar(cmd, cwd_do_cliente(cliente, repo))
    achou = rc == 0 and (mostra or NOME in saida)
    nome = f"{cliente}: registration"
    if achou and "disabled" in saida.lower():
        dica = "the client disables MCP servers in an untrusted folder; trust the folder in it"
        return Verificacao(nome, False, "registered, but DISABLED", dica)
    dica = "" if achou else f"bifrost connect --client {cliente}"
    return Verificacao(nome, achou, "registered" if achou else "not registered", dica)


def diagnosticar(
    repo: Path,
    *,
    caminho_db: Path,
    lancador: Path = LANCADOR,
    executar: Executar = executar_real,
    procurar: Procurar | None = None,
) -> list[Verificacao]:
    """What must be up for bifrost to work, with a fix hint for each failure."""
    v: list[Verificacao] = []
    v.append(
        Verificacao("launcher", lancador.is_file() and os.access(lancador, os.X_OK), str(lancador),
                    f"chmod +x {lancador}")
    )  # fmt: skip
    achar = _which(procurar)
    uv = achar("uv")
    v.append(Verificacao("uv", bool(uv), uv or "not found", "install uv (docs.astral.sh/uv)"))
    git = executar(["git", "-C", str(repo), "remote", "get-url", "origin"], None)
    v.append(Verificacao("target repository", git[0] == 0,
                         f"{repo} (origin: {git[1] or 'missing'})",
                         "the repository must be git and have an `origin`"))  # fmt: skip
    v.append(_banco(caminho_db))
    if caminho_db.exists():  # without a database, `phase database` already fails
        v.append(_reviews_abertos(caminho_db))
    v.extend(_registrado(c, repo, executar) for c in detectar(achar))
    return v


def _banco(caminho_db: Path) -> Verificacao:
    if not caminho_db.exists():
        return Verificacao("phase database", False, f"{caminho_db} does not exist",
                           "bifrost seed <file.json>")  # fmt: skip
    con = sqlite3.connect(f"file:{caminho_db}?mode=ro", uri=True)
    try:
        n = con.execute("SELECT count(*) FROM phases").fetchone()[0]
    finally:
        con.close()
    return Verificacao("phase database", n > 0, f"{n} phases", "bifrost seed <file.json>")


def _reviews_abertos(caminho_db: Path) -> Verificacao:
    """Invariant: a phase never has more than 1 open review (PENDING or CLAIMED)."""
    nome = "open reviews"
    con = sqlite3.connect(f"file:{caminho_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        dup = core.fases_com_review_duplicado(con)
    finally:
        con.close()
    if not dup:
        return Verificacao(nome, True, "at most 1 per phase", "")
    texto = "; ".join(f"{k}: reviews {v}" for k, v in dup.items())
    return Verificacao(
        nome, False, texto[:200], "bifrost doctor --reparar (marks the older ones SUPERSEDED)"
    )


async def _conversar(repo: Path, agente: str, banco: Path, lancador: Path) -> list[str]:
    from mcp import ClientSession  # the core does not depend on the SDK
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {"BIFROST_REPO": str(repo), "BIFROST_AGENT": agente, "BIFROST_DB": str(banco),
           "BIFROST_CLIENT": "doctor", "PATH": os.environ.get("PATH", ""),
           "HOME": os.environ.get("HOME", "")}  # fmt: skip
    params = StdioServerParameters(command=str(lancador), args=[], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        return [t.name for t in (await s.list_tools()).tools]


def sondar_servidor(
    repo: Path, *, agente: str = "doctor", banco: Path, lancador: Path = LANCADOR
) -> Verificacao:
    """Starts the real server, does the MCP handshake and lists the tools."""
    try:
        nomes = asyncio.run(asyncio.wait_for(_conversar(repo, agente, banco, lancador), 60))
    except Exception as e:  # any failure here is the diagnosis
        return Verificacao("MCP server", False, f"{type(e).__name__}: {e}"[:200],
                           "run `uv sync --extra server` in the bifrost project")  # fmt: skip
    detalhe = f"starts and responds ({len(nomes)} tools)"
    return Verificacao("MCP server", len(nomes) >= 9, detalhe, "unexpected server version")
