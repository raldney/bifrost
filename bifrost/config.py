"""Per-repository configuration: `<repo>/.bifrost/config.toml`, read with `tomllib`.

Missing file = generic defaults. An unknown key or an invalid value is an error that names the key
and the file; it is never ignored silently.
"""

import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from bifrost.erros import ErroBifrost

ARQUIVO = Path(".bifrost") / "config.toml"
# Always critical; the config cannot remove them: editing them changes bifrost's own guards.
EMBUTIDOS_CRITICOS = (
    ARQUIVO.as_posix(),
    (Path(".bifrost") / "estado.jsonl").as_posix(),
    (Path(".bifrost") / "memoria.jsonl").as_posix(),
)
BRANCH_PADRAO = r"feat/[a-z0-9]+-(?P<fase>.+)"


@dataclass(frozen=True)
class ReviewGate:
    """Quality gate run by `request_review` over the files the phase changed (`[review_gate]`)."""

    comandos: tuple[str, ...]  # each one must contain {arquivos}
    cwd: Path = Path()  # relative to the repo (worktree); paths are passed relative to it
    extensoes: tuple[str, ...] = (".py",)
    timeout_s: int = 300


@dataclass(frozen=True)
class MergeCfg:
    """`[merge]`: what the native `bifrost merge` does besides `git merge --no-ff` + push."""

    checks: tuple[str, ...] = ()  # run in the phase's worktree (under `cwd`); empty = nothing
    cwd: Path = Path()
    worktree: Path | None = None  # integration checkout; absent = the repo's current checkout
    worktrees: dict[str, Path] = field(default_factory=dict[str, Path])  # base -> checkout
    depois: tuple[str, ...] = ()  # hooks after the merge (BIFROST_* in the environment)


@dataclass(frozen=True)
class SyncCfg:
    """`[sync]`: native backup/sync of the state database (see README, "Sync")."""

    destino: str  # "s3://bucket/prefix" or "dir:/absolute/path"
    nome: str | None = None  # stable repository key at the destination; None = derived
    intervalo: int = 60  # seconds between automatic pushes when the state changed; 0 = manual only
    reter: int = 30  # snapshots kept at the destination


@dataclass(frozen=True)
class DocsCfg:
    """`[docs]`: where `bifrost docs check` finds each kind of document (repo-root globs)."""

    plans_glob: tuple[str, ...] = ("docs/plans/*.md",)
    units_glob: tuple[str, ...] = ("docs/plans/unidades/ut-*.md",)
    specs_glob: tuple[str, ...] = ("docs/specs/*/SPEC-*.md",)
    decisions_glob: tuple[str, ...] = ("docs/decisions/*.md",)
    runbooks_glob: tuple[str, ...] = ("docs/runbooks/*.md",)
    path_roots: tuple[str, ...] = ("backend", "frontend", "docs", "infra")  # cited paths checked


@dataclass(frozen=True)
class Config:
    # item with a trailing "/" = directory prefix; without a trailing "/" = exact file path
    criticos: tuple[str, ...] = ()
    branches_protegidas: frozenset[str] = frozenset({"main", "master"})
    integrar: Path | None = None  # integration script, relative to the repo
    fichas_glob: str = "ut-*.md"
    specs_glob: str = "SPEC-*.md"
    comum: Path = Path("_comum.md")  # common execution rules, next to the fichas
    branch_padrao: str = BRANCH_PADRAO  # regex with the `fase` group
    limite_agentes: int = 3
    max_rodadas: int = 3  # returns (changes_requested) per phase before calling the owner
    touches_vazio: str = "recusar"  # phase without `touches`: "recusar" (default) or "livre"
    merge: MergeCfg = MergeCfg()
    review_gate: ReviewGate | None = None  # absent = bifrost runs nothing (it is generic)
    specs: dict[str, Any] = field(
        default_factory=dict[str, Any]
    )  # `[specs]` table, read by specs.py
    sync: SyncCfg | None = None  # absent = the feature is off
    docs: DocsCfg = DocsCfg()

    def e_critico(self, arquivo: str) -> bool:
        """`criticos`: an item ending in "/" matches everything under the directory; the others,
        only the file. The built-ins (`.bifrost/*` and the `integrar` script) are added, and the
        config cannot turn them off."""
        embutidos = EMBUTIDOS_CRITICOS + ((self.integrar.as_posix(),) if self.integrar else ())
        return arquivo in embutidos or any(
            arquivo.startswith(c) if c.endswith("/") else arquivo == c for c in self.criticos
        )


