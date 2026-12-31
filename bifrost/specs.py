"""Checks the plan's units and specs. Knows no project: what is specific to each repo lives in
`.bifrost/config.toml`, section `[specs]`.

Generic rules (always): fields and types of the front matter, repeated `id`, `depends_on` and
`absorbs` citing an id that does not exist, dependency cycle, a unit that absorbs itself or that
absorbs each other with another unit, and a warning for overlapping `touches` between units of the
same lane with no dependency between them. The old spellings (`depende_de`, `absorve`, `toca`...)
are read as aliases; messages quote the spelling the author wrote.

Project rules (without the section, they do not run):

    [[specs.forbidden_patterns]]
    pattern = "TODO"                # regex that must not appear in the text of any unit
    reason = "close before merging"

    [specs]
    required_existing_paths = '`(src/[\\w./-]+)`'   # regex with one group: the cited path

The cited path must exist at the repository root or match a glob of the unit's `touches`.
"""

import fnmatch
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any, TypeGuard, cast

from bifrost import config as config_module
from bifrost import frontmatter, plan
from bifrost.errors import BifrostError

CONFIG = Path(".bifrost") / "config.toml"
_LISTS = ("depends_on", "absorbs", "touches", "checks")
_FLAGS = ("critical", "plan_review")
_DESCRIPTION = {"priority": "integer", **dict.fromkeys(_FLAGS, "true or false")}
_DESCRIPTION.update({field_name: "list of strings" for field_name in _LISTS})


@dataclass(frozen=True, slots=True)
class Problem:
    level: str  # "error" or "warning"
    file: str
    field_name: str
    message: str


@dataclass(frozen=True, slots=True)
class Report:
    units: int
    problems: tuple[Problem, ...]

    @property
    def errors(self) -> int:
        return sum(p.level == "error" for p in self.problems)

    @property
    def warnings(self) -> int:
        return sum(p.level == "warning" for p in self.problems)

    def code(self) -> int:
        return 1 if self.errors else 0


@dataclass(frozen=True, slots=True)
class _Unit:
    file: Path
    text: str
    meta: dict[str, Any]  # canonical keys (see `frontmatter.normalize`)
    written: dict[str, str] = field(default_factory=dict[str, str])  # canonical -> alias written

    @property
    def id(self) -> str:
        return str(self.meta.get("id"))

    def name(self, field_name: str) -> str:
        """The spelling of the field as the author wrote it (for messages)."""
        return self.written.get(field_name, field_name)


@dataclass(frozen=True, slots=True)
class _Rules:
    forbidden: tuple[tuple[re.Pattern[str], str, str], ...]
    path: re.Pattern[str] | None


def _compile(pattern: str, key: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as e:
        raise BifrostError(
            f"{CONFIG}: {key} has an invalid regex '{pattern}' ({e})", code="CONFIG_INVALID"
        ) from e


def _rules(cfg: dict[str, Any]) -> _Rules:
    forbidden: list[tuple[re.Pattern[str], str, str]] = []
    for item in cast("list[object]", cfg.get("forbidden_patterns", [])):
        d = cast("dict[str, object]", item) if isinstance(item, dict) else {}
        pattern, reason = d.get("pattern"), d.get("reason")
        if not (isinstance(pattern, str) and isinstance(reason, str)):
            raise BifrostError(
                f"{CONFIG}: [[specs.forbidden_patterns]] needs pattern and reason",
                code="CONFIG_INVALID",
            )
        forbidden.append((_compile(pattern, "forbidden_patterns"), pattern, reason))
    path = None
    if "required_existing_paths" in cfg:
        path = _compile(cfg["required_existing_paths"], "required_existing_paths")
        if path.groups != 1:
            raise BifrostError(
                f"{CONFIG}: required_existing_paths needs exactly one capture group",
                code="CONFIG_INVALID",
            )
    return _Rules(tuple(forbidden), path)


def _finding(level: str, file: Path, field_name: str, msg: str) -> Problem:
    return Problem(level, file.name, field_name, f"{file.name}: {msg}")


def is_string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(x, str) for x in cast("list[object]", value))


def _type_ok(field_name: str, value: object) -> bool:
    if field_name == "priority":
        return isinstance(value, int) and not isinstance(value, bool)
    if field_name in _FLAGS:
        return isinstance(value, bool)
    if field_name in _LISTS:
        return is_string_list(value)
    return isinstance(value, str)


def _str_list(meta: dict[str, Any], field_name: str) -> tuple[str, ...]:
    value = meta.get(field_name, [])
    return tuple(value) if is_string_list(value) else ()


