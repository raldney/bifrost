"""The plan is the source of the queue: each unit is a file with TOML front matter metadata.
The default file name pattern is `ut-*.md`, configurable in `units_glob` (`.bifrost/config.toml`).

`synchronize` reads the units and registers/updates the phases in the database (the queue);
`table` returns each unit's state to go back into a section of the plan, between markers. There
is no separate seed: editing the unit is editing the queue.

Front matter format (TOML between `+++` lines; the field names are a stable contract):

    +++
    id = "pjc-1.4"
    title = "Optional days off of the template"
    lane = "C"
    priority = 1
    depends_on = ["pjc-0.6"]
    touches = ["src/pacote/modulo.py"]
    +++

The keys are canonical in English; `titulo`, `depende_de`, `absorve`, `toca`, `raia`, `prioridade`,
`dono`, `critica` and `plano` are still read as aliases (see `bifrost.frontmatter`).
"""

import json
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from bifrost import core, frontmatter, routing
from bifrost.config import Config, command_list
from bifrost.log import log

MARKER_START = "<!-- bifrost:queue:start -->"
MARKER_END = "<!-- bifrost:queue:end -->"
# Markers written by older versions: still found, and rewritten as the new ones.
_LEGACY_MARKERS = (
    ("<!-- bifrost:fila:inicio -->", "<!-- bifrost:fila:fim -->"),
    ("<!-- ponte:fila:inicio -->", "<!-- ponte:fila:fim -->"),
)
FIELDS = {
    "id", "title", "lane", "priority", "depends_on", "touches", "branch", "critical", "plan_file",
    "absorbs", "kind", "status", "owner", "area", "created_at", "updated_at", "plan", "checks",
    "stack_on", "plan_review", "review", "implementers", "reviewers",
}  # fmt: skip
REQUIRED = {"id", "title"}

_SEAL = {
    "MERGED": "✅ merged",
    "IN_PROGRESS": "🔄 in progress",
    "IN_REVIEW": "👀 in review",
    "APPROVED": "☑️ approved (awaiting merge)",
    "PR_OPEN": "🔀 PR open",
    "CHANGES_REQUESTED": "🔁 being fixed",
    "BLOCKED": "⛔ blocked",
    "ABANDONED": "♻️ abandoned",
    "DROPPED": "🗑 dropped",
}


def _short(id_: str) -> str:
    """The id without the plan prefix (`pjc-1.4` -> `1.4`), whatever the plan."""
    return id_.split("-", 1)[-1]


@dataclass(frozen=True, slots=True)
class Unit:
    file: Path
    id: str
    title: str
    lane: str | None
    priority: int
    depends_on: tuple[str, ...]
    touches: tuple[str, ...]
    branch: str | None
    critical: bool
    plan: str | None
    absorbs: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()  # the unit's own commands, run by request_review
    stack_on: str | None = None  # the dependency this unit starts from once it is APPROVED
    plan_review: bool = False  # an approved plan before any code review
    review: str = "agent"  # who reviews the code: "agent" or "human"
    implementers: tuple[str, ...] = ()  # responsible agent(s)/families for implementing
    reviewers: tuple[str, ...] = ()  # responsible agent(s)/families for validating/reviewing

    @property
    def phase(self) -> str:
        return _short(self.id)


def _front_matter_message(error: str) -> str:
    if error.startswith("invalid TOML ("):
        return f"invalid front matter ({error.removeprefix('invalid TOML (')}"
    return "front matter without the closing '+++' line"


def _checks(name: str, meta: dict[str, Any]) -> tuple[str, ...]:
    """A string here would become one command per letter, so only a list of commands passes."""
    try:
        return command_list("checks", meta.get("checks", []))
    except ValueError as e:
        raise core.BifrostError(f"{name}: {e}", code="INVALID_CHECKS") from e


