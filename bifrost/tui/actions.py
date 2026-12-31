"""The actions of the TUI. No Textual. The reversible ones: `claim`, `grant-round`, `ack` and
`plan sync`. The critical ones: `merge` and `abandon`, which call the same core functions as the CLI
and take the owner's answer as an `ask` callable (the app passes its modal; tests pass a fake).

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
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bifrost import config as config_module
from bifrost import core, factory_config, factory_run, overview, owner, plan, pr
from bifrost import merge as native_merge
from bifrost.config import Config
from bifrost.tui import load

Opener = Callable[[Path], sqlite3.Connection]
Ask = Callable[[str, "Preview"], bool]  # the question the CLI would print, and what it refers to
Log = Callable[[str], None]
Route = Literal["inprocess", "tmux_popup", "suspend"]

NOT_INITIALIZED = "not initialized: this project has no database, and the TUI does not create one"
REPO_UNKNOWN = (
    "repository path is unknown: add it under [projects.<id>] in ~/.config/bifrost/projects.toml"
)
NO_REVIEW = "no review is waiting for a reviewer"
NO_VERDICT = "no verdict to acknowledge"
NO_PHASE = "no phase in the queue to grant on"
NO_PHASE_TO_MERGE = "no phase selected in the queue"
GROUP_HEADER = "this row is a group header: move the cursor to a phase"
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
    """The exact effect in words, and the command that does the same thing from a terminal.
    `typed` is the text the owner must type before `y` counts (the phase id of a critical phase);
    empty when `y` alone is the go-ahead."""

    effect: str
    command: str
    typed: str = ""


def claim(
    db: Path, agent: str, review: int, *, repo: Path | None = None, opener: Opener = core.open_db
) -> Done:
    """With `repo`, the repository's rules about who may review apply (`review_other_family`),
    as they do in `bifrost claim` and in the MCP tool."""
    cfg = config_module.load(repo) if repo is not None else None
    with closing(opener(db)) as con:
        core.claim_review(con, agent, review, config=cfg)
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
            common_rules=cfg.common_rules_file(units_dir), config=cfg,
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


# ── critical actions: the owner's go-ahead, then the core's own checks ──────────────────────────


def merge(
    db: Path,
    repo: Path,
    phase: str,
    *,
    ask: Ask,
    opener: Opener = core.open_db,
    log: Log = lambda _text: None,
) -> Done:
    """`bifrost merge PHASE` (native), in the CLI's order: the gate (exists, APPROVED), the head
    check in git, the owner's answer through `ask`, then the core's merge. A critical phase is
    offered too: its preview asks for the phase id typed before the yes (`typed`), and its CLI
    line has `--user-ok`. Every path that asks the owner needs `ask` to return True, else nothing
    is recorded (`confirm_merge`). Refusals are the core's `BifrostError`s."""
    cfg = config_module.load(repo)
    with closing(opener(db)) as con:
        is_pr = cfg.merge.strategy == "pr"
        # the owner's answer below is the go-ahead a critical phase needs: the gate lets it pass
        f, r = owner.merge_gate(con, phase, user_ok=True)
        critical = owner.is_critical(f, r)
        log(f"gate ok: {phase} is APPROVED by review {r['id']}")
        if is_pr:
            if cfg.merge.pr_require_owner:
                preview = pr_preview(
                    db, repo, phase, f["title"], core.pr_base(con, f), r, critical=critical
                )
                owner.confirm_merge(
                    con, repo, phase, r["id"], interactive=owner.interactive_terminal(),
                    confirm=lambda question: ask(question, preview),
                    system_user=owner.system_user(), action="opening the PR",
                )  # fmt: skip
                log("owner answered yes; running checks, pushing branch and opening PR")
            else:
                log("running checks, pushing branch and opening PR")
            res = pr.open_pr(con, repo, cfg, phase)
            log(f"PR open: {res['pr_url']}")
            return Done(f"PR opened for {phase}: {res['pr_url']}", load.ALL_TABS)
        with native_merge.lock(repo):
            native_merge.check_parent(con, f, r)  # refuse before asking the owner
            preview = merge_preview(
                db, repo, phase, f["title"], f["base_branch"], r, critical=critical
            )
            owner.confirm_merge(
                con, repo, phase, r["id"], interactive=owner.interactive_terminal(),
                confirm=lambda question: ask(question, preview), system_user=owner.system_user(),
            )  # fmt: skip
            log("owner answered yes; running the merge, the checks and the push")
            res = native_merge.merge_phase(
                con, repo, cfg, phase, confirmed=(r["id"], r["head_sha"]), locked=True
            )
        warning = f" (warning: {res['warning']})" if "warning" in res else ""
        log(f"the phase is MERGED{warning}")
    return Done(f"merged {phase} into {f['base_branch']}{warning}", load.ALL_TABS)