def _types(u: _Unit) -> list[Problem]:
    m = u.meta
    findings = [
        _finding("error", u.file, c, f"required field missing: {c}")
        for c in sorted(plan.REQUIRED - set(m))
    ]
    findings += [
        _finding("error", u.file, c, f"unknown field: {c}") for c in sorted(set(m) - plan.FIELDS)
    ]
    for field_name, value in m.items():
        if field_name in plan.FIELDS and not _type_ok(field_name, value):
            expected = _DESCRIPTION.get(field_name, "text")
            name = u.name(field_name)
            findings.append(_finding(
                "error", u.file, name, f"field {name} must be {expected}, got {value!r}"
            ))  # fmt: skip
    return findings


def _map_by_id(units: list[_Unit]) -> tuple[dict[str, _Unit], list[Problem]]:
    """One id per unit. Units come before specs: a spec with the same id replaces the unit
    (as in `plan sync`); repeating an id within the same kind is an error."""
    by_id: dict[str, _Unit] = {}
    seen: dict[tuple[bool, str], Path] = {}
    findings: list[Problem] = []
    for u in units:
        if not isinstance(u.meta.get("id"), str):
            continue
        key = (u.file.name.startswith("SPEC-"), u.id)
        if key in seen:
            findings.append(_finding(
                "error", u.file, "id", f"repeated id {u.id} (also in {seen[key].name})"
            ))  # fmt: skip
            continue
        seen[key] = u.file
        by_id[u.id] = u
    return by_id, findings


def _references(by_id: dict[str, _Unit]) -> list[Problem]:
    findings: list[Problem] = []
    for u in by_id.values():
        for field_name in ("depends_on", "absorbs"):
            name = u.name(field_name)
            for target in _str_list(u.meta, field_name):
                if target not in by_id:
                    findings.append(_finding(
                        "error", u.file, name,
                        f"field {name} cites '{target}', which does not exist",
                    ))  # fmt: skip
        parent = u.meta.get("stack_on")
        if isinstance(parent, str) and parent not in by_id:
            name = u.name("stack_on")
            findings.append(_finding(
                "error", u.file, name, f"field {name} cites '{parent}', which does not exist"
            ))  # fmt: skip
        if u.id in _str_list(u.meta, "absorbs"):
            name = u.name("absorbs")
            findings.append(_finding(
                "error", u.file, name, f"field {name} cites the unit itself"
            ))  # fmt: skip
    return findings


def _mutual_absorptions(by_id: dict[str, _Unit]) -> list[Problem]:
    findings: list[Problem] = []
    pairs: set[tuple[str, str]] = set()
    for u in by_id.values():
        for a in _str_list(u.meta, "absorbs"):
            if a == u.id or a not in by_id or u.id not in _str_list(by_id[a].meta, "absorbs"):
                continue
            pair = (min(u.id, a), max(u.id, a))
            if pair not in pairs:
                pairs.add(pair)
                name = u.name("absorbs")
                findings.append(_finding(
                    "error", u.file, name,
                    f"field {name}: {pair[0]} and {pair[1]} absorb each other",
                ))  # fmt: skip
    return findings


def cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    findings: list[list[str]] = []
    state: dict[str, int] = {}  # 1: on the current path; 2: already visited
    path: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        path.append(node)
        for neighbor in graph[node]:
            if state.get(neighbor) == 1:
                findings.append([*path[path.index(neighbor) :], neighbor])
            elif neighbor not in state:
                visit(neighbor)
        path.pop()
        state[node] = 2

    for node in graph:
        if node not in state:
            visit(node)
    return findings


def _scope(graph: dict[str, list[str]], start: str) -> set[str]:
    seen: set[str] = set()
    stack = list(graph[start])
    while stack:
        node = stack.pop()
        if node not in seen:
            seen.add(node)
            stack.extend(graph[node])
    return seen


def _stack_on(u: _Unit) -> list[str]:
    parent = u.meta.get("stack_on")
    return [parent] if isinstance(parent, str) else []


def _matches(p: str, q: str) -> bool:
    return p == q or fnmatch.fnmatchcase(p, q) or fnmatch.fnmatchcase(q, p)