def _agent_list(name: str, field: str, raw: object) -> tuple[str, ...]:
    """Accept a single agent/family string or a list of strings; dedup preserving order."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        items: list[str] = [raw]
    elif isinstance(raw, list):
        raw_list = cast(list[object], raw)
        if not all(isinstance(x, str) for x in raw_list):
            raise core.BifrostError(
                f"{name}: {field} must be a string or a list of agent/family names"
            )
        items = [cast(str, x) for x in raw_list]
    else:
        raise core.BifrostError(f"{name}: {field} must be a string or a list of agent/family names")
    cleaned = [x.strip() for x in items if x.strip()]
    return tuple(dict.fromkeys(cleaned))


def _check_types(name: str, meta: dict[str, Any]) -> None:
    """`checks`, `plan_review`, `stack_on`, `implementers` and `reviewers` in the expected types."""
    _checks(name, meta)
    if not isinstance(meta.get("plan_review", False), bool):
        raise core.BifrostError(f"{name}: plan_review must be true or false")
    if not isinstance(meta.get("stack_on", ""), str):
        raise core.BifrostError(f"{name}: stack_on must be the id of one unit")
    _agent_list(name, "implementers", meta.get("implementers"))
    _agent_list(name, "reviewers", meta.get("reviewers"))


def read_unit(file: Path) -> Unit | None:
    """The unit of a file, or None if it has no front matter (it is not a plan unit)."""
    meta, error, _ = frontmatter.split_front_matter(file.read_text(encoding="utf-8"))
    if error is not None:
        raise core.BifrostError(f"{file.name}: {_front_matter_message(error)}")
    if meta is None:
        return None
    norm = frontmatter.normalize(meta)
    if norm.duplicates:
        new, old = norm.duplicates[0]
        raise core.BifrostError(f"{file.name}: duplicate field: {new} and {old}")
    meta = norm.meta
    unknown = set(meta) - FIELDS
    if unknown:
        raise core.BifrostError(f"{file.name}: unknown field: {', '.join(sorted(unknown))}")
    missing = REQUIRED - set(meta)
    if missing:
        raise core.BifrostError(f"{file.name}: missing {', '.join(sorted(missing))}")
    if meta.get("review", "agent") not in core.REVIEW_MODES:
        raise core.BifrostError(
            f"{file.name}: review = {meta['review']!r}; use one of {', '.join(core.REVIEW_MODES)}"
        )
    _check_types(file.name, meta)
    return Unit(
        file=file, id=str(meta["id"]), title=str(meta["title"]), lane=meta.get("lane"),
        priority=int(meta.get("priority", 2)), depends_on=tuple(meta.get("depends_on", ())),
        touches=tuple(meta.get("touches", ())), branch=meta.get("branch"),
        critical=bool(meta.get("critical", False)), plan=meta.get("plan_file"),
        absorbs=tuple(meta.get("absorbs", ())), checks=_checks(file.name, meta),
        stack_on=meta.get("stack_on"), plan_review=bool(meta.get("plan_review", False)),
        review=str(meta.get("review", "agent")),
        implementers=_agent_list(file.name, "implementers", meta.get("implementers")),
        reviewers=_agent_list(file.name, "reviewers", meta.get("reviewers")),
    )  # fmt: skip


def _natural(text: str) -> list[tuple[int, str]]:
    """Natural order: 3.2 before 3.10 and 4.1r after 4.1."""
    return [(int(p), "") if p.isdigit() else (-1, p) for p in re.split(r"(\d+)", text) if p]


def discover_specs(directory: Path, config: Config | None = None) -> list[Path]:
    """The specs folders next to the plan, by convention: `<x>/plans/<dir>` -> `<x>/specs/<area>/`
    (e.g. `docs/plans/units` -> `docs/specs/<area>/`).

    Without this, a `plan sync docs/plans/units` with no `--specs` would bring the old units
    (already absorbed) back as phases of the queue."""
    glob = (config or Config()).specs_glob
    root = directory.resolve().parent.parent / "specs"
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and any(p.glob(glob)))


def _read_files(files: list[Path]) -> list[Unit]:
    units = [f for a in files if (f := read_unit(a)) is not None]
    seen: dict[str, Path] = {}
    for f in units:
        if f.id in seen:
            raise core.BifrostError(f"duplicate id: {f.id} in {seen[f.id].name} and {f.file.name}")
        seen[f.id] = f.file
    return units


def read_units(
    directory: Path, specs: Path | Sequence[Path] | None = None, *, config: Config | None = None
) -> list[Unit]:
    """The plan's units in natural order: `units_glob` and, if any, `specs_glob`.

    A spec overrides the unit with the same id and **absorbs** other units: the absorbed ones
    leave the queue (the owning spec covers them) and whoever depended on them now depends on the
    owner. A duplicate id in the same directory is an error.
    """
    cfg = config or Config()
    all_units = {f.id: f for f in _read_files(sorted(directory.glob(cfg.units_glob)))}
    for folder in [specs] if isinstance(specs, Path) else (specs or ()):
        all_units.update({f.id: f for f in _read_files(sorted(folder.glob(cfg.specs_glob)))})
    owner_of = {a: f.id for f in all_units.values() for a in f.absorbs}
    for a, d in owner_of.items():
        if d in owner_of or a == d:
            raise core.BifrostError(f"{a} and {d} absorb each other (mutually or in a chain)")
    for a, d in sorted(owner_of.items(), key=lambda kv: _natural(kv[0])):
        log(f"plan: {a} absorbed by {d} (leaves the queue)")
    units = [f for f in all_units.values() if f.id not in owner_of]
    for i, f in enumerate(units):
        parent = owner_of.get(f.stack_on, f.stack_on) if f.stack_on else None
        if parent == f.id:
            parent = None  # it absorbed the unit it stacked on: that work is its own now
        wanted = [*f.depends_on, *([parent] if parent else [])]
        deps = dict.fromkeys(owner_of.get(d, d) for d in wanted if owner_of.get(d, d) != f.id)
        units[i] = replace(f, depends_on=tuple(deps), stack_on=parent)
    units.sort(key=lambda f: _natural(f.id))
    return units


def _instruction(unit: Unit, common_rules: Path) -> str:
    doc = "spec" if unit.file.name.startswith("SPEC-") else "unit"
    extra = f" It absorbs {', '.join(unit.absorbs)}: deliver everything on a single branch."
    extra = extra if unit.absorbs else ""
    return (
        f"Execute the unit described in the {doc} {unit.file}.{extra} First, read the "
        f"execution rules in {common_rules}. The {doc} and the rules are part of the plan and "
        "live in the fixed worktree of the integration branch: read them through that absolute "
        "path, even if "
        "your own worktree is older and does not have them."
    )


def synchronize(
    con: sqlite3.Connection,
    repo: Path,
    units: list[Unit],
    *,
    base_branch: str,
    plan: str,
    common_rules: Path | None = None,
    config: Config | None = None,
) -> dict[str, Any]:
    """Registers/updates the units' phases (the queue) in the DB; phase state is untouched."""
    cfg = config or Config()
    if not units:
        raise core.BifrostError(f"no {cfg.units_glob} unit with front matter in the directory")
    common_rules = common_rules or cfg.common_rules_file(units[0].file.parent)
    data: list[dict[str, Any]] = []
    for f in units:
        prefix, _, phase = f.id.partition("-")
        impls, revs = routing.resolve(f, cfg)
        data.append(
            {"id": f.id, "plan": prefix, "phase": phase or f.id, "slug": f.file.stem,
             "title": f.title, "instructions": _instruction(f, common_rules),
             "base_branch": base_branch,
             "plan_path": f.plan or plan, "priority": f.priority, "critical": f.critical,
             "lane": f.lane, "touches": list(f.touches), "blocked_by": list(f.depends_on),
             "checks": list(f.checks), "stack_on": f.stack_on, "plan_review": f.plan_review,
             "review": f.review,
             "implementers": list(impls), "reviewers": list(revs),
             **({"branch": f.branch} if f.branch else {})}
        )  # fmt: skip
    before = {
        r["id"]: (
            r["title"],
            r["lane"],
            r["base_branch"],
            sorted(json.loads(r["touches"])),
            r["priority"],
            json.loads(r["checks"]),
            json.loads(r["implementers"]),
            json.loads(r["reviewers"]),
        )
        for r in con.execute(
            "SELECT id, title, lane, base_branch, touches, priority, checks,"
            " implementers, reviewers FROM phases"
        )
    }
    deps_before = {
        r["to_id"]: sorted(x["from_id"] for x in con.execute(
            "SELECT from_id FROM edges WHERE to_id=?", (r["to_id"],)))
        for r in con.execute("SELECT DISTINCT to_id FROM edges")
    }  # fmt: skip
    summary = core.seed(con, repo, data, fetch=False)
    new_ids: list[str] = []
    updated: list[str] = []
    for d in data:
        existing = before.get(d["id"])
        if existing is None:
            new_ids.append(d["id"])
            continue
        current = (
            d["title"], d["lane"], d["base_branch"], sorted(d["touches"]), d["priority"],
            d["checks"], d["implementers"], d["reviewers"],
        )  # fmt: skip
        if existing != current or deps_before.get(d["id"], []) != sorted(d["blocked_by"]):
            updated.append(d["id"])
    log(
        f"sync: {len(data)} phases | new {len(new_ids)} {new_ids or ''} | "
        f"updated {len(updated)} {updated or ''} | "
        f"unchanged {len(data) - len(new_ids) - len(updated)}"
    )
    return {"phases": summary["phases"], "new": new_ids, "updated": updated}


