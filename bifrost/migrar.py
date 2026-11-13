"""`bifrost migrate`: carries a repository over from the old name of the tool (`ponte`).

The rename moved everything the tool keeps outside its own code: the state directory, the
repository's config directory, the plan-table markers, the pre-commit hook and the MCP
registrations. Each step is idempotent and never overwrites data: when both the old and the new
exist, it stops at a warning and leaves the choice to the owner.
"""

import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bifrost import conectar, core, guarda

LEGADO = "ponte"
_DIR_LEGADO = Path(f".{LEGADO}")
_DIR_NOVO = Path(".bifrost")
_MARCADOR_LEGADO = f"{LEGADO}:fila:"
_MARCADOR_NOVO = "bifrost:fila:"
# The old name as a whole word (`mcp__ponte__x` counts; `ponteiro` and `apontei` do not).
_PALAVRA_LEGADA = rf"(^|[^[:alpha:]]){LEGADO}([^[:alpha:]]|$)"
_AGENTE_LEGADO = re.compile(r"PONTE_AGENT[=:]\s*[\"']?([\w.-]+)")
_REPO_LEGADO = re.compile(r"PONTE_REPO[=:]\s*[\"']?([^\s\"',]+)")


@dataclass(frozen=True, slots=True)
class Passo:
    nome: str
    acao: str  # migrado | simulado | nada | aviso | falhou
    detalhe: str = ""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def estado_legado(repo: Path) -> Path:
    """The repository's state directory under the old name."""
    novo = core.caminho_estado(repo).parent
    return novo.parent.with_name(LEGADO) / novo.name


def _fases(banco: Path) -> int:
    if not banco.is_file():
        return 0
    con = sqlite3.connect(f"file:{banco}?mode=ro", uri=True)
    try:
        return int(con.execute("SELECT count(*) FROM phases").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def _migrar_estado(repo: Path, simular: bool) -> Passo:
    nome = "state"
    origem, destino = estado_legado(repo), core.caminho_estado(repo).parent
    if not origem.is_dir():
        return Passo(nome, "nada", f"no {origem}")
    if destino.exists() and _fases(destino / "state.db") > 0:
        return Passo(
            nome,
            "aviso",
            f"both {origem} and {destino} hold phases; nothing was moved. Keep one of them by hand",
        )
    if simular:
        return Passo(nome, "simulado", f"{origem} -> {destino}")
    extra = ""
    if destino.exists():  # an empty database created by a command run before the migration
        guardado = destino.with_name(f"{destino.name}.vazio-{int(time.time())}")
        destino.rename(guardado)
        extra = f" (the empty {destino.name} was kept as {guardado.name})"
    destino.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(origem), str(destino))
    if not any(origem.parent.iterdir()):
        origem.parent.rmdir()
    return Passo(nome, "migrado", f"{origem} -> {destino}{extra}")


def _migrar_config(repo: Path, simular: bool) -> Passo:
    nome = "config directory"
    origem, destino = repo / _DIR_LEGADO, repo / _DIR_NOVO
    if not origem.is_dir():
        return Passo(nome, "nada", f"no {_DIR_LEGADO}/")
    if destino.exists():
        return Passo(
            nome,
            "aviso",
            f"both {_DIR_LEGADO}/ and {_DIR_NOVO}/ exist; nothing was moved. Merge them by hand",
        )
    versionado = bool(_git(repo, "ls-files", "--", str(_DIR_LEGADO)).stdout.strip())
    if simular:
        return Passo(nome, "simulado", f"{_DIR_LEGADO}/ -> {_DIR_NOVO}/")
    if versionado:
        r = _git(repo, "mv", str(_DIR_LEGADO), str(_DIR_NOVO))
        if r.returncode != 0:
            return Passo(nome, "falhou", r.stderr.strip()[:200])
        return Passo(nome, "migrado", f"{_DIR_LEGADO}/ -> {_DIR_NOVO}/ (staged: commit it)")
    origem.rename(destino)
    return Passo(nome, "migrado", f"{_DIR_LEGADO}/ -> {_DIR_NOVO}/")


def _migrar_marcadores(repo: Path, simular: bool) -> Passo:
    nome = "plan markers"
    r = _git(repo, "grep", "-l", "-z", "-I", "-F", _MARCADOR_LEGADO)
    arquivos = [a for a in r.stdout.split("\0") if a]
    if not arquivos:
        return Passo(nome, "nada", f"no `{_MARCADOR_LEGADO}` marker in tracked files")
    lista = ", ".join(arquivos[:5]) + (" ..." if len(arquivos) > 5 else "")
    if simular:
        return Passo(nome, "simulado", lista)
    for a in arquivos:
        arquivo = repo / a
        texto = arquivo.read_text(encoding="utf-8")
        arquivo.write_text(texto.replace(_MARCADOR_LEGADO, _MARCADOR_NOVO), encoding="utf-8")
    return Passo(nome, "migrado", f"{lista} (not staged: review and commit)")


