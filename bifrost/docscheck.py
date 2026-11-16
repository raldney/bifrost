"""`bifrost docs check`: validates plans, units, specs, decisions and runbooks by `kind`.

Read-only. It knows no project: where each kind lives comes from `[docs]` in `.bifrost/config.toml`.
The lifecycle `status` is declared by the owner; progress (how many units are merged) is never
typed, it comes from bifrost's state and git. An ERROR is a document bifrost cannot trust; a
WARNING is something that ages or drifts (`--strict` makes warnings fail too).
"""

import fnmatch
import re
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from bifrost import config as config_module
from bifrost import frontmatter, plan
from bifrost.errors import BifrostError
from bifrost.specs import cycles, is_string_list

KINDS = ("plan", "unit", "spec", "decision", "runbook", "session")
_LIFECYCLE = ("draft", "active", "done", "abandoned", "archived")
STATUS: dict[str, tuple[str, ...]] = {
    "plan": _LIFECYCLE,
    "unit": _LIFECYCLE,
    "spec": _LIFECYCLE,
    "decision": ("proposed", "accepted", "superseded", "rejected"),
    "runbook": (),
    "session": (),
}
_OPEN_STATUSES = ("draft", "active")
_TEXTS = ("id", "title", "kind", "status", "owner", "area", "lane", "plan", "branch", "plan_file")
_LISTS = ("depends_on", "absorbs", "touches")
_DATES = ("created_at", "updated_at")
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_AREA = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_SHA = re.compile(r"`[0-9a-f]{7,40}`")
_LINE = re.compile(r"[\w./-]*\.(?:py|tsx?|java|md|toml|json|xml)(?:`)?:\d+")
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.MULTILINE | re.DOTALL)
_SCHEMA = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")
_INFERENCE_ORDER = ("unit", "spec", "decision", "runbook", "plan")  # plans last: widest glob


@dataclass(frozen=True, slots=True)
class Finding:
    level: str  # "error" or "warning"
    path: str
    field_name: str
    rule: str
    message: str


@dataclass(frozen=True, slots=True)
class Report:
    documents: dict[str, int]
    findings: tuple[Finding, ...]

    @property
    def errors(self) -> int:
        return sum(a.level == "error" for a in self.findings)

    @property
    def warnings(self) -> int:
        return sum(a.level == "warning" for a in self.findings)

    def code(self, *, strict: bool = False) -> int:
        return 1 if self.errors or (strict and self.warnings) else 0


@dataclass(slots=True)
class _Doc:
    file: Path
    rel: str
    body: str
    meta: dict[str, Any] | None
    written: dict[str, str] = field(default_factory=dict[str, str])
    inferred: str | None = None
    kind: str | None = None  # effective: declared when valid, else inferred

    def name(self, field_name: str) -> str:
        """The spelling of the field as the author wrote it."""
        return self.written.get(field_name, field_name)

    @property
    def id(self) -> str | None:
        value = (self.meta or {}).get("id")
        return value if isinstance(value, str) and value else None


class _Findings:
    def __init__(self) -> None:
        self.items: list[Finding] = []

    def error(self, d: _Doc, field_name: str, rule: str, msg: str) -> None:
        self.items.append(Finding("error", d.rel, field_name, rule, msg))

    def warning(self, d: _Doc, field_name: str, rule: str, msg: str) -> None:
        self.items.append(Finding("warning", d.rel, field_name, rule, msg))


def _relative(repo: Path, file: Path) -> str:
    try:
        return file.resolve().relative_to(repo).as_posix()
    except ValueError:
        return str(file)


def _globs_by_kind(cfg: config_module.DocsCfg) -> dict[str, tuple[str, ...]]:
    return {
        "unit": cfg.units_glob, "spec": cfg.specs_glob, "decision": cfg.decisions_glob,
        "runbook": cfg.runbooks_glob, "plan": cfg.plans_glob,
    }  # fmt: skip


def _infer(rel: str, cfg: config_module.Config) -> str | None:
    name = Path(rel).name
    if fnmatch.fnmatchcase(name, cfg.units_glob):
        return "unit"
    if fnmatch.fnmatchcase(name, cfg.specs_glob):
        return "spec"
    globs = _globs_by_kind(cfg.docs)
    for kind in _INFERENCE_ORDER:
        if any(fnmatch.fnmatchcase(rel, g) for g in globs[kind]):
            return kind
    return None