def prune(con: sqlite3.Connection, units: list[Unit], now: float | None = None) -> list[str]:
    """Deletes from the database the phases that left the plan (absorbed, discarded), in the plans
    the units cover. Never deletes a merged phase, one with a review or one in progress: those
    stay in the database."""
    t = time.time() if now is None else now
    in_plan = {f.id for f in units}
    prefixes = {f.id.partition("-")[0] for f in units}
    pruned: list[str] = []
    with core.transaction(con):
        for r in con.execute("SELECT id, plan, merged_sha FROM phases").fetchall():
            if r["plan"] not in prefixes or r["id"] in in_plan or r["merged_sha"]:
                continue
            if con.execute("SELECT 1 FROM reviews WHERE phase_id=?", (r["id"],)).fetchone():
                continue
            if core.phase_status(con, r["id"], t) != "OPEN":
                continue
            con.execute("DELETE FROM edges WHERE from_id=? OR to_id=?", (r["id"], r["id"]))
            con.execute("DELETE FROM phases WHERE id=?", (r["id"],))
            pruned.append(r["id"])
    return sorted(pruned, key=_natural)


def _relative(file: Path) -> Path:
    """The path from `docs/` on, so the table does not carry the machine's path."""
    parts = file.parts
    return Path(*parts[parts.index("docs") :]) if "docs" in parts else Path(file.name)