def pr_sync(db: Path, repo: Path, *, opener: Opener = core.open_db) -> Done:
    """`bifrost pr sync`: checks open PRs via `gh pr view` and marks merged ones as MERGED."""
    with closing(opener(db)) as con:
        res = pr.sync_prs(con, repo)
    merged_n = len(res["merged"])
    open_n = len(res["open"])
    closed_n = len(res["closed"])
    err_n = len(res["errors"])
    elsewhere = ", ".join(f"{x['phase']} into {x['base']}" for x in res["merged_elsewhere"])
    parts = [f"PR sync: {merged_n} merged", f"{open_n} open"]
    if closed_n:
        parts.append(f"{closed_n} closed")
    if err_n:
        parts.append(f"{err_n} errors")
    if elsewhere:
        parts.append(f"not recorded, merged elsewhere: {elsewhere}")
    return Done(", ".join(parts), load.ALL_TABS)


def abandon(db: Path, phase: str, reason: str, *, opener: Opener = core.open_db) -> Done:
    """`bifrost abandon PHASE --reason`. The CLI has no owner check here; the TUI requires a
    terminal at action time as well, and the modal's `y` is the go-ahead."""
    if not owner.interactive_terminal():
        raise core.BifrostError(owner.terminal_refusal("BIFROST_ERROR"))
    with closing(opener(db)) as con:
        core.abandon(con, phase, reason)
    return Done(f"phase {phase} dropped: no review and no merge", load.ALL_TABS)


def reject(
    db: Path,
    phase: str,
    reason: str,
    *,
    notes: Sequence[Mapping[str, str]] = (),
    opener: Opener = core.open_db,
) -> Done:
    """Reject a review/merge proposal and return `phase` to `CHANGES_REQUESTED` with `reason`
    and any attached Norn notes as structured findings."""
    if not owner.interactive_terminal():
        raise core.BifrostError(owner.terminal_refusal("BIFROST_ERROR"))
    with closing(opener(db)) as con:
        res = core.reject_phase(con, phase, reason, notes=notes)
    attached = int(res["notes_attached"])
    suffix = f", {attached} note(s) attached" if attached else ""
    return Done(
        f"phase {phase} rejected -> back to work queue (review #{res['review']}{suffix})",
        load.ALL_TABS,
    )


def load_factory(repo: Path) -> factory_config.Factory | None:
    """Configured `[factory]` runner for `repo`, or None when unattended runner is off."""
    return factory_config.load(repo)


def start_phase(
    db: Path,
    repo: Path,
    agent: str,
    phase: str,
    *,
    opener: Opener = core.open_db,
) -> Done:
    """Manually claim a ready phase and create its worktree, bypassing `max_agents`."""
    cfg = config_module.load(repo)
    with closing(opener(db)) as con:
        res = core.start_phase(
            con, repo, agent, phase, config=cfg, ignore_agent_limit=True
        )
    return Done(
        f"started {phase} for {agent} ({res['branch']} -> {res['worktree']})",
        load.ALL_TABS,
    )


def start_phase_factory(
    db: Path,
    repo: Path,
    phase: str,
    *,
    opener: Opener = core.open_db,
) -> Done:
    """Manually launch a ready phase via the configured `[factory]` `.impl` client, bypassing
    `max_agents`."""
    if not owner.interactive_terminal():
        raise core.BifrostError(owner.terminal_refusal("RUN_NEEDS_OWNER"), code="RUN_NEEDS_OWNER")
    found = factory_config.load(repo)
    if found is None:
        raise core.BifrostError(
            "factory runner is not configured for this repo", code="FACTORY_OFF"
        )
    cfg = config_module.load(repo)
    with closing(opener(db)) as con:
        done = factory_run.run_phase(
            con, repo, found, phase, config=cfg, ignore_agent_limit=True
        )
    if done.outcome == "ok":
        return Done(f"phase {phase} finished (review requested); log: {done.log}", load.ALL_TABS)
    detail = f": {done.detail}" if done.detail else ""
    raise core.BifrostError(
        f"manual run of {phase} {done.outcome}{detail} (log: {done.log})",
        code="RUN_CLIENT_FAILURE" if done.outcome == "client_failure" else "BIFROST_ERROR",
    )