def _discover(repo: Path, cfg: config_module.Config) -> dict[Path, str]:
    findings: dict[Path, str] = {}
    globs = _globs_by_kind(cfg.docs)
    for kind in _INFERENCE_ORDER:
        for g in globs[kind]:
            for file_path in sorted(repo.glob(g)):
                if file_path.is_file():
                    findings.setdefault(file_path.resolve(), kind)
    return findings


def _expand(paths: Sequence[Path]) -> list[Path]:
    output: list[Path] = []
    for c in paths:
        if not c.exists():
            raise BifrostError(f"path {c} does not exist")
        output += sorted(c.rglob("*.md")) if c.is_dir() else [c]
    return [p.resolve() for p in output]


def _read_doc(
    file: Path, repo: Path, cfg: config_module.Config, kinds: dict[Path, str]
) -> tuple[_Doc, str | None]:
    """The document and the front matter error, if any."""
    rel = _relative(repo, file)
    inferred = kinds.get(file) or _infer(rel, cfg)
    try:
        text = file.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return _Doc(file, rel, "", None, inferred=inferred, kind=inferred), "not valid UTF-8"
    meta, error, body = frontmatter.split_front_matter(text)
    return _Doc(file, rel, body, meta, inferred=inferred, kind=inferred), error


def _front_matter(d: _Doc, error: str | None, findings: _Findings) -> None:
    if error is not None:
        findings.error(d, "front matter", "front-matter", error)
    elif d.meta is None:
        findings.warning(
            d, "front matter", "front-matter", "no front matter (document not tracked)"
        )


def _str_list(d: _Doc, field_name: str) -> list[str]:
    value = (d.meta or {}).get(field_name)
    return value if is_string_list(value) else []


def _type_ok(field_name: str, value: object) -> bool:
    if field_name == "priority":
        return isinstance(value, int) and not isinstance(value, bool)
    if field_name == "critical":
        return isinstance(value, bool)
    if field_name in _LISTS:
        return is_string_list(value)
    return isinstance(value, str)


_EXPECTED = {
    "priority": "integer",
    "critical": "true or false",
    **dict.fromkeys(_LISTS, "a list of strings"),
}


