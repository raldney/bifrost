"""Per-repository configuration: `<repo>/.bifrost/config.toml`, read with `tomllib`.

Missing file = generic defaults. An unknown key or an invalid value is an error that names the key
and the file; it is never ignored silently.
"""

import re
import shlex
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
    (Path(".bifrost") / "state.jsonl").as_posix(),
    (Path(".bifrost") / "memory.jsonl").as_posix(),
    # the names before the English rename: files not migrated yet are still guarded
    (Path(".bifrost") / "estado.jsonl").as_posix(),
    (Path(".bifrost") / "memoria.jsonl").as_posix(),
)
DEFAULT_BRANCH_PATTERN = r"feat/[a-z0-9]+-(?P<phase>.+)"
FILES_PLACEHOLDER = "{files}"
AGENT_PLACEHOLDER = "{agent}"
DEFAULT_COMMON_RULES = Path("_common.md")
_LEGACY_COMMON_RULES = Path("_comum.md")  # the default before the English rename
_SLOT = re.compile(r"\{slot(?:\+(\d+))?\}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LEGACY_FILES_PLACEHOLDER = "{arquivos}"

# Old (Portuguese) spelling -> English key. The old one is still read; `legacy_keys` lists it.
_TOP_ALIASES = {
    "criticos": "critical_paths",
    "branches_protegidas": "protected_branches",
    "integrar": "integration_script",
    "fichas_glob": "units_glob",
    "comum": "common_rules",
    "branch_padrao": "branch_pattern",
    "limite_agentes": "max_agents",
    "max_rodadas": "max_rounds",
    "touches_vazio": "empty_touches",
}
_TABLE_ALIASES = {
    "review_gate": {"comandos": "commands", "extensoes": "extensions"},
    "merge": {"depois": "after"},
    "sync": {"destino": "destination", "nome": "name", "intervalo": "interval", "reter": "keep"},
    "specs": {
        "proibir_padroes": "forbidden_patterns",
        "exigir_caminhos_existentes": "required_existing_paths",
    },
}
_FORBIDDEN_ALIASES = {"padrao": "pattern", "motivo": "reason"}
_EMPTY_TOUCHES_VALUES = {"recusar": "refuse", "livre": "allow"}


DEFAULT_TESTS_GLOB = (
    "tests/**",
    "test/**",
    "**/test_*",
    "**/*_test.*",
    "**/*.test.*",
    "**/*.spec.*",
)


@dataclass(frozen=True)
class ReviewGate:
    """Quality gate run by `request_review` over the files the phase changed (`[review_gate]`)."""

    commands: tuple[str, ...] = ()  # each one must contain {files}
    cwd: Path = Path()  # relative to the repo (worktree); paths are passed relative to it
    extensions: tuple[str, ...] = (".py",)
    timeout_s: int = 300  # for each command
    total_timeout_s: int | None = None  # for the whole gate; absent = no total limit
    # run as they are on every request (the test suite): bifrost keeps command, exit code and the
    # tail of the output with the review, so "the tests pass" is not the author's word
    verify: tuple[str, ...] = ()
    # a deleted file that matches one of these is reported to the reviewer as a removed test
    tests_glob: tuple[str, ...] = DEFAULT_TESTS_GLOB


@dataclass(frozen=True)
class MergeCfg:
    """`[merge]`: what `bifrost merge` (or `bifrost pr open` when `strategy = "pr"`) does."""

    strategy: str = "direct"  # "direct" (git merge --no-ff + push) or "pr" (push branch + gh pr)
    pr_draft: bool = False  # only for strategy = "pr": open PRs as draft by default
    pr_require_owner: bool = False  # only for strategy = "pr": require TTY y/N before opening PR
    checks: tuple[str, ...] = ()  # run in the phase's worktree (under `cwd`); empty = nothing
    cwd: Path = Path()
    worktree: Path | None = None  # integration checkout; absent = the repo's current checkout
    worktrees: dict[str, Path] = field(default_factory=dict[str, Path])  # base -> checkout
    after: tuple[str, ...] = ()  # hooks after the merge/PR (BIFROST_* in the environment)


@dataclass(frozen=True)
class SyncCfg:
    """`[sync]`: native backup/sync of the state database (see README, "Sync")."""

    destination: str  # "s3://bucket/prefix" or "dir:/absolute/path"
    name: str | None = None  # stable repository key at the destination; None = derived
    interval: int = 60  # seconds between automatic pushes when the state changed; 0 = manual only
    keep: int = 30  # snapshots kept at the destination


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
class LaneRoute:
    """Explicit `(implementers, reviewers)` override for one lane in `[routing.lanes.<lane>]`."""

    implementers: tuple[str, ...] = ()
    reviewers: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutingCfg:
    """`[routing]`: automatic agent-to-Norn assignment by lane, touches and criticality."""

    auto_assign: bool = False
    default_implementers: tuple[str, ...] = ("claude", "gemini")
    default_reviewers: tuple[str, ...] = ("claude", "gemini")
    lanes: dict[str, LaneRoute] = field(default_factory=dict[str, LaneRoute])


@dataclass(frozen=True)
class Config:
    # item with a trailing "/" = directory prefix; without a trailing "/" = exact file path
    critical_paths: tuple[str, ...] = ()
    protected_branches: frozenset[str] = frozenset({"main", "master"})
    integration_script: Path | None = None  # integration script, relative to the repo
    units_glob: str = "ut-*.md"
    specs_glob: str = "SPEC-*.md"
    common_rules: Path = DEFAULT_COMMON_RULES  # common execution rules, next to the units
    branch_pattern: str = DEFAULT_BRANCH_PATTERN  # regex with the `phase` group
    max_agents: int = 3
    max_rounds: int = 3  # returns (changes_requested) per phase before calling the owner
    empty_touches: str = "refuse"  # phase without `touches`: "refuse" (default) or "allow"
    merge: MergeCfg = MergeCfg()
    review_gate: ReviewGate | None = None  # absent = bifrost runs nothing (it is generic)
    specs: dict[str, Any] = field(
        default_factory=dict[str, Any]
    )  # `[specs]` table, read by specs.py
    sync: SyncCfg | None = None  # absent = the feature is off
    docs: DocsCfg = DocsCfg()
    # `[phase_env]`: extra variables `start_phase` hands to the agent; `{agent}` is its id,
    # `{phase}` the phase and `{slot}` / `{slot+N}` a small number no other running phase has
    phase_env: dict[str, str] = field(default_factory=dict[str, str])
    max_changed_files: int = 0  # a review with more changed files is refused; 0 = no limit
    max_changed_lines: int = 0  # the same for added + removed lines; 0 = no limit
    review_other_family: bool = False  # the reviewer must be of another agent family
    shared_paths: tuple[str, ...] = ()  # globs that never make two phases contend for files
    stalled_after_minutes: int = 120  # a phase in progress with no commit for this long is stalled
    # a returned or blocked phase whose author's claim ran out this long ago can be taken by
    # another agent; 0 = never
    returned_expiry_minutes: int = 0
    plan_review: bool = False  # every phase needs an approved plan before its code review
    plan_reviewer: str = "agent"  # who approves a plan: "agent" (another agent) or "owner"
    routing: RoutingCfg = field(default_factory=RoutingCfg)

    def common_rules_file(self, units_dir: Path) -> Path:
        """The common rules of the units in `units_dir`. With the default name, a directory that
        only has the old default (`_comum.md`) keeps using it."""
        path = units_dir / self.common_rules
        legacy = units_dir / _LEGACY_COMMON_RULES
        if self.common_rules == DEFAULT_COMMON_RULES and not path.exists() and legacy.exists():
            return legacy
        return path

    def phase_environment(self, agent: str, phase: str = "", slot: int = 0) -> dict[str, str]:
        """`[phase_env]` with `{agent}`, `{phase}` and `{slot}` / `{slot+N}` filled in."""

        def fill(text: str) -> str:
            text = text.replace(AGENT_PLACEHOLDER, agent).replace("{phase}", phase)
            return _SLOT.sub(lambda m: str(slot + int(m.group(1) or 0)), text)

        return {k: fill(v) for k, v in self.phase_env.items()}

    def is_critical(self, file: str) -> bool:
        """`critical_paths`: an item ending in "/" matches everything under the directory; the
        others, only the file. The built-ins (`.bifrost/*` and the `integration_script`) are added,
        and the config cannot turn them off."""
        script = (self.integration_script.as_posix(),) if self.integration_script else ()
        return file in BUILTIN_CRITICAL + script or any(
            file.startswith(c) if c.endswith("/") else file == c for c in self.critical_paths
        )


def _integer(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"'{key}' must be an integer >= 1, got {value!r}")
    return value


def _count(key: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"'{key}' must be an integer >= 0 (0 = off), got {value!r}")
    return value


def _flag(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{key}' must be true or false, got {value!r}")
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


def command_list(key: str, value: Any) -> tuple[str, ...]:
    """Commands run exactly as written (`[review_gate].verify`, a unit's `checks`): a list of
    non-blank, well quoted strings. `{files}` is refused: nothing would replace it."""
    if isinstance(value, tuple):
        value = list(cast("tuple[Any, ...]", value))
    commands = _items_tuple(key, value)
    for c in commands:
        if FILES_PLACEHOLDER in c or _LEGACY_FILES_PLACEHOLDER in c:
            raise ValueError(
                f"'{key}': {c!r} runs as written and takes no {FILES_PLACEHOLDER}; "
                "a command over the changed files goes in `[review_gate].commands`"
            )
        try:
            shlex.split(c)
        except ValueError as e:
            raise ValueError(f"'{key}': {c!r} is not a valid command ({e})") from e
    return commands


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
    if "phase" in compiled.groupindex:
        return pattern
    if "fase" not in compiled.groupindex:
        raise ValueError(f"'{key}' needs the named group (?P<phase>...), got {pattern!r}")
    return pattern.replace("(?P<fase>", "(?P<phase>")  # the old group name, same meaning


def branch_phase(pattern: str, branch: str) -> str | None:
    """The `phase` group of `pattern` (or the old `fase` one) when the whole branch matches."""
    m = re.fullmatch(pattern, branch)
    if m is None:
        return None
    return m.group("phase" if "phase" in m.re.groupindex else "fase")


def _empty_touches(key: str, value: Any) -> str:
    value = _EMPTY_TOUCHES_VALUES.get(value, value) if isinstance(value, str) else value
    if value not in ("refuse", "allow"):
        raise ValueError(f'\'{key}\' must be "refuse" or "allow", got {value!r}')
    return str(value)


def _plan_reviewer(key: str, value: Any) -> str:
    if value not in ("agent", "owner"):
        raise ValueError(f'\'{key}\' must be "agent" or "owner", got {value!r}')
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
    valid = {
        "commands", "cwd", "extensions", "timeout_s", "total_timeout_s", "verify", "tests_glob",
    }  # fmt: skip
    unknown_keys = sorted(set(table) - valid)
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    raw_commands = _items_tuple(f"{key}.commands", table.get("commands", []))
    verify = command_list(f"{key}.verify", table.get("verify", []))
    if not raw_commands and not verify:
        raise ValueError(f"'{key}' needs at least one command in `commands` or `verify`")
    commands = tuple(c.replace(_LEGACY_FILES_PLACEHOLDER, FILES_PLACEHOLDER) for c in raw_commands)
    for c in commands:
        if FILES_PLACEHOLDER not in c:
            raise ValueError(f"'{key}.commands': {c!r} needs the {FILES_PLACEHOLDER} placeholder")
    cwd = _relative_path(f"{key}.cwd", table["cwd"]) if "cwd" in table else Path()
    ext = _items_tuple(f"{key}.extensions", table.get("extensions", [".py"]))
    timeout = _integer(f"{key}.timeout_s", table["timeout_s"]) if "timeout_s" in table else 300
    total = None
    if "total_timeout_s" in table:
        total = _integer(f"{key}.total_timeout_s", table["total_timeout_s"])
    globs = table.get("tests_glob", list(DEFAULT_TESTS_GLOB))
    return ReviewGate(
        commands=commands,
        cwd=cwd,
        extensions=ext,
        timeout_s=timeout,
        total_timeout_s=total,
        verify=verify,
        tests_glob=_items_tuple(f"{key}.tests_glob", globs),
    )


def _merge_strategy(key: str, value: Any) -> str:
    if value not in ("direct", "pr"):
        raise ValueError(f'\'{key}\' must be "direct" or "pr", got {value!r}')
    return str(value)


def _boolean(key: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{key}' must be a boolean, got {value!r}")
    return value


def _merge(key: str, value: Any) -> MergeCfg:
    t = _table(key, value)
    unknown_keys = sorted(
        set(t)
        - {
            "strategy",
            "pr_draft",
            "pr_require_owner",
            "checks",
            "cwd",
            "worktree",
            "worktrees",
            "after",
        }
    )
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    return MergeCfg(
        strategy=_merge_strategy(f"{key}.strategy", t["strategy"]) if "strategy" in t else "direct",
        pr_draft=_boolean(f"{key}.pr_draft", t["pr_draft"]) if "pr_draft" in t else False,
        pr_require_owner=(
            _boolean(f"{key}.pr_require_owner", t["pr_require_owner"])
            if "pr_require_owner" in t
            else False
        ),
        checks=_items_tuple(f"{key}.checks", t.get("checks", [])),
        cwd=_relative_path(f"{key}.cwd", t["cwd"]) if "cwd" in t else Path(),
        worktree=Path(_text(f"{key}.worktree", t["worktree"])) if "worktree" in t else None,
        worktrees={
            str(k): Path(_text(f"{key}.worktrees.{k}", v))
            for k, v in _table(f"{key}.worktrees", t.get("worktrees", {})).items()
        },
        after=_items_tuple(f"{key}.after", t.get("after", [])),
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
    unknown_keys = sorted(set(t) - {"destination", "name", "interval", "keep"})
    if unknown_keys:
        raise ValueError(f"'{key}.{unknown_keys[0]}' is not a valid key")
    if "destination" not in t:
        raise ValueError(f"'{key}.destination' is required")
    return SyncCfg(
        destination=_sync_destination(f"{key}.destination", t["destination"]),
        name=_sync_name(f"{key}.name", t["name"]) if "name" in t else None,
        interval=_sync_interval(f"{key}.interval", t["interval"]) if "interval" in t else 60,
        keep=_integer(f"{key}.keep", t["keep"]) if "keep" in t else 30,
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


def _phase_env(key: str, value: Any) -> dict[str, str]:
    output: dict[str, str] = {}
    for name, text in _table(key, value).items():
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"'{key}.{name}' is not a valid environment variable name")
        if name == "BIFROST_AGENT":
            raise ValueError(f"'{key}.{name}' is set by bifrost and cannot be overridden")
        if not isinstance(text, str):
            raise ValueError(f"'{key}.{name}' must be a string, got {text!r}")
        output[name] = text
    return output


def _routing(key: str, value: Any) -> RoutingCfg:
    t = _table(key, value)
    unknown = sorted(set(t) - {"auto_assign", "default_implementers", "default_reviewers", "lanes"})
    if unknown:
        raise ValueError(f"'{key}.{unknown[0]}' is not a valid key")
    auto_assign = _boolean(f"{key}.auto_assign", t["auto_assign"]) if "auto_assign" in t else False
    def_impl = (
        _items_tuple(f"{key}.default_implementers", t["default_implementers"])
        if "default_implementers" in t
        else ("claude", "gemini")
    )
    def_rev = (
        _items_tuple(f"{key}.default_reviewers", t["default_reviewers"])
        if "default_reviewers" in t
        else ("claude", "gemini")
    )
    lanes: dict[str, LaneRoute] = {}
    for lane_name, raw_lane in _table(f"{key}.lanes", t.get("lanes", {})).items():
        lt = _table(f"{key}.lanes.{lane_name}", raw_lane)
        bad = sorted(set(lt) - {"implementers", "reviewers"})
        if bad:
            raise ValueError(f"'{key}.lanes.{lane_name}.{bad[0]}' is not a valid key")
        lanes[str(lane_name).strip().lower()] = LaneRoute(
            implementers=_items_tuple(
                f"{key}.lanes.{lane_name}.implementers", lt.get("implementers", [])
            ),
            reviewers=_items_tuple(f"{key}.lanes.{lane_name}.reviewers", lt.get("reviewers", [])),
        )
    return RoutingCfg(
        auto_assign=auto_assign,
        default_implementers=def_impl,
        default_reviewers=def_rev,
        lanes=lanes,
    )


_READERS: dict[str, Callable[[str, Any], Any]] = {
    "critical_paths": _items_tuple,
    "protected_branches": _item_set,
    "integration_script": _relative_path,
    "units_glob": _text,
    "specs_glob": _text,
    "common_rules": _relative_path,
    "branch_pattern": _regex,
    "max_agents": _integer,
    "max_rounds": _integer,
    "empty_touches": _empty_touches,
    "specs": _table,
    "review_gate": _review_gate,
    "merge": _merge,
    "sync": _sync,
    "docs": _docs,
    "phase_env": _phase_env,
    "max_changed_files": _count,
    "max_changed_lines": _count,
    "review_other_family": _flag,
    "shared_paths": _items_tuple,
    "stalled_after_minutes": _integer,
    "returned_expiry_minutes": _count,
    "plan_review": _flag,
    "plan_reviewer": _plan_reviewer,
    "routing": _routing,
}


def _rename(
    table: dict[str, Any],
    aliases: dict[str, str],
    where: str,
    found: list[tuple[str, str]],
    new_where: str | None = None,
) -> dict[str, Any]:
    """Renames the old keys of `table` to the English ones. Both spellings of one key is an error
    (as in the front matter); every old key used is added to `found` as (old, new)."""
    output = dict(table)
    here = where if new_where is None else new_where
    for old, new in aliases.items():
        if old not in output:
            continue
        if new in output:
            raise ValueError(
                f"'{where}{old}' and '{here}{new}' are the same setting: write only '{here}{new}'"
            )
        output[new] = output.pop(old)
        found.append((f"{where}{old}", f"{here}{new}"))
    return output


def _rename_specs(raw: dict[str, Any], found: list[tuple[str, str]]) -> dict[str, Any]:
    specs = _rename(raw, _TABLE_ALIASES["specs"], "specs.", found)
    items = specs.get("forbidden_patterns")
    if isinstance(items, list):
        renamed: list[Any] = []
        for item in cast(list[Any], items):
            renamed.append(
                _rename(cast(dict[str, Any], item), _FORBIDDEN_ALIASES,
                        "specs.proibir_padroes.", found, "specs.forbidden_patterns.")
                if isinstance(item, dict)
                else item
            )  # fmt: skip
        specs["forbidden_patterns"] = renamed
    return specs


def _normalize(raw: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """The TOML with every old key (and old value) replaced by the English one, plus the list of
    what was replaced, as (old, new)."""
    found: list[tuple[str, str]] = []
    output = _rename(raw, _TOP_ALIASES, "", found)
    for name, aliases in _TABLE_ALIASES.items():
        value = output.get(name)
        if not isinstance(value, dict):
            continue
        table = cast(dict[str, Any], value)
        output[name] = (
            _rename_specs(table, found)
            if name == "specs"
            else _rename(table, aliases, f"{name}.", found)
        )
    value = output.get("empty_touches")
    if (
        isinstance(value, str)
        and value in _EMPTY_TOUCHES_VALUES
        and not any(new == "empty_touches" for _, new in found)
    ):
        found.append(
            (f"empty_touches = {value}", f"empty_touches = {_EMPTY_TOUCHES_VALUES[value]}")
        )
    pattern = output.get("branch_pattern")
    if isinstance(pattern, str) and "(?P<fase>" in pattern and "(?P<phase>" not in pattern:
        found.append(("branch_pattern: (?P<fase>)", "branch_pattern: (?P<phase>)"))
    gate = output.get("review_gate")
    if isinstance(gate, dict) and any(
        isinstance(c, str) and _LEGACY_FILES_PLACEHOLDER in c
        for c in cast(list[Any], cast(dict[str, Any], gate).get("commands") or [])
    ):
        found.append((f"review_gate.commands: {_LEGACY_FILES_PLACEHOLDER}", FILES_PLACEHOLDER))
    return output, found


def _parse_toml(text: str, source: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise BifrostError(f"{source}: invalid TOML ({e})", code="CONFIG_INVALID") from e


def _read_toml(file: Path) -> dict[str, Any]:
    return _parse_toml(file.read_text(encoding="utf-8"), str(file))


def legacy_keys(repo: Path) -> list[tuple[str, str]]:
    """The old (Portuguese) spellings the repository's config still uses, as (old, new), for the
    `doctor` warning. Never raises: a broken config is reported elsewhere."""
    file = repo / FILE
    if not file.is_file():
        return []
    try:
        return _normalize(_read_toml(file))[1]
    except BifrostError, ValueError, OSError:
        return []


def load_or_default(repo: Path) -> Config:
    """`load`, with the defaults in place of a config that cannot be read. For read-only views
    that must keep working while the owner fixes the file (the error shows where it is used)."""
    try:
        return load(repo)
    except BifrostError:
        return Config()


def load(repo: Path) -> Config:
    """Reads `<repo>/.bifrost/config.toml`; without the file, returns the defaults. The old
    (Portuguese) keys and values are accepted as aliases."""
    file = repo / FILE
    if not file.is_file():
        return Config()
    return parse(file.read_text(encoding="utf-8"), str(file))


def parse(text: str, source: str) -> Config:
    """The config written in `text`; `source` says where it was read, in the error messages."""
    raw = _parse_toml(text, source)
    try:
        raw, _ = _normalize(raw)
    except ValueError as e:
        raise BifrostError(f"{source}: {e}", code="CONFIG_INVALID") from e
    if "factory" in raw:  # a branch must not choose what runs unattended on the owner's machine
        # here, not at the top: `bifrost.brain` imports `core`, which imports this module
        from bifrost.brain.config import user_config_path

        raise BifrostError(
            f'[factory] goes in {user_config_path()} as [factory."<repo root>"], '
            f"never in {source}",
            code="CONFIG_INVALID",
        )
    unknown_keys = sorted(set(raw) - set(_READERS))
    if unknown_keys:
        raise BifrostError(
            f"{source}: unknown key '{unknown_keys[0]}' (valid keys: {', '.join(_READERS)})",
            code="CONFIG_INVALID",
        )
    try:
        values = {k: _READERS[k](k, v) for k, v in raw.items()}
    except ValueError as e:
        raise BifrostError(f"{source}: {e}", code="CONFIG_INVALID") from e
    return Config(**values)