def start_phase_preview(
    db: Path,
    repo: Path,
    phase: str,
    agent: str,
    *,
    factory: factory_config.Factory | None = None,
) -> Preview:
    if factory is not None:
        cmd = " ".join(factory.impl.command[:4])
        if len(factory.impl.command) > 4:
            cmd += " …"
        effect = (
            f"Manually launches phase {phase} in the background via the configured [factory] "
            f".impl client (`{cmd}`, agent `factory-{phase}-impl`, family `{factory.impl.family}`)."
            "\nBypasses the `max_agents` parallel limit. Press `l` (Live) to watch logs & diffs."
        )
        return Preview(effect, _cli_line(db, repo, "run", "--phase", phase))
    effect = (
        f"Manually starts phase {phase} for `{agent}`: claims the phase and creates its git "
        "branch and worktree right away.\n"
        "Bypasses the `max_agents` parallel limit (still checks blockers and file contention)."
    )
    command = f"core.start_phase({phase!r}, agent={agent!r}, ignore_agent_limit=True)"
    return Preview(effect, command)


CRITICAL_NOTE = (
    "This phase is critical: to confirm, type its id exactly, then press y. The CLI needs "
    "--user-ok for it."
)


def merge_preview(
    db: Path,
    repo: Path,
    phase: str,
    title: str,
    base: str,
    review: sqlite3.Row,
    *,
    critical: bool = False,
) -> Preview:
    head = str(review["head_sha"])[:8]
    effect = (
        f"phase {phase}: {title}\n"
        f"review {review['id']} · base {base} · head {head}\n"
        f"Git merges the approved commit into {base} with --no-ff and pushes it. The phase is "
        "marked MERGED only after git confirms the commit is in the base. A conflict or a failed "
        "check changes nothing."
    )
    args = ["merge", phase, "--user-ok"] if critical else ["merge", phase]
    if critical:
        effect += f"\n{CRITICAL_NOTE}"
    return Preview(effect, _cli_line(db, repo, *args), typed=phase if critical else "")


def pr_preview(
    db: Path,
    repo: Path,
    phase: str,
    title: str,
    base: str,
    review: sqlite3.Row,
    *,
    critical: bool = False,
) -> Preview:
    head = str(review["head_sha"])[:8]
    effect = (
        f"phase {phase}: {title}\n"
        f"review {review['id']} · base {base} · head {head}\n"
        f"Runs [merge].checks, pushes the phase branch and opens a PR into {base} via gh. "
        "The phase moves to PR_OPEN and frees its slot, lane and blockers."
    )
    args = ["pr", "open", phase, "--user-ok"] if critical else ["pr", "open", phase]
    if critical:
        effect += f"\n{CRITICAL_NOTE}"
    return Preview(effect, _cli_line(db, repo, *args), typed=phase if critical else "")


def abandon_preview(db: Path, repo: Path | None, phase: str, reason: str) -> Preview:
    effect = (
        f"Takes phase {phase} out of the plan for good (DROPPED): no review and no merge. "
        "The core refuses it if the phase is merged or already dropped, is being worked on "
        "(IN_PROGRESS, IN_REVIEW, APPROVED), or a live phase still depends on it."
    )
    return Preview(effect, _cli_line(db, repo, "abandon", phase, "--reason", reason))


def reject_preview(
    db: Path,
    repo: Path | None,
    phase: str,
    reason: str,
    *,
    notes: Sequence[Mapping[str, str]] = (),
) -> Preview:
    lines = [
        f"Rejects phase {phase} and returns it to CHANGES_REQUESTED in the work queue so the "
        "implementing agent fixes it and requests a new review.",
    ]
    if notes:
        lines.append(f"Attached Norn notes included ({len(notes)}):")
        for note in notes[:5]:
            kind = note.get("kind", "note")
            title = note.get("title", "")
            body = note.get("body", "").splitlines()[0] if note.get("body") else ""
            summary = f"[{kind}] {title}: {body}" if body else f"[{kind}] {title}"
            lines.append(f"  - {summary[:100]}")
    else:
        lines.append("No Second Brain notes attached to this Norn — enter a reason below.")
    if reason.strip():
        lines.append(f"Reason: {reason.strip()}")
    command = (
        f"returns phase {phase} to CHANGES_REQUESTED as owner verdict in {db.name}"
        + (f" ({repo.name})" if repo is not None else "")
    )
    return Preview("\n".join(lines), command)


def not_approved(phase: str, status: str) -> str:
    return f"phase {phase} is {status}; only APPROVED can be merged"


def route(*, in_process: bool, environ: Mapping[str, str]) -> Route:
    """Where a critical action runs: in the app when it can; otherwise in a tmux popup over the
    app when inside tmux; otherwise by suspending the app. The fallbacks are not wired to any key
    yet: every critical action runs in process."""
    if in_process:
        return "inprocess"
    if environ.get("TMUX"):
        return "tmux_popup"
    return "suspend"


def popup_argv(command: str) -> list[str]:
    """The tmux call for the popup fallback: the CLI line runs in a popup over the TUI."""
    return ["tmux", "display-popup", "-E", command]