def _conflicts(by_id: dict[str, _Unit], merged: Collection[str] = ()) -> list[Problem]:
    """Cycles and overlapping `touches`, only among the units that go to the queue (without the
    absorbed ones). A unit already merged does not compete for files: a pair that includes it
    raises no warning."""
    owner_of = {
        a: u.id for u in by_id.values() for a in _str_list(u.meta, "absorbs")
        if a in by_id and a != u.id
    }  # fmt: skip
    queue = {i: u for i, u in by_id.items() if i not in owner_of}
    graph = {
        i: sorted({n for d in [*_str_list(u.meta, "depends_on"), *_stack_on(u)]
                   if (n := owner_of.get(d, d)) in queue and n != i})
        for i, u in queue.items()
    }  # fmt: skip
    findings: list[Problem] = []
    for cycle in cycles(graph):
        file = queue[cycle[0]].file
        name = queue[cycle[0]].name("depends_on")
        findings.append(_finding(
            "error", file, name, f"field {name} forms a cycle: {' -> '.join(cycle)}"
        ))  # fmt: skip
    for x, y in combinations(queue, 2):
        if x in merged or y in merged:
            continue
        unit_x, unit_y = queue[x], queue[y]
        lane = unit_x.meta.get("lane")
        if lane is None or lane != unit_y.meta.get("lane"):
            continue
        if y in _scope(graph, x) or x in _scope(graph, y):
            continue
        pairs = sorted({
            (p, q)
            for p in _str_list(unit_x.meta, "touches")
            for q in _str_list(unit_y.meta, "touches")
            if _matches(p, q)
        })  # fmt: skip
        if pairs:
            shared = ", ".join(p if p == q else f"{p} ~ {q}" for p, q in pairs)
            name = unit_x.name("touches")
            findings.append(_finding(
                "warning", unit_x.file, name,
                f"field {name} of {x} conflicts with {y} (lane {lane}, no dependency between them):"
                f" {shared}",
            ))  # fmt: skip
    return findings


def _check_texts(u: _Unit, repo: Path, rules: _Rules) -> list[Problem]:
    findings: list[Problem] = []
    for rx, pattern, reason in rules.forbidden:
        if m := rx.search(u.text):
            findings.append(_finding(
                "error", u.file, "text",
                f"matches the pattern '{pattern}' ({reason}): '{m.group()}'",
            ))  # fmt: skip
    if rules.path is not None:
        cited = dict.fromkeys(m.group(1) for m in rules.path.finditer(u.text))
        for p in cited:
            touches = _str_list(u.meta, "touches")
            if (repo / p).exists() or any(fnmatch.fnmatchcase(p, t) for t in touches):
                continue
            findings.append(_finding(
                "error", u.file, "text",
                f"cites the path '{p}', which does not exist at the repo root nor match the "
                f"{u.name('touches')}",
            ))  # fmt: skip
    return findings


def verify(
    repo: Path,
    folder: Path,
    specs_folders: Sequence[Path] | None = None,
    merged: Collection[str] = (),
) -> Report:
    """Checks the `ut-*.md` files in `folder` and the `SPEC-*.md` files in `specs_folders`
    (default: the spec folders next to the plan, as in `plan sync`). `merged`: ids already
    merged, left out of the overlapping-`touches` warning."""
    config = config_module.load(repo)
    rules = _rules(config.specs)
    folders = plan.discover_specs(folder, config) if specs_folders is None else list(specs_folders)
    files = sorted(folder.glob(config.units_glob))
    files += [a for p in folders for a in sorted(p.glob(config.specs_glob))]
    findings: list[Problem] = []
    units: list[_Unit] = []
    total = 0
    for file_path in files:
        text = file_path.read_text(encoding="utf-8")
        meta, error, _ = frontmatter.split_front_matter(text)
        if error is not None:
            total += 1
            findings.append(_finding("error", file_path, "front matter", error))
        elif meta is not None:
            total += 1
            norm = frontmatter.normalize(meta)
            findings += [
                _finding("error", file_path, old, f"duplicate field: {new} and {old}")
                for new, old in norm.duplicates
            ]
            units.append(_Unit(file_path, text, norm.meta, norm.written))
    for u in units:
        findings += _types(u)
    by_id, duplicates = _map_by_id(units)
    findings += duplicates
    findings += _references(by_id)
    findings += _mutual_absorptions(by_id)
    findings += _conflicts(by_id, merged)
    for u in units:
        findings += _check_texts(u, repo, rules)
    return Report(total, tuple(findings))


def to_json(rel: Report) -> dict[str, Any]:
    return {
        "specs": rel.units,
        "errors": rel.errors,
        "warnings": rel.warnings,
        "problems": [
            {"level": p.level, "file": p.file, "field": p.field_name, "message": p.message}
            for p in rel.problems
        ],
    }