def _state(con: sqlite3.Connection, unit: Unit, now: float, config: Config | None = None) -> str:
    exists = con.execute("SELECT 1 FROM phases WHERE id=?", (unit.id,)).fetchone()
    if exists is None:
        return "? not synced"
    st = core.phase_status(con, unit.id, now, config=config)
    if st != "OPEN":
        return _SEAL[st]
    pending = core.blockers(con, unit.id, now)
    if pending:
        return "🔒 waits for " + ", ".join(_short(p) for p in pending)
    return "⏳ queued"


def table(
    con: sqlite3.Connection,
    units: list[Unit],
    now: float | None = None,
    *,
    config: Config | None = None,
) -> str:
    """The state table, to sit between the plan's markers. `config` is the repository's: without
    it the states ignore `returned_expiry_minutes`."""
    t = time.time() if now is None else now
    lines = ["| State | UT | Title | Lane | Depends on | Unit |", "|---|---|---|---|---|---|"]
    for f in units:
        deps = ", ".join(_short(d) for d in f.depends_on) or "-"
        rel = _relative(f.file)
        phase = f.phase + "".join(f" (+{_short(a)})" for a in f.absorbs)
        lines.append(
            f"| {_state(con, f, t, config)} | {phase} | {f.title} | {f.lane or '-'} | {deps} "
            f"| `{rel}` |"
        )
    merged = sum(1 for f in units if _state(con, f, t, config) == _SEAL["MERGED"])
    lines.append("")
    lines.append(f"_{merged} of {len(units)} units merged._")
    return "\n".join(lines)


def write_table(plan_md: Path, content: str) -> bool:
    """Replaces what sits between the plan's markers. Returns True if the file changed."""
    text = plan_md.read_text(encoding="utf-8")
    start, end = MARKER_START, MARKER_END
    i, j = text.find(start), text.find(end)
    for legacy_start, legacy_end in _LEGACY_MARKERS:
        if i < 0 and j < 0:  # the old markers count when the new ones are not there
            start, end = legacy_start, legacy_end
            i, j = text.find(start), text.find(end)
    if i < 0 or j < 0 or j < i:
        raise core.BifrostError(
            f"{plan_md.name}: the queue markers {MARKER_START} and {MARKER_END} are missing"
        )
    new = text[:i] + MARKER_START + "\n" + content + "\n" + MARKER_END + text[j + len(end) :]
    if new == text:
        return False
    plan_md.write_text(new, encoding="utf-8")
    return True


# The row label of the spec files is a contract with the repositories that own them (`Estado` is
# the old, Portuguese label).
_SPEC_STATE = re.compile(r"^\|\s*\*\*(?:Estado|State)\*\*\s*\|\s*([^|]+?)\s*\|", re.MULTILINE)


def index(
    con: sqlite3.Connection, root: Path, now: float | None = None, *, config: Config | None = None
) -> str:
    """The index of all the specs in `root/<area>/SPEC-*.md`: area, spec state and phase state."""
    t = time.time() if now is None else now
    lines = [
        "| Area | Spec | Title | Spec state | Phase in bifrost | Absorbs |",
        "|---|---|---|---|---|---|",
    ]
    total = 0
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        for file_path in sorted(
            folder.glob((config or Config()).specs_glob), key=lambda a: _natural(a.stem)
        ):
            f = read_unit(file_path)
            if f is None:
                continue
            m = _SPEC_STATE.search(file_path.read_text(encoding="utf-8"))
            unit = replace(f, file=file_path)
            lines.append(
                f"| {folder.name} | [{file_path.stem}]({folder.name}/{file_path.name}) | "
                f"{f.title} | "
                f"{m.group(1) if m else '-'} | {_state(con, unit, t, config)} | "
                f"{', '.join(_short(a) for a in f.absorbs) or '-'} |"
            )
            total += 1
    lines += ["", f"_{total} specs._"]
    return "\n".join(lines)
