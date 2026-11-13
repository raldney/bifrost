"""`bifrost init`: prepares a git repository to use bifrost.

Only writes inside the target repository (`.bifrost/config.toml` and `.gitignore`); never registers
MCP clients nor touches user configuration (that is `bifrost connect`'s job).
"""

import dataclasses
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from bifrost import config
from bifrost.erros import ErroBifrost

LINHA_IGNORADA = ".claude/worktrees/"

# One description per Config key; the test requires every dataclass key to be here.
_DESCRICOES: dict[str, str] = {
    "criticos": (
        "Paths that make a review critical (the merge requires --user-ok). An item with a trailing "
        '"/" = directory prefix; without a trailing "/" = exact file.'
    ),
    "branches_protegidas": "Branches request_review refuses to ask a review from.",
    "integrar": (
        "Integration script used by `bifrost merge` (relative to the repo, without ..). "
        "No default; "
        "example:"
    ),
    "fichas_glob": "Pattern of the ficha files read by `bifrost plan`.",
    "specs_glob": "Pattern of the spec files read by `bifrost plan`.",
    "comum": "Common execution rules, relative to the fichas directory.",
    "branch_padrao": "Regex of the phase branch; the named group (?P<fase>...) is required.",
    "limite_agentes": "Phases in progress at the same time (integer >= 1).",
    "max_rodadas": "Returns per phase before calling the owner (integer >= 1).",
    "touches_vazio": (
        'Phase without `touches` and with files in the review: "recusar" (safe) or "livre" '
        "(no check)."
    ),
    "review_gate": (
        "Quality gate run by request_review over the changed files: a table with `comandos` "
        "(each with {arquivos}), `cwd`, `extensoes`, `timeout_s`. Absent = runs nothing."
    ),
    "merge": (
        "Native `bifrost merge`: `checks` (commands run in the phase's worktree), `cwd`, "
        "`worktree` (integration checkout), `depois` (hooks after the merge). Absent = plain merge."
    ),
    "specs": (
        "Project rules for `bifrost specs check` (proibir_padroes, exigir_caminhos_existentes)."
    ),
    "docs": (
        "Where `bifrost docs check` finds each kind of document (globs from the repo root, a "
        "string or a list): `plans_glob`, `units_glob`, `specs_glob`, `decisions_glob`, "
        "`runbooks_glob`, and `path_roots` (roots whose cited paths must exist)."
    ),
    "sync": (
        "Native backup/sync of the state database: `destino` (`s3://bucket/prefix` or "
        "`dir:/abs/path`, required), `nome` (stable repository key), `intervalo` (seconds between "
        "automatic pushes, 0 = manual), `reter` (snapshots kept). Absent = off."
    ),
}
_EXEMPLOS = {
    "integrar": "tools/integrar.sh",
    "review_gate": '{ comandos = ["ruff check {arquivos}"], cwd = ".", timeout_s = 300 }',
    "sync": '{ destino = "dir:/mnt/backup/bifrost", intervalo = 60, reter = 30 }',
    "docs": (
        '{ plans_glob = ["docs/plans/*.md"], units_glob = ["docs/plans/unidades/ut-*.md"], '
        'specs_glob = ["docs/specs/*/SPEC-*.md"], decisions_glob = ["docs/decisions/*.md"], '
        'runbooks_glob = ["docs/runbooks/*.md"], '
        'path_roots = ["backend", "frontend", "docs", "infra"] }'
    ),
    "merge": '{ checks = ["make check"], cwd = ".", worktree = "../integracao", depois = [] }',
}
_BRUTOS = frozenset(
    {"review_gate", "merge", "sync", "docs"}
)  # TOML tables: the example is already TOML text


def _valor(v: Any) -> str:
    if isinstance(v, frozenset):
        return json.dumps(sorted(cast(frozenset[str], v)))
    if isinstance(v, tuple):
        return json.dumps(list(cast(tuple[str, ...], v)))
    return json.dumps(str(v)) if isinstance(v, Path) else json.dumps(v)


def modelo_config() -> str:
    """config.toml text: every key, commented out, with the default (or an example)."""
    padroes = config.Config()
    linhas = [
        "# bifrost configuration for this repository.",
        "# Everything below is commented out and shows the defaults; uncomment what to change.",
        "# An unknown key or an invalid value is an error (bifrost does not ignore it silently).",
        "",
    ]
    for campo in dataclasses.fields(config.Config):
        atual = getattr(padroes, campo.name)
        exemplo = _EXEMPLOS.get(campo.name)
        valor = (
            exemplo
            if campo.name in _BRUTOS
            else _valor(_EXEMPLOS[campo.name] if atual is None else atual)
        )
        linhas += [f"# {_DESCRICOES[campo.name]}", f"# {campo.name} = {valor}", ""]
    return "\n".join(linhas)


@dataclass
class Resultado:
    repo: Path
    config_criada: bool = False
    gitignore_alterado: bool = False
    avisos: list[str] = field(default_factory=list[str])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def _acrescentar_gitignore(repo: Path) -> bool:
    arquivo = repo / ".gitignore"
    texto = arquivo.read_text(encoding="utf-8") if arquivo.is_file() else ""
    if any(x.strip().strip("/") == LINHA_IGNORADA.strip("/") for x in texto.splitlines()):
        return False
    separador = "" if not texto or texto.endswith("\n") else "\n"
    arquivo.write_text(f"{texto}{separador}{LINHA_IGNORADA}\n", encoding="utf-8")
    return True


def iniciar(repo: Path, *, forcar: bool = False) -> Resultado:
    """Prepares `repo`. Idempotent: does not overwrite the existing config without `forcar`."""
    if not repo.is_dir() or _git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise ErroBifrost(f"{repo} is not a git repository (run `git init` first)")
    topo = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    raiz = Path(topo) if topo else repo
    r = Resultado(repo=raiz)
    if _git(raiz, "remote", "get-url", "origin").returncode != 0:
        r.avisos.append(
            "the repository has no `origin`: bifrost needs a published integration branch "
            "(base_branch); set it up with `git remote add origin <url>`"
        )
    arquivo = raiz / config.ARQUIVO
    if forcar or not arquivo.exists():
        arquivo.parent.mkdir(parents=True, exist_ok=True)
        arquivo.write_text(modelo_config(), encoding="utf-8")
        r.config_criada = True
    r.gitignore_alterado = _acrescentar_gitignore(raiz)
    return r