def _inteiro(chave: str, valor: Any) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < 1:
        raise ValueError(f"'{chave}' must be an integer >= 1, got {valor!r}")
    return valor


def _texto(chave: str, valor: Any) -> str:
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(f"'{chave}' must be a non-empty string, got {valor!r}")
    return valor


def _lista(chave: str, valor: Any) -> list[str]:
    if isinstance(valor, list):
        itens = cast(list[Any], valor)  # only each item's type is checked right below
        if all(isinstance(x, str) for x in itens):
            return [x for x in itens if isinstance(x, str)]
    raise ValueError(f"'{chave}' must be a list of strings, got {valor!r}")


def _itens(chave: str, valor: Any) -> list[str]:
    itens = _lista(chave, valor)
    if any(not x.strip() for x in itens):
        raise ValueError(
            f"'{chave}' does not accept an empty or whitespace-only item, got {valor!r}"
        )
    return itens


def _caminho_relativo(chave: str, valor: Any) -> Path:
    caminho = Path(_texto(chave, valor))
    if caminho.is_absolute() or ".." in caminho.parts:
        raise ValueError(
            f"'{chave}' must be a path relative to the repo, without '..' "
            f"(got {valor!r}); the script must stay inside the repository"
        )
    return caminho


def _regex(chave: str, valor: Any) -> str:
    padrao = _texto(chave, valor)
    try:
        compilado = re.compile(padrao)
    except re.error as e:
        raise ValueError(f"'{chave}' is not a valid regex ({e})") from e
    if "fase" not in compilado.groupindex:
        raise ValueError(f"'{chave}' needs the named group (?P<fase>...), got {padrao!r}")
    return padrao


def _touches_vazio(chave: str, valor: Any) -> str:
    if valor not in ("recusar", "livre"):
        raise ValueError(f'\'{chave}\' must be "recusar" or "livre", got {valor!r}')
    return str(valor)


def _tabela(chave: str, valor: Any) -> dict[str, Any]:
    if isinstance(valor, dict):
        return dict(cast(dict[str, Any], valor))
    raise ValueError(f"'{chave}' must be a table, got {valor!r}")


def _tupla_de_itens(chave: str, valor: Any) -> tuple[str, ...]:
    return tuple(_itens(chave, valor))


def _conjunto_de_itens(chave: str, valor: Any) -> frozenset[str]:
    return frozenset(_itens(chave, valor))


def _review_gate(chave: str, valor: Any) -> ReviewGate:
    tabela = _tabela(chave, valor)
    desconhecidas = sorted(set(tabela) - {"comandos", "cwd", "extensoes", "timeout_s"})
    if desconhecidas:
        raise ValueError(f"'{chave}.{desconhecidas[0]}' is not a valid key")
    comandos = _tupla_de_itens(f"{chave}.comandos", tabela.get("comandos"))
    if not comandos:
        raise ValueError(f"'{chave}.comandos' must have at least one command")
    for c in comandos:
        if "{arquivos}" not in c:
            raise ValueError(f"'{chave}.comandos': {c!r} needs the {{arquivos}} placeholder")
    cwd = _caminho_relativo(f"{chave}.cwd", tabela["cwd"]) if "cwd" in tabela else Path()
    ext = _tupla_de_itens(f"{chave}.extensoes", tabela.get("extensoes", [".py"]))
    timeout = _inteiro(f"{chave}.timeout_s", tabela["timeout_s"]) if "timeout_s" in tabela else 300
    return ReviewGate(comandos=comandos, cwd=cwd, extensoes=ext, timeout_s=timeout)


def _merge(chave: str, valor: Any) -> MergeCfg:
    t = _tabela(chave, valor)
    desconhecidas = sorted(set(t) - {"checks", "cwd", "worktree", "worktrees", "depois"})
    if desconhecidas:
        raise ValueError(f"'{chave}.{desconhecidas[0]}' is not a valid key")
    return MergeCfg(
        checks=_tupla_de_itens(f"{chave}.checks", t.get("checks", [])),
        cwd=_caminho_relativo(f"{chave}.cwd", t["cwd"]) if "cwd" in t else Path(),
        worktree=Path(_texto(f"{chave}.worktree", t["worktree"])) if "worktree" in t else None,
        worktrees={
            str(k): Path(_texto(f"{chave}.worktrees.{k}", v))
            for k, v in _tabela(f"{chave}.worktrees", t.get("worktrees", {})).items()
        },
        depois=_tupla_de_itens(f"{chave}.depois", t.get("depois", [])),
    )


