"""Default per-Norn agent routing: maps task lanes, touched paths and criticality to responsible
`implementers` and `reviewers` (including multi-agent pairs).

Priority order:
  1. Explicit `implementers` / `reviewers` in the unit's `+++` frontmatter (always wins).
  2. Explicit `[routing.lanes.<lane>]` override in `.bifrost/config.toml`.
  3. Built-in specialty heuristics (Claude for security/reliability/architecture/DDD/verification;
     Gemini for frontend/UI/datalake/docs/specs/classification; multi-agent `claude + gemini` for
     full-stack units touching both backend and frontend).
  4. `[routing].default_implementers` / `default_reviewers`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bifrost import frontmatter
from bifrost.config import Config, RoutingCfg

if TYPE_CHECKING:
    from bifrost.plan import Unit

_SPEC_LANES = frozenset({"especificacao", "spec", "specs", "planejamento", "planning"})
_FRONTEND_LANES = frozenset({"frontend", "ui", "web", "design"})
_DATA_DOCS_LANES = frozenset(
    {
        "datalake",
        "lake",
        "data",
        "analytics",
        "classificacao",
        "classification",
        "documentacao",
        "docs",
        "documentation",
    }
)
_VERIFY_LANES = frozenset({"verificacao", "verification", "pentest", "stress", "qa"})
_DEEP_BACKEND_LANES = frozenset(
    {
        "seguranca",
        "security",
        "confiabilidade",
        "reliability",
        "arquitetura",
        "architecture",
        "infra",
        "auth",
        "identity",
        "database",
        "db",
        "core",
    }
)
_FULLSTACK_LANES = frozenset({"fontes", "sources", "catalogo", "catalog", "fullstack"})

_FE_EXTS = (".tsx", ".jsx", ".css", ".scss", ".vue", ".svelte")
_BE_PREFIXES = ("backend/", "api/", "server/", "infra/", "alembic/")
_FE_PREFIXES = ("frontend/", "web/", "ui/", "client/")


def _touches_kind(touches: Sequence[str]) -> tuple[bool, bool, bool]:
    """`(has_frontend, has_backend, docs_only)` inferred from `touches` globs."""
    paths = [p.strip().lower() for p in touches if p and p.strip() not in ("**", "*")]
    if not paths:
        return False, False, False
    docs_only = all(p.startswith("docs/") or p.endswith(".md") for p in paths)
    has_fe = any(p.startswith(_FE_PREFIXES) or p.endswith(_FE_EXTS) for p in paths)
    has_be = any(
        p.startswith(_BE_PREFIXES) or (p.endswith(".py") and not p.startswith("docs/"))
        for p in paths
    )
    return has_fe, has_be, docs_only


def suggest(
    *,
    lane: str | None = None,
    touches: Sequence[str] = (),
    title: str = "",
    critical: bool = False,
    review: str = "agent",
    routing: RoutingCfg | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Suggest `(implementers, reviewers)` for a unit based on lane, touches, criticality and
    review mode."""
    cfg = routing or RoutingCfg()
    lane_key = (lane or "").strip().lower()
    if lane_key and lane_key in cfg.lanes:
        override = cfg.lanes[lane_key]
        impl = override.implementers or cfg.default_implementers
        rev = override.reviewers or cfg.default_reviewers
        return impl, rev

    has_fe, has_be, docs_only = _touches_kind(touches)
    lower_title = title.lower()

    if review == "human" or lane_key in _SPEC_LANES:
        revs = ("owner",) if review == "human" else ("claude",)
        return ("gemini",), revs

    if lane_key in _FRONTEND_LANES or (has_fe and not has_be):
        return ("gemini",), ("claude",)

    if lane_key in _DATA_DOCS_LANES or docs_only:
        return ("gemini",), ("claude",)

    if lane_key in _VERIFY_LANES or "pentest" in lower_title or "estresse" in lower_title:
        return ("claude",), ("gemini", "owner")

    if critical or lane_key in _DEEP_BACKEND_LANES:
        return ("claude",), (("gemini", "owner") if critical else ("gemini",))

    if lane_key in _FULLSTACK_LANES or (has_fe and has_be):
        return ("claude", "gemini"), ("claude", "gemini")

    return cfg.default_implementers, cfg.default_reviewers