def _types(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    for field_name, value in meta.items():
        if field_name in (*_TEXTS, *_LISTS, "priority", "critical") and not _type_ok(
            field_name, value
        ):
            name = d.name(field_name)
            expected = _EXPECTED.get(field_name, "text")
            findings.error(d, name, "type", f"field {name} must be {expected}, got {value!r}")


def _dates(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    for field_name in _DATES:
        if field_name not in meta:
            continue
        value = meta[field_name]
        if type(value) is date or (isinstance(value, str) and _valid_date(value)):
            continue
        findings.error(
            d, field_name, "date", f"field {field_name} must be a date YYYY-MM-DD, got {value!r}"
        )


def _valid_date(text: str) -> bool:
    if not _ISO.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _unknown(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    for field_name in sorted(set(meta) - plan.FIELDS):
        emit = findings.error if d.kind in ("unit", "spec") else findings.warning
        emit(d, field_name, "unknown-field", f"unknown field: {field_name}")


def _kind(d: _Doc, meta: dict[str, Any], strict: bool, findings: _Findings) -> None:
    declared = meta.get("kind")
    if declared is None:
        if strict:
            how = f"inferred: {d.inferred}" if d.inferred else "could not infer it"
            findings.warning(d, "kind", "kind", f"kind is missing ({how})")
        return
    if isinstance(declared, str) and declared in KINDS:
        d.kind = declared
    elif isinstance(declared, str):
        findings.error(d, "kind", "kind", f"kind '{declared}' is not one of: {', '.join(KINDS)}")


def _status(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    status = meta.get("status")
    if status is None:
        if d.kind in ("plan", "unit", "spec"):
            findings.warning(d, "status", "status", f"status is missing (kind {d.kind})")
        return
    if not isinstance(status, str) or d.kind is None:
        return
    valid = STATUS[d.kind]
    if not valid:
        findings.error(d, "status", "status", f"kind {d.kind} has no status, got '{status}'")
    elif status not in valid:
        findings.error(
            d, "status", "status", f"status '{status}' is not one of: {', '.join(valid)}"
        )


def _required(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    if d.kind in ("unit", "spec") and "title" not in meta:
        findings.error(d, "title", "missing-field", "required field missing: title")
    if d.kind == "plan":
        for field_name in ("owner", "updated_at"):
            if field_name not in meta:
                findings.warning(
                    d, field_name, "missing-field", f"{field_name} is missing (kind plan)"
                )


def _area(d: _Doc, meta: dict[str, Any], findings: _Findings) -> None:
    area = meta.get("area")
    if isinstance(area, str) and not _AREA.fullmatch(area):
        findings.warning(
            d, "area", "area", f"area '{area}' should be lowercase words joined by '-'"
        )


def _check_fields(d: _Doc, strict: bool, findings: _Findings) -> None:
    """Rules that read only the document's own front matter."""
    if d.meta is None:
        return
    norm = frontmatter.normalize(d.meta)
    d.written = norm.written
    for new, old in norm.duplicates:
        findings.error(d, old, "duplicate-field", f"duplicate field: {new} and {old}")
    for old, new in norm.warnings:
        findings.warning(d, old, "deprecated-alias", f'"{old}" is deprecated, use "{new}"')
    d.meta = norm.meta
    _kind(d, d.meta, strict, findings)
    if "id" not in d.meta:
        findings.error(d, "id", "id", "required field missing: id")
    _types(d, d.meta, findings)
    _dates(d, d.meta, findings)
    _unknown(d, d.meta, findings)
    _status(d, d.meta, findings)
    _required(d, d.meta, findings)
    _area(d, d.meta, findings)


def _ids(docs: list[_Doc], findings: _Findings) -> dict[str, _Doc]:
    """One id per document; a spec with the id of a unit replaces it, with a warning."""
    seen: dict[str, list[_Doc]] = {}
    by_id: dict[str, _Doc] = {}
    for d in docs:
        if d.id is None:
            continue
        before = seen.setdefault(d.id, [])
        if not before:
            by_id[d.id] = d
        elif len(before) == 1 and {before[0].kind, d.kind} == {"unit", "spec"}:
            spec_, unit_ = (d, before[0]) if d.kind == "spec" else (before[0], d)
            by_id[d.id] = spec_
            findings.warning(
                spec_, "id", "unit-and-spec",
                f"id {d.id} is also a unit in {unit_.rel}: a unit or a spec, never both",
            )  # fmt: skip
        else:
            findings.error(d, "id", "id", f"repeated id {d.id} (also in {before[0].rel})")
        before.append(d)
    return by_id


def _references(docs: list[_Doc], by_id: dict[str, _Doc], findings: _Findings) -> None:
    """A document shadowed by a spec with the same id is dead (as in `plan sync`): skipped."""
    for d in docs:
        if d.id is not None and by_id[d.id] is not d:
            continue
        for field_name in ("depends_on", "absorbs"):
            for target in _str_list(d, field_name):
                if target not in by_id:
                    name = d.name(field_name)
                    findings.error(
                        d, name, "reference", f"field {name} cites '{target}', which does not exist"
                    )
        parent_node = (d.meta or {}).get("plan")
        if not isinstance(parent_node, str):
            continue
        if parent_node not in by_id:
            findings.error(
                d, "plan", "reference", f"field plan cites '{parent_node}', which does not exist"
            )
        elif by_id[parent_node].kind != "plan":
            findings.error(
                d, "plan", "reference", f"field plan cites '{parent_node}', which is not a plan"
            )


def _cycles(by_id: dict[str, _Doc], findings: _Findings) -> None:
    graph = {
        i: sorted({a for a in _str_list(d, "depends_on") if a in by_id}) for i, d in by_id.items()
    }
    for cycle in cycles(graph):
        d = by_id[cycle[0]]
        name = d.name("depends_on")
        findings.error(d, name, "cycle", f"field {name} forms a cycle: {' -> '.join(cycle)}")


def _merged(docs: list[_Doc], merged: Collection[str], findings: _Findings) -> None:
    for d in docs:
        status = (d.meta or {}).get("status")
        if d.id in merged and isinstance(status, str) and status in _OPEN_STATUSES:
            findings.warning(
                d, "status", "merged",
                f"status is '{status}' but the phase {d.id} is already merged in bifrost",
            )  # fmt: skip


def _cited_paths(d: _Doc, repo: Path, roots: Sequence[str], findings: _Findings) -> None:
    if not roots:
        return
    cite_re = re.compile(
        r"`((?:" + "|".join(re.escape(r) for r in roots) + r")/[\w./*\-{}\[\]]+\.\w+)`"
    )
    touches = _str_list(d, "touches")
    for p in dict.fromkeys(cite_re.findall(d.body)):
        if any(c in p for c in "*{["):
            continue
        if (repo / p).exists() or any(fnmatch.fnmatchcase(p, t) for t in touches):
            continue
        findings.warning(d, "text", "path", f"cites the path '{p}', which does not exist")


def _anchors(d: _Doc, findings: _Findings) -> None:
    for m in dict.fromkeys(x.group() for x in _SHA.finditer(d.body)):
        findings.warning(
            d, "text", "anchor-sha", f"commit anchor {m} (cite the symbol, not the SHA)"
        )
    for m in dict.fromkeys(x.group() for x in _LINE.finditer(d.body)):
        findings.warning(
            d, "text", "anchor-line", f"line anchor '{m}' (cite the symbol, not the line)"
        )


def _links(d: _Doc, findings: _Findings) -> None:
    for target in dict.fromkeys(_LINK.findall(_FENCE.sub("", d.body))):
        if target.startswith(("#", "/")) or _SCHEMA.match(target):
            continue
        path = unquote(target.split("#", 1)[0].split("?", 1)[0])
        if path and not (d.file.parent / path).exists():
            findings.warning(
                d, "text", "link", f"link '{target}' points to a file that does not exist"
            )


def verify(
    repo: Path,
    paths: Sequence[Path] = (),
    *,
    strict: bool = False,
    merged: Collection[str] = (),
) -> Report:
    """Checks the documents. Without `paths`, every document the `[docs]` globs find; with
    them, only those are reported (the others still count as known ids for references).
    `merged`: ids of the phases already merged in bifrost's state."""
    repo = repo.resolve()
    cfg = config_module.load(repo)
    kinds = _discover(repo, cfg)
    chosen = _expand(paths) if paths else sorted(kinds)
    all_kinds = sorted({*kinds, *chosen})
    findings = _Findings()
    docs: list[_Doc] = []
    for file_path in all_kinds:
        d, error = _read_doc(file_path, repo, cfg, kinds)
        _front_matter(d, error, findings)
        _check_fields(d, strict, findings)
        _cited_paths(d, repo, cfg.docs.path_roots, findings)
        _anchors(d, findings)
        _links(d, findings)
        docs.append(d)
    by_id = _ids(docs, findings)
    _references(docs, by_id, findings)
    _cycles(by_id, findings)
    _merged(docs, merged, findings)
    rels = {_relative(repo, a) for a in chosen}
    visible = tuple(
        a
        for a in sorted(findings.items, key=lambda a: (a.path, a.level != "error"))
        if a.path in rels
    )
    count = Counter(d.kind or "unknown" for d in docs if d.rel in rels)
    return Report({k: count[k] for k in (*KINDS, "unknown") if count[k]}, visible)


def lines(rel: Report) -> list[str]:
    """One line per finding, then the summary."""
    output = [
        f"{a.path}: {'ERROR' if a.level == 'error' else 'WARNING'}: {a.field_name}: {a.message}"
        for a in rel.findings
    ]
    total = sum(rel.documents.values())
    by_kind = ", ".join(f"{k} {n}" for k, n in rel.documents.items()) or "none"
    output.append(f"{total} documents ({by_kind}); {rel.errors} errors, {rel.warnings} warnings")
    return output


def to_json(rel: Report) -> dict[str, Any]:
    return {
        "documents": rel.documents,
        "errors": rel.errors,
        "warnings": rel.warnings,
        "by_rule": dict(Counter(f"{a.level}:{a.rule}" for a in rel.findings)),
        "findings": [
            {
                "level": a.level,
                "path": a.path,
                "field": a.field_name,
                "rule": a.rule,
                "message": a.message,
            }
            for a in rel.findings
        ],
    }
