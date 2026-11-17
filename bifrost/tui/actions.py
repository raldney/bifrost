"""The reversible actions of the TUI: `claim`, `grant-round`, `ack` and `plan sync`. No Textual.

Each action makes the same core call the CLI makes (`cli._execute`, `cli._plan_command`) on its own
connection, opened with `opener` (`core.open_db` in the app) and closed after. A write refused by
the core raises `BifrostError`; a locked database raises `sqlite3.OperationalError`. Nothing is
written before the owner confirms: the checks and previews here never touch the database.

Identity: `claim` takes the reviewing agent's id (the CLI's `--agent`; the dialog prefills it from
`BIFROST_AGENT`). `ack` acts for the review's author (`implemented_by`), the only agent the core
accepts. `grant-round` and `plan sync` have no identity in the CLI and none here.
"""

import re
import shlex
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from bifrost import config as config_module
from bifrost import core, overview, plan
from bifrost.config import Config
from bifrost.tui import load

Opener = Callable[[Path], sqlite3.Connection]

NOT_INITIALIZED = "not initialized: this project has no database, and the TUI does not create one"
REPO_UNKNOWN = (
    "repository path is unknown: add it under [projects.<id>] in ~/.config/bifrost/projects.toml"
)
NO_REVIEW = "no review is waiting for a reviewer"
NO_VERDICT = "no verdict to acknowledge"
NO_PHASE = "no phase in the queue to grant on"
BUSY = "a change is already running; wait for it to finish"
_COUNT = re.compile(r"[0-9]+")
_CLAIM_HOURS = core.CLAIM_REVIEW_S // 3600


@dataclass(frozen=True)
class Done:
    """What a finished write says, and which tabs now show old data (they are reloaded)."""

    message: str
    tabs: frozenset[str]


@dataclass(frozen=True)
class Preview:
    """The exact effect in words, and the command that does the same thing from a terminal."""

    effect: str
    command: str


def claim(db: Path, agent: str, review: int, *, opener: Opener = core.open_db) -> Done:
    with closing(opener(db)) as con:
        core.claim_review(con, agent, review)
    return Done(f"review {review} claimed by {agent}", frozenset({"queue", "reviews"}))


def grant(db: Path, repo: Path, phase: str, n: int, *, opener: Opener = core.open_db) -> Done:
    cfg = config_module.load(repo)
    with closing(opener(db)) as con:
        result = core.grant_round(con, phase, n, config=cfg)
    return Done(f"phase {phase}: cap is now {result['cap']} returns", frozenset({"queue"}))


def ack(db: Path, agent: str, review: int, *, opener: Opener = core.open_db) -> Done:
    with closing(opener(db)) as con:
        core.ack(con, agent, review)
    return Done(f"verdict on review {review} acknowledged for {agent}", frozenset({"reviews"}))


def plan_sync(
    db: Path, repo: Path, units_dir: Path, base_branch: str, *, opener: Opener = core.open_db
) -> Done:
    """`bifrost plan sync <units_dir> --base-branch <base>` without `--plan` and `--prune`: the
    same reads, then the same `plan.synchronize` (the CLI's `_plan_command`)."""
    cfg = config_module.load(repo)
    specs = plan.discover_specs(units_dir, cfg)
    units = plan.read_units(units_dir, specs, config=cfg)
    with closing(opener(db)) as con:
        summary = plan.synchronize(
            con, repo, units, base_branch=base_branch, plan="plan",
            common_rules=units_dir / cfg.common_rules, config=cfg,
        )  # fmt: skip
    return Done(
        f"plan sync: {summary['phases']} phases; new {len(summary['new'])}, "
        f"updated {len(summary['updated'])}",
        load.ALL_TABS,
    )


def _cli_line(db: Path, repo: Path | None, *args: str) -> str:
    parts = ["bifrost"]
    if repo is not None:
        parts += ["--repo", str(repo)]
    return shlex.join([*parts, "--db", str(db), *args])


def claim_preview(db: Path, repo: Path | None, review: int, phase: str, agent: str) -> Preview:
    effect = (
        f"Claims review {review} (phase {phase}) for {agent} for {_CLAIM_HOURS} hours. The review "
        "leaves the waiting list until the claim ends or a verdict is sent. Nothing else changes."
    )
    return Preview(effect, _cli_line(db, repo, "claim", str(review), "--agent", agent))


def grant_preview(db: Path, repo: Path | None, phase: str, n: int) -> Preview:
    times = "return" if n == 1 else "returns"
    effect = (
        f"Allows {n} more {times} on phase {phase}: its limit rises by {n}. Nothing else changes."
    )
    return Preview(effect, _cli_line(db, repo, "grant-round", phase, "--n", str(n)))


def ack_preview(db: Path, agent: str, review: int) -> Preview:
    effect = (
        f"Marks the verdict on review {review} as read for {agent}, its author. The verdict "
        "stays in the database; only the inbox entry is cleared."
    )
    command = f"no CLI command; the MCP tool ack(review_id={review}) run by agent {agent} does this"
    return Preview(effect, command)


def plan_sync_preview(db: Path, repo: Path, units_dir: Path, base_branch: str) -> Preview:
    effect = (
        f"Syncs the queue with the plan's units in {units_dir}: new units become phases, changed "
        "ones are updated. Phases that left the plan stay (the CLI's --prune deletes them). "
        "The plan file is not written and no phase state changes."
    )
    line = _cli_line(db, repo, "plan", "sync", str(units_dir), "--base-branch", base_branch)
    return Preview(effect, line)


def grant_form_preview(db: Path, repo: Path, phase: str, text: str) -> Preview:
    """The grant preview for what is typed; a count that is not valid says why instead."""
    try:
        n = parse_count(text)
    except ValueError as exc:
        return Preview(str(exc), "")
    return grant_preview(db, repo, phase, n)


def count_error(text: str) -> str | None:
    try:
        parse_count(text)
    except ValueError as exc:
        return str(exc)
    return None


def sync_error(repo: Path, units: str, base: str) -> str | None:
    """Why the plan sync form cannot run yet, or None."""
    if not units.strip():
        return "the units folder is required"
    if not units_path(repo, units).is_dir():
        return f"{units_path(repo, units)} is not a folder"
    if not base.strip():
        return "the integration branch is required"
    return None


def parse_count(text: str) -> int:
    """The `--n` of grant-round as the dialog reads it: a whole number of at least 1."""
    value = text.strip()
    if _COUNT.fullmatch(value) is None or int(value) < 1:
        raise ValueError("the count must be a whole number of at least 1")
    return int(value)


def units_path(repo: Path, text: str) -> Path:
    """The units folder as typed: absolute or `~` as given, else relative to the repository."""
    path = Path(text.strip()).expanduser()
    return path if path.is_absolute() else repo / path


def default_units_dir(repo: Path, cfg: Config) -> str:
    """The folder of the first unit found by `[docs] units_glob`, or "" when there is none."""
    for pattern in cfg.docs.units_glob:
        for unit in sorted(repo.glob(pattern)):
            return str(unit.parent)
    return ""


def blocker(project: overview.Project, *, needs_repo: bool) -> str | None:
    """Why a write cannot run on this project, or None. Checked before any dialog opens."""
    if not project.has_db:
        return NOT_INITIALIZED
    if needs_repo and project.repo is None:
        return REPO_UNKNOWN
    return None
