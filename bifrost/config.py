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

from bifrost.errors import BifrostError

FILE = Path(".bifrost") / "config.toml"
# Always critical; the config cannot remove them: editing them changes bifrost's own guards.
BUILTIN_CRITICAL = (
    FILE.as_posix(),
    (Path(".bifrost") / "estado.jsonl").as_posix(),
    (Path(".bifrost") / "memoria.jsonl").as_posix(),
)
DEFAULT_BRANCH_PATTERN = r"feat/[a-z0-9]+-(?P<fase>.+)"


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
    comum: Path = Path("_comum.md")  # common execution rules, next to the units
    branch_padrao: str = DEFAULT_BRANCH_PATTERN  # regex with the `fase` group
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

    def is_critical(self, file: str) -> bool:
        """`criticos`: an item ending in "/" matches everything under the directory; the others,
        only the file. The built-ins (`.bifrost/*` and the `integrar` script) are added, and the
        config cannot turn them off."""
        built_in = BUILTIN_CRITICAL + ((self.integrar.as_posix(),) if self.integrar else ())
        return file in built_in or any(
            file.startswith(c) if c.endswith("/") else file == c for c in self.criticos
        )


def _integer(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"'{key}' must be an integer >= 1, got {value!r}")
    return value


def _text(key: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"'{key}' must be a non-empty string, got {value!r}")
    return value


def _str_list(key: str, value: Any) -> list[str]:
    if isinstance(value, list):
        items = cast(list[Any], value)  # only each item's type is checked right below
        if all(isinstance(x, str) for x in items):
            return [x for x in items if isinstance(x, str)]
    raise ValueError(f"'{key}' must be a list of strings, got {value!r}")


def _items(key: str, value: Any) -> list[str]:
    items = _str_list(key, value)
    if any(not x.strip() for x in items):
        raise ValueError(f"'{key}' does not accept an empty or whitespace-only item, got {value!r}")
    return items


def _relative_path(key: str, value: Any) -> Path:
    path = Path(_text(key, value))
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(
            f"'{key}' must be a path relative to the repo, without '..' "
            f"(got {value!r}); the script must stay inside the repository"
        )
    return path


def _regex(key: str, value: Any) -> str:
    pattern = _text(key, value)
    try:
        compiled = re.compile(pattern)
    except re.error as e:
        raise ValueError(f"'{key}' is not a valid regex ({e})") from e
    if "fase" not in compiled.groupindex:
        raise ValueError(f"'{key}' needs the named group (?P<fase>...), got {pattern!r}")
    return pattern


def _empty_touches(key: str, value: Any) -> str:
    if value not in ("recusar", "livre"):
        raise ValueError(f'\'{key}\' must be "recusar" or "livre", got {value!r}')
    return str(value)