def resolve(unit: Unit, cfg: Config) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Final `(implementers, reviewers)` for `unit`: explicit frontmatter always wins; when
    `cfg.routing.auto_assign` is enabled, missing fields are filled by `suggest(...)`."""
    impl, rev = unit.implementers, unit.reviewers
    if not cfg.routing.auto_assign or (impl and rev):
        return impl, rev
    s_impl, s_rev = suggest(
        lane=unit.lane,
        touches=unit.touches,
        title=unit.title,
        critical=unit.critical,
        review=unit.review,
        routing=cfg.routing,
    )
    return impl or s_impl, rev or s_rev


_KEY_LINE = re.compile(
    r"^(implementers|implementer|implementador|implementadores|assignee|assignees|"
    r"reviewers|reviewer|revisor|revisores|validator|validators|validador|validadores)\s*=",
    re.M,
)


def stamp_unit_file(
    file: Path,
    implementers: Sequence[str],
    reviewers: Sequence[str],
    *,
    force: bool = False,
) -> bool:
    """Insert or update `implementers` and `reviewers` inside a unit file's `+++` TOML frontmatter.
    Returns True if the file was modified."""
    text = file.read_text(encoding="utf-8")
    meta, error, _body = frontmatter.split_front_matter(text)
    if meta is None or error is not None:
        return False
    norm = frontmatter.normalize(meta).meta
    has_impl = "implementers" in norm
    has_rev = "reviewers" in norm
    if not force and has_impl and has_rev:
        return False
    end = text.find("\n+++\n", 4)
    if end < 0:
        return False
    head = text[4:end]
    rest = text[end:]
    if force:
        kept_lines = [line for line in head.splitlines() if not _KEY_LINE.match(line.strip())]
        head = "\n".join(kept_lines)
        has_impl = False
        has_rev = False
    additions: list[str] = []
    if not has_impl and implementers:
        vals = ", ".join(json.dumps(x) for x in implementers)
        additions.append(f"implementers = [{vals}]")
    if not has_rev and reviewers:
        vals = ", ".join(json.dumps(x) for x in reviewers)
        additions.append(f"reviewers = [{vals}]")
    if not additions:
        return False
    sep = "" if not head or head.endswith("\n") else "\n"
    updated = f"+++\n{head}{sep}" + "\n".join(additions) + rest
    if updated == text:
        return False
    file.write_text(updated, encoding="utf-8")
    return True


def assign_units(
    units_dir: Path,
    cfg: Config,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Compute and optionally stamp `implementers`/`reviewers` into every unit in `units_dir`."""
    from bifrost import plan

    units = plan.read_units(units_dir, config=cfg)
    report: list[dict[str, Any]] = []
    for unit in units:
        s_impl, s_rev = suggest(
            lane=unit.lane,
            touches=unit.touches,
            title=unit.title,
            critical=unit.critical,
            review=unit.review,
            routing=cfg.routing,
        )
        final_impl = s_impl if force or not unit.implementers else unit.implementers
        final_rev = s_rev if force or not unit.reviewers else unit.reviewers
        changed = False
        if not dry_run:
            changed = stamp_unit_file(unit.file, final_impl, final_rev, force=force)
        else:
            changed = (final_impl != unit.implementers) or (final_rev != unit.reviewers)
        report.append(
            {
                "id": unit.id,
                "file": unit.file.name,
                "lane": unit.lane,
                "implementers": list(final_impl),
                "reviewers": list(final_rev),
                "multi_agent": len(final_impl) > 1,
                "changed": changed,
            }
        )
    return report