_NOME_SYNC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _destino_sync(chave: str, valor: Any) -> str:
    destino = _texto(chave, valor)
    if destino.startswith("dir:"):
        if not Path(destino[4:]).is_absolute():
            raise ValueError(f"'{chave}' needs an absolute path after 'dir:', got {valor!r}")
        return destino
    if destino.startswith("s3://"):
        if not destino[5:].split("/", 1)[0]:
            raise ValueError(f"'{chave}' needs a bucket after 's3://', got {valor!r}")
        return destino
    raise ValueError(f"'{chave}' must start with 's3://' or 'dir:', got {valor!r}")


def _nome_sync(chave: str, valor: Any) -> str:
    nome = _texto(chave, valor)
    if not _NOME_SYNC.fullmatch(nome):
        raise ValueError(
            f"'{chave}' may only have letters, digits, '.', '_' and '-', got {valor!r}"
        )
    return nome


def _intervalo_sync(chave: str, valor: Any) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int) or valor < 0:
        raise ValueError(f"'{chave}' must be an integer >= 0 (0 = manual only), got {valor!r}")
    return valor


def _sync(chave: str, valor: Any) -> SyncCfg:
    t = _tabela(chave, valor)
    desconhecidas = sorted(set(t) - {"destino", "nome", "intervalo", "reter"})
    if desconhecidas:
        raise ValueError(f"'{chave}.{desconhecidas[0]}' is not a valid key")
    if "destino" not in t:
        raise ValueError(f"'{chave}.destino' is required")
    return SyncCfg(
        destino=_destino_sync(f"{chave}.destino", t["destino"]),
        nome=_nome_sync(f"{chave}.nome", t["nome"]) if "nome" in t else None,
        intervalo=_intervalo_sync(f"{chave}.intervalo", t["intervalo"]) if "intervalo" in t else 60,
        reter=_inteiro(f"{chave}.reter", t["reter"]) if "reter" in t else 30,
    )


_CHAVES_DOCS = ("plans_glob", "units_glob", "specs_glob", "decisions_glob", "runbooks_glob")


def _globs(chave: str, valor: Any) -> tuple[str, ...]:
    if isinstance(valor, str):
        return (_texto(chave, valor),)
    return _tupla_de_itens(chave, valor)


def _docs(chave: str, valor: Any) -> DocsCfg:
    t = _tabela(chave, valor)
    desconhecidas = sorted(set(t) - {*_CHAVES_DOCS, "path_roots"})
    if desconhecidas:
        raise ValueError(f"'{chave}.{desconhecidas[0]}' is not a valid key")
    return DocsCfg(**{k: _globs(f"{chave}.{k}", v) for k, v in t.items()})


_LEITORES: dict[str, Callable[[str, Any], Any]] = {
    "criticos": _tupla_de_itens,
    "branches_protegidas": _conjunto_de_itens,
    "integrar": _caminho_relativo,
    "fichas_glob": _texto,
    "specs_glob": _texto,
    "comum": _caminho_relativo,
    "branch_padrao": _regex,
    "limite_agentes": _inteiro,
    "max_rodadas": _inteiro,
    "touches_vazio": _touches_vazio,
    "specs": _tabela,
    "review_gate": _review_gate,
    "merge": _merge,
    "sync": _sync,
    "docs": _docs,
}


def carregar(repo: Path) -> Config:
    """Reads `<repo>/.bifrost/config.toml`; without the file, returns the defaults."""
    arquivo = repo / ARQUIVO
    if not arquivo.is_file():
        return Config()
    try:
        bruto = tomllib.loads(arquivo.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ErroBifrost(f"{arquivo}: invalid TOML ({e})", codigo="CONFIG_INVALID") from e
    desconhecidas = sorted(set(bruto) - set(_LEITORES))
    if desconhecidas:
        raise ErroBifrost(
            f"{arquivo}: unknown key '{desconhecidas[0]}' (valid keys: {', '.join(_LEITORES)})",
            codigo="CONFIG_INVALID",
        )
    try:
        valores = {k: _LEITORES[k](k, v) for k, v in bruto.items()}
    except ValueError as e:
        raise ErroBifrost(f"{arquivo}: {e}", codigo="CONFIG_INVALID") from e
    return Config(**valores)