def _migrar_hook(repo: Path, simular: bool) -> Passo:
    nome = "pre-commit hook"
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    hook = Path(r.stdout.strip()) / "pre-commit" if r.returncode == 0 else None
    if hook is None or not hook.is_file():
        return Passo(nome, "nada", "no pre-commit hook")
    if guarda.MARCA_LEGADA not in hook.read_text(encoding="utf-8", errors="replace"):
        return Passo(nome, "nada", "not a hook of the old name")
    if simular:
        return Passo(nome, "simulado", f"rewrites {hook}")
    guarda.instalar_hook(repo)
    return Passo(nome, "migrado", str(hook))


def _registro_legado(
    cliente: str, repo: Path, executar: conectar.Executar
) -> tuple[bool, str | None, str | None]:
    """(registered under the old name, its agent, its repository). The last two only when the
    client shows them."""
    if cliente == "opencode":
        try:
            entrada: dict[str, Any] = (
                conectar.ler_opencode(conectar.arquivo_opencode()).get("mcp", {}).get(LEGADO) or {}
            )
        except ValueError:
            return False, None, None
        env: dict[str, Any] = entrada.get("environment", {})
        return bool(entrada), env.get("PONTE_AGENT"), env.get("PONTE_REPO")
    mostra = cliente in ("claude", "codex")  # the others only list all the servers
    cmd = [cliente, "mcp", "get", LEGADO] if mostra else [cliente, "mcp", "list"]
    rc, saida = executar(cmd, conectar.cwd_do_cliente(cliente, repo))
    if rc != 0 or not (mostra or re.search(rf"\b{LEGADO}\b", saida)):
        return False, None, None
    agente, alvo = _AGENTE_LEGADO.search(saida), _REPO_LEGADO.search(saida)
    return True, agente and agente.group(1), alvo and alvo.group(1)


def _migrar_cliente(
    cliente: str,
    repo: Path,
    simular: bool,
    executar: conectar.Executar,
    procurar: conectar.Procurar | None,
) -> Passo:
    nome = f"{cliente}: registration"
    achou, agente, alvo = _registro_legado(cliente, repo, executar)
    if not achou:
        return Passo(nome, "nada", f"no `{LEGADO}` registration")
    if alvo and Path(alvo).resolve() != repo:
        return Passo(
            nome, "aviso", f"the `{LEGADO}` registration points to {alvo}; run `migrate` there"
        )
    quem = agente or conectar.ID_PADRAO[cliente]
    if simular:
        return Passo(nome, "simulado", f"removes `{LEGADO}`, registers `bifrost` as agent {quem}")
    novo = conectar.conectar(
        repo, [cliente], agente=quem, executar=executar, procurar=procurar, forcar=True
    )[0]
    if novo.acao != "conectado":
        return Passo(
            nome, "falhou", f"`{LEGADO}` kept; registering `bifrost` failed: {novo.detalhe}"
        )
    conectar.desconectar(repo, [cliente], executar=executar, procurar=procurar, nome=LEGADO)
    return Passo(nome, "migrado", f"`{LEGADO}` removed, `bifrost` registered as agent {quem}")


def _sobras(repo: Path) -> list[Passo]:
    """What the migration does not rewrite: it only points at it."""
    passos: list[Passo] = []
    r = _git(repo, "grep", "-l", "-z", "-I", "-i", "-E", _PALAVRA_LEGADA)
    arquivos = [a for a in r.stdout.split("\0") if a]
    if arquivos:
        lista = ", ".join(arquivos[:5]) + (" ..." if len(arquivos) > 5 else "")
        passos.append(
            Passo(
                "mentions",
                "aviso",
                f"{len(arquivos)} tracked file(s) still say `{LEGADO}` ({lista}): tool names such "
                f"as `mcp__{LEGADO}__*`, commands and env vars in docs and settings are yours "
                "to rewrite",
            )
        )
    variaveis = sorted(v for v in os.environ if v.startswith("PONTE_"))
    if variaveis:
        passos.append(
            Passo(
                "environment",
                "aviso",
                f"{', '.join(variaveis)} set in this shell: the new names start with BIFROST_",
            )
        )
    return passos


def pendente(repo: Path) -> list[str]:
    """What is still under the old name, without touching anything nor calling a client (the
    `doctor` check)."""
    achados: list[str] = []
    if estado_legado(repo).is_dir():
        achados.append(str(estado_legado(repo)))
    if (repo / _DIR_LEGADO).is_dir():
        achados.append(f"{_DIR_LEGADO}/")
    if _migrar_hook(repo, simular=True).acao == "simulado":
        achados.append("pre-commit hook")
    if _migrar_marcadores(repo, simular=True).acao == "simulado":
        achados.append("plan markers")
    return achados


def migrar(
    repo: Path,
    *,
    simular: bool = False,
    executar: conectar.Executar = conectar.executar_real,
    procurar: conectar.Procurar | None = None,
) -> list[Passo]:
    """Runs every step for `repo` (the main checkout). With `simular`, only reports."""
    etapas: list[Callable[[Path, bool], Passo]] = [
        _migrar_estado,
        _migrar_config,
        _migrar_marcadores,
        _migrar_hook,
    ]
    passos = [etapa(repo, simular) for etapa in etapas]
    passos += [
        _migrar_cliente(c, repo, simular, executar, procurar) for c in conectar.detectar(procurar)
    ]
    return passos + _sobras(repo)