def _table(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(cast(dict[str, Any], value))
    raise ValueError(f"'{key}' must be a table, got {value!r}")


def _items_tuple(key: str, value: Any) -> tuple[str, ...]:
    return tuple(_items(key, value))


def _item_set(key: str, value: Any) -> frozenset[str]:
    return frozenset(_items(key, value))


def _review_gate(key: str, value: Any) -> ReviewGate:
    table = _table(key, value)
    unknown_keys = sorted(set(table) - {"comandos", "cwd", "extensoes", "timeout_s"})
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    commands = _items_tuple(f"{key}.comandos", table.get("comandos"))
    if not commands:
        raise ValueError(f"'{key}.comandos' must have at least one command")
    for c in commands:
        if "{arquivos}" not in c:
            raise ValueError(f"'{key}.comandos': {c!r} needs the {{arquivos}} placeholder")
    cwd = _relative_path(f"{key}.cwd", table["cwd"]) if "cwd" in table else Path()
    ext = _items_tuple(f"{key}.extensoes", table.get("extensoes", [".py"]))
    timeout = _integer(f"{key}.timeout_s", table["timeout_s"]) if "timeout_s" in table else 300
    return ReviewGate(comandos=commands, cwd=cwd, extensoes=ext, timeout_s=timeout)


def _merge(key: str, value: Any) -> MergeCfg:
    t = _table(key, value)
    unknown_keys = sorted(set(t) - {"checks", "cwd", "worktree", "worktrees", "depois"})
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    return MergeCfg(
        checks=_items_tuple(f"{key}.checks", t.get("checks", [])),
        cwd=_relative_path(f"{key}.cwd", t["cwd"]) if "cwd" in t else Path(),
        worktree=Path(_text(f"{key}.worktree", t["worktree"])) if "worktree" in t else None,
        worktrees={
            str(k): Path(_text(f"{key}.worktrees.{k}", v))
            for k, v in _table(f"{key}.worktrees", t.get("worktrees", {})).items()
        },
        depois=_items_tuple(f"{key}.depois", t.get("depois", [])),
    )


_SYNC_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _sync_destination(key: str, value: Any) -> str:
    destination = _text(key, value)
    if destination.startswith("dir:"):
        if not Path(destination[4:]).is_absolute():
            raise ValueError(f"'{key}' needs an absolute path after 'dir:', got {value!r}")
        return destination
    if destination.startswith("s3://"):
        if not destination[5:].split("/", 1)[0]:
            raise ValueError(f"'{key}' needs a bucket after 's3://', got {value!r}")
        return destination
    raise ValueError(f"'{key}' must start with 's3://' or 'dir:', got {value!r}")


def _sync_name(key: str, value: Any) -> str:
    name = _text(key, value)
    if not _SYNC_NAME.fullmatch(name):
        raise ValueError(f"'{key}' may only have letters, digits, '.', '_' and '-', got {value!r}")
    return name


def _sync_interval(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"'{key}' must be an integer >= 0 (0 = manual only), got {value!r}")
    return value


def _sync(key: str, value: Any) -> SyncCfg:
    t = _table(key, value)
    unknown_keys = sorted(set(t) - {"destino", "nome", "intervalo", "reter"})
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    if "destino" not in t:
        raise ValueError(f"'{key}.destino' is required")
    return SyncCfg(
        destino=_sync_destination(f"{key}.destino", t["destino"]),
        nome=_sync_name(f"{key}.nome", t["nome"]) if "nome" in t else None,
        intervalo=_sync_interval(f"{key}.intervalo", t["intervalo"]) if "intervalo" in t else 60,
        reter=_integer(f"{key}.reter", t["reter"]) if "reter" in t else 30,
    )


_DOCS_KEYS = ("plans_glob", "units_glob", "specs_glob", "decisions_glob", "runbooks_glob")


def _globs(key: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (_text(key, value),)
    return _items_tuple(key, value)


def _docs(key: str, value: Any) -> DocsCfg:
    t = _table(key, value)
    unknown_keys = sorted(set(t) - {*_DOCS_KEYS, "path_roots"})
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    return DocsCfg(**{k: _globs(f"{key}.{k}", v) for k, v in t.items()})


_READERS: dict[str, Callable[[str, Any], Any]] = {
    "criticos": _items_tuple,
    "branches_protegidas": _item_set,
    "integrar": _relative_path,
    "fichas_glob": _text,
    "specs_glob": _text,
    "comum": _relative_path,
    "branch_padrao": _regex,
    "limite_agentes": _integer,
    "max_rodadas": _integer,
    "touches_vazio": _empty_touches,
    "specs": _table,
    "review_gate": _review_gate,
    "merge": _merge,
    "sync": _sync,
    "docs": _docs,
}


def load(repo: Path) -> Config:
    """Reads `<repo>/.bifrost/config.toml`; without the file, returns the defaults."""
    file = repo / FILE
    if not file.is_file():
        return Config()
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise BifrostError(f"{file}: invalid TOML ({e})", code="CONFIG_INVALID") from e
    unknown_keys = sorted(set(raw) - set(_READERS))
    if unknown_keys:
        raise BifrostError(
            f"{file}: unknown key '{unknown_keys[0]}' (valid keys: {', '.join(_READERS)})",
            code="CONFIG_INVALID",
        )
    try:
        values = {k: _READERS[k](k, v) for k, v in raw.items()}
    except ValueError as e:
        raise BifrostError(f"{file}: {e}", code="CONFIG_INVALID") from e
    return Config(**values)
