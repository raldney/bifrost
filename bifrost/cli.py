"""bifrost CLI: inspection, seed and the actions only the user takes (critical-phase go-ahead)."""

import argparse
import dataclasses
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from bifrost import config as config_module
from bifrost import (
    connect,
    core,
    docscheck,
    env,
    factory_config,
    factory_run,
    flow,
    gc,
    guard,
    memory,
    merge,
    migrate,
    newproject,
    overview,
    owner,
    plan,
    plans,
    pr,
    reconcile,
    requests,
    routing,
    signals,
    specs,
    state_mirror,
    sync,
)
from bifrost import init as init_module
from bifrost.brain import cli as brain_cli
from bifrost.brain.config import user_config_path
from bifrost.config import Config
from bifrost.log import log
from bifrost.tui import themes as tui_themes


def _interactive_terminal() -> bool:
    return owner.interactive_terminal()


def _confirm_human_ok(
    con: sqlite3.Connection,
    review_id: int,
    *,
    action: str = "the critical merge",
    code: str = "BIFROST_ERROR",
) -> None:
    """The owner's go-ahead at this terminal (`bifrost/owner.py`): stdin and stdout must be a TTY
    and the prompt must be answered `y`. The wording and refusals are the owner module's."""
    owner.require_owner(
        con, review_id, interactive=_interactive_terminal(), confirm=owner.ask_terminal,
        action=action, code=code,
    )  # fmt: skip


def _system_user() -> str:
    return owner.system_user()


_NOTIFY_KINDS = {
    "agent_connected",
    "agent_disconnected",
    "agent_lost",
    "review_requested",
    "review_decided",
}


def _sentence(e: dict[str, Any]) -> str:
    """A readable line for an event, used in the terminal and in the notification."""
    d, who, ref = e["data"], e["agent"], e["ref"]
    texts = {
        "agent_connected": f"{who} connected",
        "agent_disconnected": f"{who} disconnected",
        "agent_lost": f"{who} lost session",
        "phase_started": f"{who} started {ref}",
        "phase_reassigned": f"owner moved {ref} from {d.get('previous')} to {d.get('to')}",
        "review_requested": f"{who} requested review of {ref}",
        "review_claimed": f"{who} claimed review of {ref}",
        "review_decided": f"{who} decided {ref}: {d.get('verdict')}",
        "merge_confirmed": f"{who} owner confirmed merge of {ref}",
    }
    return texts.get(e["kind"], f"{e['kind']} {who or ''} {ref or ''}".strip())


def _notify(title: str, text: str) -> None:
    """Desktop notification (notify-send); without it, does nothing."""
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "bifrost", title, text], check=False)


def _follow(con: sqlite3.Connection, args: argparse.Namespace) -> None:
    last = args.since
    if last is None:  # default: only what happens from now on
        lines = core.events_since(con, 0, 1_000_000)
        last = lines[-1]["id"] if lines else 0
    while True:
        for e in core.events_since(con, last):
            last = e["id"]
            clock = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
            print(f"{clock}  {_sentence(e)}", flush=True)
            if args.notify and e["kind"] in _NOTIFY_KINDS:
                _notify("bifrost", _sentence(e))
        if args.once:
            return
        core.agents_online(
            con
        )  # sweeps lost sessions: emits `agent_lost` without depending on anyone
        time.sleep(args.interval)


def _wait(
    con: sqlite3.Connection,
    args: argparse.Namespace,
    cfg: Config | None,
    review_cfg: Config | None = None,
) -> Any:
    """Blocks until there is what the caller waits for and prints the finding (exit 0), or until
    time runs out (exit 2). Meant to run in the background: when it ends, whoever launched it is
    woken up. Read-only; never renews a claim nor takes anything. `--reviews` wakes only for a
    review the waiting agent may claim: the agent given to it, else `--inbox`'s or `--ready`'s;
    with none, any pending review."""
    if not args.reviews and not args.inbox and not args.ready:
        raise core.BifrostError(
            "say what to wait for: --reviews, --inbox AGENT and/or --ready AGENT"
        )
    limit = time.time() + args.timeout if args.timeout else None
    start = time.time()
    wanted = [n for n, v in (("reviews", args.reviews), (f"inbox {args.inbox}", args.inbox),
                           (f"queue of {args.ready}", args.ready)) if v]  # fmt: skip
    log(
        f"wait: waiting for {', '.join(wanted)} (polling every {args.interval}s; "
        f"{'no limit' if limit is None else f'limit {args.timeout}s'})"
    )
    last_warning = start
    reviewer = args.reviews if isinstance(args.reviews, str) else (args.inbox or args.ready)
    while True:
        finding: dict[str, Any] = {}
        if args.reviews and (pending := core.claimable_reviews(con, reviewer, config=review_cfg)):
            finding["pending_reviews"] = pending
        if args.inbox and (msgs := core.inbox(con, args.inbox, renew=False)):
            finding["inbox"] = {args.inbox: msgs}
        if args.ready and (
            queue := core.ready_work(con, args.ready, renew=False, config=cfg)["queue"]
        ):
            finding["queue"] = {args.ready: queue}
        if finding:
            log(f"wait: found {', '.join(finding)} after {int(time.time() - start)}s")
            return finding
        if limit is not None and time.time() >= limit:
            log(f"wait: timed out ({int(time.time() - start)}s) with nothing new")
            raise _TimedOut
        if time.time() - last_warning >= 60:
            last_warning = time.time()
            log(f"wait: nothing yet ({int(last_warning - start)}s of waiting)")
        time.sleep(args.interval)


class _TimedOut(Exception):
    """`wait` reached the end of the time without finding anything (exit 2, not an error)."""


_INDEX_HEADER = "# Specs index\n\nGenerated by `bifrost plan index`; do not edit by hand.\n\n"


def _plan_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`plan sync`: the plan's units become the queue and the state goes back to the plan table."""
    cfg = config_module.load(repo)
    if args.action == "assign":
        entries = routing.assign_units(
            Path(args.dir), cfg, force=args.force, dry_run=args.dry_run
        )
        return {
            "units": len(entries),
            "changed": sum(1 for e in entries if e["changed"]),
            "dry_run": args.dry_run,
            "assignments": entries,
        }
    if args.action == "index":
        text = plan.index(con, Path(args.dir), config=cfg)
        if args.out:
            Path(args.out).write_text(_INDEX_HEADER + text + "\n", encoding="utf-8")
            return {"index": args.out}
        print(text)
        return None
    specs = [Path(d) for d in args.specs or ()] or plan.discover_specs(Path(args.dir), cfg)
    log(
        f"plan {args.action}: units from {args.dir}; specs from "
        f"{', '.join(str(s) for s in specs) if specs else '(no specs folder)'}"
    )
    units = plan.read_units(Path(args.dir), specs, config=cfg)
    log(f"plan {args.action}: {len(units)} units in the plan")
    if args.action == "sync":
        ref = str(Path(args.plan)) if args.plan else "plan"
        pruned: list[str] | None = None
        if args.prune:  # before the sync: the sync recreates the dependencies of what is left
            pruned = plan.prune(con, units)
            log(f"plan sync: pruned {len(pruned)} phases outside the plan {pruned or ''}")
        summary = plan.synchronize(
            con,
            repo,
            units,
            base_branch=args.base_branch,
            plan=ref,
            common_rules=cfg.common_rules_file(Path(args.dir)),
            config=cfg,
        )
        if pruned is not None:
            summary["pruned"] = pruned
        if args.plan:
            summary["plan_updated"] = plan.write_table(
                Path(args.plan), plan.table(con, units, config=config_module.load_or_default(repo))
            )
            log(
                f"plan sync: plan table {args.plan} "
                f"{'UPDATED' if summary['plan_updated'] else 'unchanged'}"
            )
        return summary
    text: str = plan.table(con, units, config=config_module.load_or_default(repo))
    print(text)
    return None


def _memory_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`remember`/`forget`/`prime`: the durable memory, mirrored in `.bifrost/memory.jsonl`."""
    log(f"{args.command}: syncing {repo / memory.FILE} with the database")
    memory.synchronize(con, repo)
    if args.command == "prime":
        print(memory.prime(con, repo))
        return None
    if args.command == "remember":
        mid = memory.remember(con, args.text, tag=args.tag, author=os.environ.get("BIFROST_AGENT"))
    else:
        memory.forget(con, args.id)
        mid = args.id
    memory.synchronize(con, repo)
    log(f"{args.command}: fact {mid} stored and mirrored in {memory.FILE}")
    return {"id": mid, "file": str(memory.FILE)}


def _read_commands(con: sqlite3.Connection, args: argparse.Namespace) -> Any:
    match args.command:
        case "status":
            repo = _repo(args)
            return core.status(con, repo=repo, config=config_module.load_or_default(repo))
        case "pending":
            return core.list_pending(con)
        case "agents":
            return core.agents_online(con)
        case _:
            _follow(con, args)
            return None


def _repo(args: argparse.Namespace) -> Path:
    """`--repo`, `BIFROST_REPO` or the current directory's git repository (also in a worktree)."""
    repo = args.repo or os.environ.get("BIFROST_REPO")
    if repo:
        return Path(repo).resolve()
    root = connect.repo_root(Path.cwd())
    if root is None:
        raise core.BifrostError(
            "could not find the repository: run inside it, use --repo or set BIFROST_REPO"
        )
    return root.resolve()


def _print(parsed: Any) -> None:
    print(json.dumps(parsed, ensure_ascii=False, indent=2))


def _extras(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    handlers = {
        "grant-round": lambda: core.grant_round(
            con, args.phase, args.n, config=config_module.load(repo)
        ),
        "abandon": lambda: core.abandon(con, args.phase, args.reason),
        "mark-merged": lambda: core.mark_merged_by_owner(
            con, repo, args.phase, args.sha, fetch=not args.no_fetch
        ),
        "reassign": lambda: core.reassign(con, args.phase, args.agent),
        "reconcile": lambda: _reconcile(con, repo, args),
        "stats": lambda: _stats(con, repo),
        "run": lambda: _run_factory(con, repo, args),
        "merge": lambda: _merge(con, repo, args),
        "pr": lambda: _pr_command(con, repo, args),
        "gc": lambda: gc.collect(con, repo, dry_run=args.dry_run),
        "requests": lambda: _requests_command(con, repo, args),
        "plan-review": lambda: _plan_review_command(con, repo, args),
    }
    handler = handlers.get(args.command)
    return handler() if handler is not None else _state(con, repo, args)


def _requests_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost requests [list|grant ID|decline ID|answer ID]`: what agents asked of the owner."""
    cfg = config_module.load_or_default(repo)
    if args.action == "list":
        return requests.listing(con, only_open=not args.all, config=cfg)
    if args.id is None:
        raise core.BifrostError(f"requests {args.action} needs the request id")
    _owner_at_terminal("REQUEST_NEEDS_OWNER")
    return requests.decide(
        con, args.id, grant=args.action == "grant", answer=args.answer or "",
        answering=args.action == "answer", config=cfg,
    )  # fmt: skip


def _owner_at_terminal(code: str) -> None:
    """An answer only the owner gives (a request, a plan) needs a person at a terminal, like the
    merge: an agent's shell call is refused."""
    if not _interactive_terminal():
        raise core.BifrostError(owner.terminal_refusal(code), code=code)


def _plan_review_command(con: sqlite3.Connection, _repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost plan-review [list|approve ID|return ID --notes ...]`: the owner's verdict on the
    plans agents sent before writing code."""
    if args.action == "list":
        return plans.listing(con)["to_review"]
    if args.id is None:
        raise core.BifrostError(f"plan-review {args.action} needs the plan id")
    _owner_at_terminal("PLAN_NEEDS_OWNER")
    verdict = "approved" if args.action == "approve" else "changes_requested"
    return plans.decide(con, core.OWNER, args.id, verdict, notes=args.notes or "", owner=True)


def _stats(con: sqlite3.Connection, repo: Path) -> Any:
    _agent_stats(con)
    held = core.blocking(con, config=config_module.load_or_default(repo))
    if held["phases"]:
        print("\nholding the queue (phase, status, agent, minutes since started -> waiting):")
    for b in held["phases"]:
        minutes = "-" if b["minutes"] is None else str(b["minutes"])
        print(
            f"  {b['phase']:14} {b['status']:18} {b['agent'] or '-':12} {minutes:>6}"
            f"  -> {', '.join(b['blocks'])}"
        )
    if held["paths"]:
        print("\ncontended paths (path: the phases that want it):")
    for path in held["paths"]:
        print(f"  {path['path']}: {', '.join(path['phases'])}")
    _print_flow(flow.flow_stats(con))
    return None


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h" if seconds < 86400 else f"{seconds / 86400:.1f} d"


def _print_flow(plans: dict[str, Any]) -> None:
    for name, p in plans.items():
        print(
            f"\nflow of plan {name}: {p['merged']}/{p['phases']} merged,"
            f" {p['measured']} measured (mean / median)"
        )
        for label, key in (
            ("start -> review request", "start_to_first_review_s"),
            ("approval -> merge", "approval_to_merge_s"),
        ):
            x = p[key]
            print(f"  {label:24} {_duration(x['mean'])} / {_duration(x['median'])} ({x['n']})")
        rounds = p["rounds_per_phase"]
        mean, median = ("-", "-") if not rounds["n"] else (rounds["mean"], rounds["median"])
        print(f"  {'review rounds':24} {mean} / {median}")
        weeks = ", ".join(f"{w}: {n}" for w, n in p["merged_per_week"].items())
        print(f"  {'merged per week':24} {weeks or '-'}")
        sizes = ", ".join(
            f"{size}: {'-' if s['per_phase'] is None else s['per_phase']} ({s['phases']})"
            for size, s in p["returns_by_first_review_size"].items()
        )
        print(f"  {'returns/phase by size':24} {sizes}")
        apart = ", ".join(f"{k.replace('_', ' ')}: {n}" for k, n in p["apart"].items() if n)
        if apart:
            print(f"  {'counted apart':24} {apart}")
def _agent_stats(con: sqlite3.Connection) -> None:
    s = core.stats(con)
    header = (
        f"{'agent':14} {'phases':>5} {'merged':>6} {'reviews':>7} {'returned':>8} {'ret/phase':>9}"
        "  BLOCKER MAJOR MINOR"
    )
    print(header)
    for name, a in s.items():
        x = a["findings"]
        print(
            f"{name:14} {a['phases']:>5} {a['merged']:>6} {a['reviews']:>7} {a['returned']:>8} "
            f"{a['returns_per_phase']:>9}  "
            f"{x['BLOCKER']:>7} {x['MAJOR']:>5} {x['MINOR']:>5}"
        )


def _merge(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost merge`: one phase, or with `--queue` every approved one. An argument that would be
    ignored is refused."""
    if args.queue:
        return _merge_queue(con, repo, args)
    if args.batch:
        raise core.BifrostError("--batch needs --queue")
    if not args.phase:
        raise core.BifrostError("merge needs a phase, or --queue for every approved one")
    return _merge_command(con, repo, args)


def _check_queue(cfg: Config, args: argparse.Namespace) -> None:
    """What `--queue` cannot be combined with."""
    if args.phase:
        raise core.BifrostError("give a phase or --queue, not both")
    if args.message:
        raise core.BifrostError("--message is for one phase: --queue writes each phase's own")
    if args.script or cfg.integration_script is not None:
        raise core.BifrostError("--queue works with the native merge only (no integration script)")
    if cfg.merge.strategy == "pr":
        raise core.BifrostError(
            'this repository uses [merge] strategy = "pr"; run `bifrost pr open PHASE` instead',
            code="MERGE_STRATEGY_IS_PR",
        )


def _merge_queue(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost merge --queue`: every APPROVED phase, parents first, after ONE answer from the
    owner. Without `--batch` each phase goes through the whole native merge and the first failure
    stops the queue, keeping what was merged; a failing `[merge].after` hook is not such a
    failure (the phase is merged by then), so it is listed in `failed` and the queue goes on.
    With `--batch` see `merge.merge_batch`. A phase that cannot be offered (critical, head moved,
    parent left out) is skipped and listed: one answer never covers a critical phase, so
    `--user-ok` changes nothing here."""
    cfg = config_module.load(repo)
    _check_queue(cfg, args)
    with merge.lock(repo):  # before asking: a second merge gets no question
        return _ask_and_merge(con, repo, cfg, batch=args.batch)


def _ask_and_merge(
    con: sqlite3.Connection, repo: Path, cfg: Config, *, batch: bool
) -> dict[str, Any]:
    ready, skipped = _mergeable(con, repo)
    if not ready:
        return {"merged": [], "returned": [], "skipped": skipped, "failed": []}
    if not _interactive_terminal():
        code = "MERGE_NEEDS_OWNER"
        raise core.BifrostError(owner.terminal_refusal(code), code=code)
    order = ", ".join(phase for phase, _, _ in ready)
    question = f"Authorize the merge of {len(ready)} approved phase(s), in this order: {order}? "
    if not owner.ask_terminal(question + "[y/N]: "):
        raise core.BifrostError("not confirmed; nothing was stored")
    if batch:
        for phase, review, _ in ready:
            owner.record_confirmed(con, phase, review, system_user=_system_user(), tty=True)
        result = merge.merge_batch(
            con, repo, cfg, [phase for phase, _, _ in ready],
            confirmed={phase: (review, head) for phase, review, head in ready}, locked=True,
        )  # fmt: skip
        log(f"merge --queue --batch: merged {result['merged'] or 'nothing'}")
        return {**result, "skipped": skipped + result["skipped"]}
    return {**_merge_in_turn(con, repo, cfg, ready), "skipped": skipped}


def _merge_in_turn(
    con: sqlite3.Connection, repo: Path, cfg: Config, ready: list[tuple[str, int, str]]
) -> dict[str, Any]:
    """`--queue` without `--batch`: one native merge after the other."""
    merged: list[str] = []
    failed: list[dict[str, str]] = []
    for phase, review, head in ready:
        owner.record_confirmed(con, phase, review, system_user=_system_user(), tty=True)
        try:
            res = merge.merge_phase(
                con, repo, cfg, phase, confirmed=(review, head), locked=True
            )
        except core.BifrostError as e:
            if e.code != "MERGE_HOOK_FAILED":  # that one is raised after the merge and the push
                left = [p for p, _, _ in ready if p not in merged and p != phase]
                raise core.BifrostError(
                    f"the queue stopped at {phase}: {e}\nmerged before it: {merged or 'none'}; "
                    f"not tried: {left or 'none'}",
                    code=e.code,
                ) from e
            log(f"merge --queue: {phase} merged, but a hook after it failed: {e}")
            failed.append({"phase": phase, "code": e.code, "reason": str(e)})
        else:
            if "warning" in res:
                failed.append(merge.warned(phase, res["warning"]))
            log(f"merge --queue: {phase} merged")
        merged.append(phase)
    return {"merged": merged, "returned": [], "failed": failed}


def _mergeable(
    con: sqlite3.Connection, repo: Path
) -> tuple[list[tuple[str, int, str]], list[dict[str, str]]]:
    """The approved phases that pass the pre-flight, as (phase, approved review, head), parents
    first, and the ones that do not, with the reason."""
    ready: list[tuple[str, int, str]] = []
    skipped: list[dict[str, str]] = []
    for phase in _parents_first(con, core.status(con)["phases"]):
        together = frozenset(p for p, _, _ in ready)
        try:
            _, r = owner.merge_gate(con, phase, user_ok=False)
            f, _ = merge.prepare(con, repo, phase, together=together)
            merge.check_parent(con, f, r, together=together)
        except core.BifrostError as e:
            reason = str(e)
            if reason.startswith("critical phase"):
                reason = f"critical phase: merge it alone with `bifrost merge {phase} --user-ok`"
            skipped.append({"phase": phase, "reason": reason})
            continue
        ready.append((phase, r["id"], r["head_sha"]))
    return ready, skipped


def _parents_first(con: sqlite3.Connection, phases: list[dict[str, Any]]) -> list[str]:
    """The APPROVED phases in queue order, except that a phase stacked on another approved one
    comes after it (its branch carries the parent's commits)."""
    approved = [f["id"] for f in phases if f["status"] == "APPROVED"]
    parent = {
        r["id"]: r["stacked_on"]
        for r in con.execute("SELECT id, stacked_on FROM phases WHERE stacked_on IS NOT NULL")
    }
    ordered: list[str] = []
    seen: set[str] = set()  # also what ends a `stacked_on` cycle a legacy database may hold

    def place(phase: str) -> None:
        if phase in seen:
            return
        seen.add(phase)
        if parent.get(phase) in approved:
            place(parent[phase])
        ordered.append(phase)

    for phase in approved:
        place(phase)
    return ordered


def _merge_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost merge PHASE`: runs the integration script of the APPROVED phase with the right
    review.

    Native (default, when neither `integration_script` nor `--script` is set): see
    `bifrost/merge.py` and the `[merge]` table (checks, worktree, after). Legacy script (config
    `integration_script` or `--script`; the script does the whole merge itself; runs with cwd in
    the repo): three positional arguments, `$1` = phase suffix (the `phase` group of
    `branch_pattern`), `$2` = approved review id, `$3` = merge message. An exit code other than 0
    is a failure.

    Legacy environment (besides `$1`..`$3`): `BIFROST_PHASE`, `BIFROST_BRANCH` (stored in the
    database), `BIFROST_BASE_BRANCH` (stored in the database), `BIFROST_MERGE_CONFIRMED`. The old
    names `BIFROST_FASE` and `BIFROST_MERGE_CONFIRMADO` are set too, so existing scripts keep
    working."""
    f, r = owner.merge_gate(con, args.phase, user_ok=args.user_ok)
    cfg = config_module.load(repo)
    native = not args.script and cfg.integration_script is None
    if native:
        if cfg.merge.strategy == "pr":
            raise core.BifrostError(
                f'this repository uses [merge] strategy = "pr"; '
                f"run `bifrost pr open {args.phase}` instead",
                code="MERGE_STRATEGY_IS_PR",
            )
        with merge.lock(repo):
            merge.check_parent(con, f, r)  # refuse before asking the owner
            owner.confirm_merge(
                con, repo, args.phase, r["id"], interactive=_interactive_terminal(),
                confirm=owner.ask_terminal, system_user=_system_user(),
            )  # fmt: skip
            log(f"merge {args.phase}: native")
            return merge.merge_phase(
                con, repo, cfg, args.phase, message=args.message or "",
                confirmed=(r["id"], r["head_sha"]), locked=True,
            )  # fmt: skip
    with merge.lock(repo):
        return _run_script(con, repo, args, cfg, (f, r))


def _run_script(
    con: sqlite3.Connection,
    repo: Path,
    args: argparse.Namespace,
    cfg: Config,
    item: tuple[sqlite3.Row, sqlite3.Row],
) -> Any:
    """The legacy path of `_merge_command`: the project's script does the merge."""
    f, r = item
    phase = config_module.branch_phase(cfg.branch_pattern, f["branch"])
    if phase is None:
        raise core.BifrostError(
            f"branch {f['branch']!r} does not match branch_pattern = {cfg.branch_pattern!r}"
        )
    if args.script:
        script = Path(args.script)
    else:
        assert cfg.integration_script is not None  # `native` is False without --script
        script = repo / cfg.integration_script
        if not script.resolve().is_relative_to(repo.resolve()):
            raise core.BifrostError(
                f"`integration_script = {str(cfg.integration_script)!r}` in "
                f"{repo / config_module.FILE} resolves to {script.resolve()}, outside the "
                "repository; use a script inside the repo or --script"
            )
    merge.check_parent(con, f, r)  # the script merges by itself: refuse before running it
    msg = args.message or f"merge: UT {f['phase']} {f['title']}"
    # Nobody merges but the owner: any phase needs a person answering `y` at a terminal.
    _confirm_human_ok(con, r["id"], action="the merge", code="MERGE_NEEDS_OWNER")
    owner.record_confirmed(
        con, args.phase, r["id"], system_user=_system_user(), tty=_interactive_terminal()
    )
    merge.check_confirmed(con, repo, f, r)
    log(f"merge {args.phase}: {script.name} {phase} {r['id']}")
    # both spellings of each variable, so scripts written for the old names keep working
    script_env = {
        **os.environ,
        **env.both("BIFROST_MERGE_CONFIRMED", f"{args.phase}:{r['id']}"),
        **env.both("BIFROST_PHASE", args.phase),
        "BIFROST_BRANCH": f["branch"],
        "BIFROST_BASE_BRANCH": f["base_branch"],
    }
    rc = subprocess.run(
        [str(script), phase, str(r["id"]), msg], cwd=repo, check=False, env=script_env
    ).returncode
    if rc != 0:
        raise core.BifrostError(f"the integration script {script.name} exited with code {rc}")
    return {"phase": args.phase, "review": r["id"], "merge": "ok"}


def _pr_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost pr open|sync|mark-merged`: pull-request workflow for APPROVED phases."""
    if args.pr_action == "sync":
        return pr.sync_prs(con, repo)
    if args.pr_action == "mark-merged":
        return pr.mark_pr_merged(con, repo, args.phase, sha=args.sha or "")
    cfg = config_module.load(repo)
    f, r = owner.merge_gate(con, args.phase, user_ok=args.user_ok or not cfg.merge.pr_require_owner)
    if cfg.merge.pr_require_owner:
        owner.confirm_merge(
            con,
            repo,
            args.phase,
            r["id"],
            interactive=_interactive_terminal(),
            confirm=owner.ask_terminal,
            system_user=_system_user(),
            action="opening the PR",
        )
    log(f"pr open {args.phase}: pushing {f['branch']} -> {core.pr_base(con, f)}")
    return pr.open_pr(
        con,
        repo,
        cfg,
        args.phase,
        title=args.title or "",
        body=args.body or "",
        draft=True if args.draft else None,
    )


def _state(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    if args.action == "export":
        file = Path(args.file) if args.file else repo / state_mirror.FILE
        n = state_mirror.export_jsonl(con, file)
        log(f"state: {n} rows written to {file}")
        return {"rows": n, "file": str(file)}
    file = Path(args.file) if args.file else state_mirror.read_path(repo)
    added = state_mirror.import_jsonl(con, file)
    log(f"state: imported from {file}: {added}")
    return added


def _merged(args: argparse.Namespace, repo: Path) -> set[str]:
    """Ids of the phases already merged in the bifrost state (no database: none, not created)."""
    db = Path(args.db or os.environ.get("BIFROST_DB") or core.state_path(repo))
    if not db.exists():
        return set()
    con = core.open_db(db)
    try:
        return {r[0] for r in con.execute("SELECT id FROM phases WHERE merged_sha IS NOT NULL")}
    finally:
        con.close()


def _specs(args: argparse.Namespace) -> int:
    """`specs check`: checks units and specs; exit 1 if there is an error."""
    folders = [Path(s) for s in args.specs] if args.specs else None
    repo = _repo(args)
    rel = specs.verify(repo, Path(args.dir), folders, _merged(args, repo))
    if args.json:
        _print(specs.to_json(rel))
    else:
        for p in rel.problems:
            print(f"{p.level}: {p.message}")
        print(f"{rel.units} specs, {rel.errors} errors, {rel.warnings} warnings")
    return rel.code()


def _docs(args: argparse.Namespace) -> int:
    """`docs check`: validates the plan documents by kind; read-only. Exit 1 on an error (or on a
    warning with --strict)."""
    repo = _repo(args)
    paths = [Path(c) for c in args.paths]
    rel = docscheck.verify(repo, paths, strict=args.strict, merged=_merged(args, repo))
    if args.json:
        _print(docscheck.to_json(rel))
    else:
        for line in docscheck.lines(rel):
            print(line)
    return rel.code(strict=args.strict)


def _data_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """seed and export: phases in from a JSON file, the whole state out as JSON lines."""
    if args.command == "seed":
        phases = core.seed_phases(json.loads(Path(args.file).read_text()))
        return core.seed(con, repo, phases, fetch=not args.no_fetch)
    lines = core.export_jsonl(con, config=config_module.load_or_default(repo))
    text = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n"
    if args.out:
        Path(args.out).write_text(text)
        return {"exported": len(lines), "file": args.out}
    sys.stdout.write(text)
    return None


def _review_command(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """claim and submit: the reviewer's two steps, from the terminal."""
    if args.agent == core.OWNER and not _interactive_terminal():
        code = "REVIEW_NEEDS_OWNER"  # `--agent owner` is a person at a terminal, not a shell call
        raise core.BifrostError(owner.terminal_refusal(code), code=code)
    if args.command == "claim":
        core.claim_review(con, args.agent, args.review, config=config_module.load(repo))
        return {"review": args.review, "claimed_by": args.agent}
    findings = json.loads(args.findings) if args.findings else None
    if args.user_ok:
        _confirm_human_ok(con, args.review)
    return core.submit_review(
        con, repo, args.agent, args.review, args.verdict, notes=args.notes,
        findings=findings, user_ok=args.user_ok, fetch=not args.no_fetch,
    )  # fmt: skip


def _reconcile_item(item: reconcile.Item) -> dict[str, Any]:
    found = {"phase": item.phase, "branch": item.branch, "base": item.base, "status": item.status}
    if item.proof is not None and item.recordable:
        return {
            **found, "merge_sha": item.proof.sha, "merged_at": item.proof.merged_at,
            "proved_by": item.proof.method,
            "detail": item.detail,
        }  # fmt: skip
    return {**found, "reason": item.reason, "detail": item.detail}


def _reconcile(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost reconcile`: the phases already merged in git; `--apply` records them after the
    owner's answer at a terminal (refused without one before anything is opened)."""
    if not args.no_fetch:
        fetched = subprocess.run(
            ["git", "-C", str(repo), "fetch", "--quiet", "origin"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        if fetched.returncode != 0:
            log(f"reconcile: fetch failed, reading the local refs: {fetched.stderr.strip()}")
    items = reconcile.report(con, repo)
    ready = [x for x in items if x.recordable]
    refused = [x for x in items if not x.recordable]
    report = {
        "recordable": [_reconcile_item(x) for x in ready],
        "refused": [_reconcile_item(x) for x in refused],
        "counts": {"recordable": len(ready), "refused": len(refused)},
    }
    if not args.apply or not ready:
        return report
    _print(report)
    question = f"Record {len(ready)} phase(s) as merged: {', '.join(x.phase for x in ready)}"
    if ahead := [x.phase for x in ready if x.ahead]:
        question += f" (commits of {', '.join(ahead)} not in the base are left out)"
    named = [x.phase for x in ready if x.proof is not None and x.proof.method == "subject"]
    if named:
        question += f" (only a merge message says so for {', '.join(named)})"
    if not owner.ask_terminal(question + "? [y/N]: "):
        raise core.BifrostError("not confirmed; nothing was stored")
    done = reconcile.apply(con, repo, ready)
    return {
        "recorded": done.recorded,
        "skipped": [{"phase": phase, "reason": why} for phase, why in done.skipped],
    }


def _run_factory(con: sqlite3.Connection, repo: Path, args: argparse.Namespace) -> Any:
    """`bifrost run`: the configured clients over the queue. A client failure is an error."""
    if args.reset:
        return {"phase": args.reset, "reset": factory_run.reset(con, args.reset)}
    found = factory_config.load(repo)
    if found is None:
        raise core.BifrostError(
            f'the runner is off: declare [factory."{repo}"] in {user_config_path()} '
            "(docs/factory-runner.md)",
            code="FACTORY_OFF",
        )
    cfg = config_module.load(repo)
    if args.dry_run:
        return factory_run.dry_run(con, repo, found, config=cfg)
    if args.phase:
        try:
            done = factory_run.run_phase(
                con, repo, found, args.phase, config=cfg, ignore_agent_limit=True
            )
        except KeyboardInterrupt as e:
            raise core.BifrostError("run interrupted", code="RUN_INTERRUPTED") from e
        if done.outcome == "client_failure":
            _print(dataclasses.asdict(done))
            raise core.BifrostError(
                f"client failure in {done.phase}: {done.detail} (log: {done.log})",
                code="RUN_CLIENT_FAILURE",
            )
        return dataclasses.asdict(done)
    try:
        report = factory_run.run(con, repo, found, config=cfg)
    except KeyboardInterrupt as e:
        raise core.BifrostError("run interrupted", code="RUN_INTERRUPTED") from e
    if report.stopped.startswith("client failure"):
        _print(dataclasses.asdict(report))
        raise core.BifrostError(report.stopped, code="RUN_CLIENT_FAILURE")
    return dataclasses.asdict(report)


def _owner_only(args: argparse.Namespace) -> str:
    """The code a command is refused with when there is no terminal; "" for one anybody may run.
    The commands that ask a question check for themselves."""
    match args.command:
        case "mark-merged":
            return "MERGE_NEEDS_OWNER"
        case "pr" if args.pr_action == "mark-merged":
            return "MERGE_NEEDS_OWNER"
        case "reconcile" if args.apply:
            return "RECONCILE_NEEDS_OWNER"
        # it starts clients unattended: the owner alone decides when, `--dry-run` shows what
        case "run" if not args.dry_run:
            return "RUN_NEEDS_OWNER"
        case _:
            return ""


def _execute(args: argparse.Namespace) -> Any:
    repo = _repo(args)
    if (code := _owner_only(args)) and not _interactive_terminal():
        raise core.BifrostError(owner.terminal_refusal(code), code=code)
    con = core.open_db(args.db or os.environ.get("BIFROST_DB") or core.state_path(repo))
    try:
        match args.command:
            case "status" | "pending" | "agents" | "watch":
                return _read_commands(con, args)
            case "guard":
                guard.verify(con, Path.cwd(), config_module.load(repo))
                return None
            case "wait":
                cfg = config_module.load(repo) if args.ready else None
                return _wait(con, args, cfg, config_module.load_or_default(repo))
            case "plan" | "remember" | "forget" | "prime":
                return (_plan_command if args.command == "plan" else _memory_command)(
                    con, repo, args
                )
            case (
                "grant-round"
                | "abandon"
                | "reconcile"
                | "mark-merged"
                | "reassign"
                | "stats"
                | "merge"
                | "pr"
                | "state"
                | "run"
                | "gc"
                | "requests"
                | "plan-review"
            ):
                return _extras(con, repo, args)
            case "seed" | "export":
                return _data_command(con, repo, args)
            case "claim" | "submit":
                return _review_command(con, repo, args)
            case _:
                raise core.BifrostError(f"unknown command: {args.command}")
    finally:
        con.close()


_MARK = {"connected": "ok ", "already_connected": "ok ", "simulated": "-> ", "removed": "ok "}


def _repo_or_git(args: argparse.Namespace) -> Path:
    return _repo(args)


def _clients(args: argparse.Namespace) -> list[str]:
    return args.client or connect.detect()


def _print_results(results: list[connect.Result]) -> int:
    text = {
        "connected": "connected", "already_connected": "already connected",
        "simulated": "simulated", "removed": "removed", "not_registered": "was not registered",
        "missing": "not installed", "failed": "FAILED",
    }  # fmt: skip
    for r in results:
        mark = _MARK.get(r.action, "-- " if r.action != "failed" else "XX ")
        print(f"{mark}{r.client:7} {text[r.action]}  {r.detail}".rstrip())
        for cmd in r.commands:
            print(f"      {cmd}")
    return 1 if any(r.action == "failed" for r in results) else 0


def _manage(args: argparse.Namespace) -> int:
    """connect, disconnect and doctor: they talk to the clients, not to the database."""
    repo = _repo_or_git(args)
    if args.command == "disconnect":
        return _print_results(connect.disconnect(repo, _clients(args)))
    if args.command == "connect":
        clients = _clients(args)
        if not clients:
            raise core.BifrostError("no MCP client found (claude, agy, gemini, codex)")
        try:
            results = connect.connect(
                repo, clients, agent=args.agent, simulate=args.dry_run, force=args.force
            )
        except ValueError as e:
            raise core.BifrostError(str(e)) from e
        return _print_results(results)
    db = Path(args.db or os.environ.get("BIFROST_DB") or core.state_path(repo))
    if args.repair and db.exists():
        con = core.open_db(db)
        try:
            for phase_id, ids in core.repair_open_reviews(con).items():
                print(f"repaired {phase_id}: reviews {ids} marked SUPERSEDED")
        finally:
            con.close()
    checks = connect.diagnose(repo, db_path=db)
    checks += _verify_sync(repo, db)
    checks += _verify_brain()
    checks += _check_config_keys(repo)
    checks += _check_legacy(repo)
    if args.probe:
        checks.append(connect.probe_server(repo, db=db))
    for v in checks:
        mark = "!!" if v.ok and v.warning else "ok" if v.ok else "XX"
        print(f"{mark}  {v.name:22} {v.detail}")
        if not v.ok and v.hint:
            print(f"      -> {v.hint}")
    return 0 if all(v.ok for v in checks) else 1


def _sync_destination(
    repo: Path, cfg: Config
) -> tuple[config_module.SyncCfg, sync.Destination]:
    if cfg.sync is None:
        raise core.BifrostError(
            "no [sync] table in .bifrost/config.toml (add `[sync]` with a `destination`)",
            code="SYNC_NOT_CONFIGURED",
        )
    return cfg.sync, sync.open_destination(cfg.sync, sync.repo_key(repo, cfg.sync))


def _db_of(args: argparse.Namespace, repo: Path) -> Path:
    return Path(args.db or os.environ.get("BIFROST_DB") or core.state_path(repo))


def _synchronize(args: argparse.Namespace) -> Any:
    """`sync status|push|pull`: no `core.open_db` here: `pull` replaces the database file."""
    repo = _repo(args)
    cfg, destination = _sync_destination(repo, config_module.load(repo))
    db = _db_of(args, repo)
    match args.action:
        case "status":
            return sync.status(db, destination)
        case "push":
            return sync.push(db, destination, keep=cfg.keep, force=args.force)
        case _:
            return sync.pull(db, destination, force=args.force)


def _verify_sync(repo: Path, db: Path) -> list[connect.Check]:
    """Doctor's `sync` check: only when `[sync]` is configured; never raises."""
    try:
        cfg = config_module.load(repo)
        if cfg.sync is None:
            return []
        sync_cfg, destination = _sync_destination(repo, cfg)
        if not db.is_file():
            return [connect.Check("sync", True, "no local database yet", "bifrost sync pull",
                                         warning=True)]  # fmt: skip
        return [sync.verify(db, destination, sync_cfg)]
    except core.BifrostError as e:
        return [connect.Check("sync", False, str(e)[:200])]


def _verify_brain() -> list[connect.Check]:
    """Doctor's `brain` checks: only when `[brain]` is configured; see `brain_cli.verify`."""
    return brain_cli.verify()


def _start(args: argparse.Namespace) -> int:
    """init: only writes inside the target repository (`--repo`, default the current directory)."""
    result = init_module.start(
        Path(args.repo or os.environ.get("BIFROST_REPO") or ".").resolve(), force=args.force
    )
    for warning in result.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    status_text = "created" if result.config_created else "already exists (use --force to redo it)"
    print(f"{status_text}: {config_module.FILE}")
    if result.gitignore_changed:
        print(f".gitignore: added {init_module.IGNORED_LINE}")
    print(
        "\nNext steps:\n"
        "  1. bifrost connect                  # registers bifrost in the installed MCP clients\n"
        "  2. bifrost plan sync <units-dir> --plan <plan.md> --base-branch <integration>\n"
        "                                    # builds the queue from the ut-*.md units\n"
        "  3. bifrost doctor                   # checks the installation and the registrations"
    )
    return 0


def _new(args: argparse.Namespace) -> int:
    """new: `init`, the task's unit, the commit and the first `plan sync`, in the repository of
    `--repo` (default: the current directory)."""
    created = newproject.create(
        Path(args.repo or os.environ.get("BIFROST_REPO") or "."),
        title=args.title,
        task=args.task,
        base_branch=args.base_branch,
        touches=tuple(args.touches or (newproject.EVERYTHING,)),
        commit=not args.no_commit,
    )
    for warning in created.warnings:
        print(f"warning: {warning}", file=sys.stderr)
    _print(created.as_json())
    return 0


def _migrate(args: argparse.Namespace) -> int:
    """migrate: no `core.open_db` here, because opening would create the new, empty database."""
    repo = _repo(args)
    steps = migrate.migrate(repo, simulate=args.dry_run)
    mark = {
        "migrated": "ok ",
        "simulated": "-> ",
        "nothing": "-- ",
        "warning": "!! ",
        "failed": "XX ",
    }
    text = {"migrated": "migrated", "simulated": "would migrate", "nothing": "nothing to do",
             "warning": "WARNING", "failed": "FAILED"}  # fmt: skip
    for p in steps:
        print(f"{mark[p.action]}{p.name:22} {text[p.action]}  {p.detail}".rstrip())
    return 1 if any(p.action == "failed" for p in steps) else 0


def _check_config_keys(repo: Path) -> list[connect.Check]:
    """Doctor's warning (never a failure) for config keys still in the old spelling."""
    legacy = config_module.legacy_keys(repo)
    if not legacy:
        return []
    detail = "old keys still read: " + ", ".join(f"{old} -> {new}" for old, new in legacy)
    return [
        connect.Check(
            "config keys", True, detail[:300], "rename them in .bifrost/config.toml", warning=True
        )
    ]


def _check_legacy(repo: Path) -> list[connect.Check]:
    """Doctor's check for what is still under the tool's old names; silent when there is none."""
    leftovers = migrate.pending(repo)
    if not leftovers:
        return []
    return [
        connect.Check(
            "old names",
            False,
            f"not migrated: {', '.join(leftovers)}"[:200],
            "bifrost migrate",
        )
    ]


def _install_hook(args: argparse.Namespace) -> int:
    repo = Path(args.repo or os.environ.get("BIFROST_REPO") or ".").resolve()
    hook, changed = guard.install_hook(repo)
    print(f"{'installed' if changed else 'already installed'}: {hook}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """The command line. English names first; each Portuguese flag (and `liberar-rodada`) is still
    accepted as an alias."""
    p = argparse.ArgumentParser(prog="bifrost", description=__doc__)
    p.add_argument("--repo", help="target repository (or BIFROST_REPO)")
    p.add_argument("--db", help="SQLite database (or BIFROST_DB)")
    sub = p.add_subparsers(dest="command", required=True)
    ini = sub.add_parser(
        "init", help="prepares the repository: .bifrost/config.toml and .gitignore"
    )
    ini.add_argument("--force", action="store_true", help="redoes the existing config.toml")
    new = sub.add_parser(
        "new",
        help="a project from a task: init, a unit with the task, a commit and plan sync, at once",
    )
    new.add_argument("title", help="short title of the task")
    new.add_argument("--task", required=True, help="what must be done (the unit's text)")
    new.add_argument(
        "--base-branch", default="", help="integration branch (default: the current branch)"
    )
    new.add_argument(
        "--touches",
        action="append",
        help="file pattern the task may change, repeatable (default: the whole repository)",
    )
    new.add_argument("--no-commit", action="store_true", help="leave the new files uncommitted")
    migrate_cmd = sub.add_parser(
        "migrate", help="carries the repository over from the tool's old names (ponte, Portuguese)"
    )
    migrate_cmd.add_argument(
        "--dry-run", action="store_true", help="only shows what would be migrated"
    )
    sub.add_parser("guard", help="pre-commit: refuses a staged file outside the phase's `touches`")
    sub.add_parser("install-hook", help="writes .git/hooks/pre-commit calling `bifrost guard`")
    reconcile_cmd = sub.add_parser(
        "reconcile", help="phases already merged in git: reports them; --apply records them"
    )
    reconcile_cmd.add_argument(
        "--apply", action="store_true", help="records them, after your answer at a terminal"
    )
    reconcile_cmd.add_argument(
        "--no-fetch", action="store_true", help="reads the local refs as they are"
    )
    run_cmd = sub.add_parser(
        "run", help="starts the configured clients over the queue (docs/factory-runner.md)"
    )
    only = run_cmd.add_mutually_exclusive_group()
    only.add_argument("--dry-run", action="store_true", help="shows what would start")
    only.add_argument("--reset", metavar="PHASE", help="forgets the failed attempts of a phase")
    only.add_argument(
        "--phase", metavar="PHASE", help="manually run one ready phase (bypasses max_agents)"
    )
    sub.add_parser("status", help="phases and derived status")
    sub.add_parser("pending", help="reviews waiting for a reviewer")
    sub.add_parser("agents", help="agents connected right now")
    plan_cmd = sub.add_parser(
        "plan",
        help="the plan as the source of the queue (units with front matter; default units_glob)",
    )
    plan_cmd.add_argument(
        "action",
        choices=("sync", "show", "index", "assign"),
        help="sync: units -> queue and state -> plan; assign: stamp default implementers/reviewers "
        "into unit frontmatter; index: index of all the specs",
    )
    plan_cmd.add_argument("dir", help="units directory (`units_glob`); for `index`, the specs root")
    plan_cmd.add_argument(
        "--dry-run", action="store_true", help="with `assign`: preview without editing files"
    )
    plan_cmd.add_argument(
        "--force",
        action="store_true",
        help="with `assign`: overwrite existing implementers/reviewers",
    )
    plan_cmd.add_argument(
        "--specs",
        action="append",
        help="specs folder (`specs_glob`), repeatable: they override the unit",
    )
    plan_cmd.add_argument(
        "--prune", action="store_true",
        help="`sync` only: deletes the phases that left the plan (no merge, review or claim)",
    )  # fmt: skip
    plan_cmd.add_argument("--out", help="`index` only: file to write the index to")
    plan_cmd.add_argument("--plan", help="plan file with the queue markers (writes the table)")
    plan_cmd.add_argument("--base-branch", default="main", help="integration branch of the phases")
    sp = sub.add_parser("specs", help="checks units and specs (fields, graph, project rules)")
    sp_sub = sp.add_subparsers(dest="specs_action", required=True)
    check_cmd = sp_sub.add_parser("check", help="lists the problems; exit 1 if there is an error")
    check_cmd.add_argument("dir", nargs="?", default=".", help="directory of the units (ut-*.md)")
    check_cmd.add_argument("--specs", action="append", help="specs folder (SPEC-*.md), repeatable")
    check_cmd.add_argument("--json", action="store_true", help="prints the result as JSON")
    docs_cmd = sub.add_parser(
        "docs", help="checks plans, units, specs, decisions and runbooks (front matter, links)"
    )
    docs_sub = docs_cmd.add_subparsers(dest="docs_action", required=True)
    docs_check_cmd = docs_sub.add_parser(
        "check", help="lists the findings; exit 1 on an error (read-only)"
    )
    docs_check_cmd.add_argument(
        "paths", nargs="*", help="files or folders; default: the [docs] globs"
    )
    docs_check_cmd.add_argument("--strict", action="store_true", help="warnings also fail (exit 1)")
    docs_check_cmd.add_argument("--json", action="store_true", help="prints the result as JSON")
    grant_cmd = sub.add_parser(
        "grant-round",
        aliases=["liberar-rodada"],
        help="allows more returns on a phase that hit the limit",
    )
    grant_cmd.add_argument("phase")
    grant_cmd.add_argument("--n", type=int, default=1)
    abandon_cmd = sub.add_parser(
        "abandon", help="takes a phase out of the plan for good (DROPPED): no review, no merge"
    )
    abandon_cmd.add_argument("phase")
    abandon_cmd.add_argument("--reason", required=True, help="why the phase leaves the plan")
    mark_cmd = sub.add_parser(
        "mark-merged",
        help="records a phase whose work reached the base outside the flow (MERGED)",
    )
    mark_cmd.add_argument("phase")
    mark_cmd.add_argument("--sha", required=True, help="commit on the phase's base branch")
    mark_cmd.add_argument(
        "--no-fetch", action="store_true", help="verify against the local refs, without fetching"
    )
    reassign_cmd = sub.add_parser(
        "reassign", help="hands a phase's claim to another agent (keeps branch, worktree, commits)"
    )
    reassign_cmd.add_argument("phase")
    reassign_cmd.add_argument("agent", help="agent that takes the phase (e.g. claude-5)")
    sub.add_parser("stats", help="numbers per agent and per plan: returns, findings, flow times")
    merge_cmd = sub.add_parser(
        "merge",
        help="merges the APPROVED phase (native; `integration_script`/--script = legacy script)",
    )
    merge_cmd.add_argument("phase", nargs="?")
    merge_cmd.add_argument(
        "--queue", action="store_true",
        help="every APPROVED phase, parents first, after one confirmation; stops at a failure",
    )  # fmt: skip
    merge_cmd.add_argument(
        "--batch", action="store_true",
        help="with --queue: merge them together, run [merge].checks once on the combined result "
        "and push once; the phase that breaks it is found by bisection and returned to its author",
    )  # fmt: skip
    merge_cmd.add_argument(
        "--script",
        help="LEGACY integration script (replaces the native merge; also `integration_script`)",
    )
    merge_cmd.add_argument("--message", "--mensagem", dest="message")
    merge_cmd.add_argument(
        "--user-ok", action="store_true", help="owner's go-ahead for a critical phase"
    )
    gc_cmd = sub.add_parser(
        "gc", help="removes the worktrees (and merged branches) of MERGED and DROPPED phases"
    )
    gc_cmd.add_argument("--dry-run", action="store_true", help="only lists what would go")
    requests_cmd = sub.add_parser(
        "requests", help="what agents asked of the owner: proposed phases and wider scopes"
    )
    requests_cmd.add_argument(
        "action", nargs="?", default="list", choices=("list", "grant", "decline", "answer")
    )
    requests_cmd.add_argument("id", nargs="?", type=int)
    requests_cmd.add_argument("--answer", help="a note the agent reads with the answer")
    requests_cmd.add_argument("--all", action="store_true", help="list the answered ones too")
    plan_review_cmd = sub.add_parser(
        "plan-review", help="the plans agents sent before writing code: list, approve, return"
    )
    plan_review_cmd.add_argument(
        "action", nargs="?", default="list", choices=("list", "approve", "return")
    )
    plan_review_cmd.add_argument("id", nargs="?", type=int)
    plan_review_cmd.add_argument("--notes", help="what the plan must change (required to return)")
    pr_cmd = sub.add_parser(
        "pr",
        help="pull-request workflow for APPROVED phases (open, sync, mark-merged)",
    )
    pr_sub = pr_cmd.add_subparsers(dest="pr_action", required=True)
    pr_open = pr_sub.add_parser("open", help="pushes the APPROVED branch and opens a PR via gh")
    pr_open.add_argument("phase")
    pr_open.add_argument("--title", help="custom PR title")
    pr_open.add_argument("--body", help="custom PR body")
    pr_open.add_argument("--draft", action="store_true", help="open PR as draft")
    pr_open.add_argument(
        "--user-ok", action="store_true", help="owner's go-ahead for a critical phase"
    )
    pr_sub.add_parser("sync", help="checks open PRs via gh and marks merged ones as MERGED")
    pr_mark = pr_sub.add_parser(
        "mark-merged",
        help="manually marks a PR_OPEN/APPROVED phase as MERGED (supports squash/rebase merges)",
    )
    pr_mark.add_argument("phase")
    pr_mark.add_argument("--sha", help="merge commit SHA (defaults to the PR's approved head SHA)")
    state_cmd = sub.add_parser(
        "state", help="mirror of the state in .bifrost/state.jsonl (to resume on another PC)"
    )
    state_cmd.add_argument("action", choices=("export", "import"))
    state_cmd.add_argument("--file", "--arquivo", dest="file")
    sync_cmd = sub.add_parser(
        "sync", help="backup/sync of the state database (needs [sync] in the config)"
    )
    sync_cmd.add_argument("action", choices=("status", "push", "pull"))
    sync_cmd.add_argument(
        "--force", "--forcar", dest="force", action="store_true",
        help="ignore the divergence guard (single-writer rule)",
    )  # fmt: skip
    rm = sub.add_parser("remember", help="stores a durable project fact")
    rm.add_argument("text")
    rm.add_argument("--tag", help="groups the fact in `prime` (e.g. decision, preference)")
    forget_cmd = sub.add_parser("forget", help="deletes a fact (the id shows in `prime`)")
    forget_cmd.add_argument("id")
    sub.add_parser("prime", help="prints the memory and the queue state to open a session")
    connect_cmd = sub.add_parser("connect", help="registers bifrost in the installed MCP clients")
    connect_cmd.add_argument(
        "--client", action="append", choices=connect.CLIENTS, help="repeatable"
    )
    connect_cmd.add_argument(
        "--agent", help="agent id (only with a single --client; default per client)"
    )
    connect_cmd.add_argument(
        "--dry-run", action="store_true", help="shows the commands without running them"
    )
    connect_cmd.add_argument(
        "--force",
        action="store_true",
        help="redoes the registration even if it is already identical",
    )
    disconnect_cmd = sub.add_parser(
        "disconnect", help="removes bifrost's registration from the clients"
    )
    disconnect_cmd.add_argument(
        "--client", action="append", choices=connect.CLIENTS, help="repeatable"
    )
    brain_cli.register(sub)
    doctor_cmd = sub.add_parser("doctor", help="diagnoses the installation and the registrations")
    doctor_cmd.add_argument(
        "--repair",
        "--reparar",
        dest="repair",
        action="store_true",
        help="phases with more than 1 open review: marks the older ones SUPERSEDED (keeps history)",
    )
    doctor_cmd.add_argument(
        "--probe",
        "--sondar",
        dest="probe",
        action="store_true",
        help="starts the server and does the MCP handshake",
    )
    wait_cmd = sub.add_parser(
        "wait",
        help="waits for a pending review and/or a verdict in the inbox; exit 0 found, 2 timed out",
    )
    wait_cmd.add_argument(
        "--reviews", nargs="?", const=True, default=False, metavar="AGENT",
        help="waits for a pending review needing a reviewer; with AGENT (or --inbox/--ready), "
        "only one that agent may claim (`owner`: the ones a person reviews)",
    )  # fmt: skip
    wait_cmd.add_argument(
        "--inbox", metavar="AGENT", help="waits for a verdict in that agent's inbox"
    )
    wait_cmd.add_argument(
        "--ready", metavar="AGENT", help="waits for new work in that agent's queue"
    )
    wait_cmd.add_argument("--timeout", type=float, default=0, help="seconds (0 = no limit)")
    wait_cmd.add_argument(
        "--interval", "--intervalo", dest="interval", type=float, default=2.0,
        help="seconds between polls",
    )  # fmt: skip
    w = sub.add_parser("watch", help="follows events (connections, reviews); Ctrl+C exits")
    w.add_argument("--notify", action="store_true", help="notifies through notify-send")
    w.add_argument(
        "--since", "--desde", dest="since", type=int,
        help="id of the last event already seen (default: only the new ones)",
    )  # fmt: skip
    w.add_argument(
        "--interval", "--intervalo", dest="interval", type=float, default=2.0,
        help="seconds between polls",
    )  # fmt: skip
    w.add_argument(
        "--once", "--uma-vez", dest="once", action="store_true",
        help="prints what there is and exits (for tests)",
    )  # fmt: skip
    s = sub.add_parser(
        "seed", help="registers the phases of a JSON and verifies the already merged ones"
    )
    s.add_argument("file")
    s.add_argument(
        "--no-fetch", "--sem-fetch", dest="no_fetch", action="store_true",
        help="do not fetch origin before verifying",
    )  # fmt: skip
    e = sub.add_parser("export", help="graph as JSONL")
    e.add_argument("--out")
    c = sub.add_parser("claim", help="claims a review")
    c.add_argument("review", type=int)
    c.add_argument("--agent", required=True)
    v = sub.add_parser("submit", help="verdict (use --user-ok for a critical phase)")
    v.add_argument("review", type=int)
    v.add_argument("--agent", required=True)
    v.add_argument("--verdict", required=True)
    v.add_argument("--notes", default="")
    v.add_argument("--findings", help="JSON: list of {file, line, problem, expected}")
    v.add_argument(
        "--user-ok",
        action="store_true",
        help="the user authorizes the critical merge (asks for confirmation)",
    )
    v.add_argument("--no-fetch", "--sem-fetch", dest="no_fetch", action="store_true")
    t = sub.add_parser("tui", help="opens the terminal UI (needs the `tui` extra)")
    t.add_argument("--theme", choices=tui_themes.THEME_NAMES, help="nordic (default) or neutral")
    t.add_argument("--project", metavar="NAME", help="preselects this project")
    return p


def _textual_installed() -> bool:
    return importlib.util.find_spec("textual") is not None


def _known_project(name: str) -> bool:
    return any(name in (project.id, project.name) for project in overview.discover())


def _launch_tui(
    *, appearance: tui_themes.Appearance, project: str | None, poll_interval: float
) -> None:
    from bifrost.tui.app import run_tui  # lazy: Textual comes with the `tui` extra only

    run_tui(appearance=appearance, project=project, poll_interval=poll_interval)


def _tui(args: argparse.Namespace) -> int:
    if not _textual_installed():
        print("bifrost tui needs the tui extra; install with: uv sync --extra tui", file=sys.stderr)
        return 1
    if not _interactive_terminal():
        print(
            "bifrost tui needs an interactive terminal (stdin and stdout must be a TTY)",
            file=sys.stderr,
        )
        return 1
    config = tui_themes.default_config_path()
    appearance = tui_themes.resolve_appearance(
        flag=args.theme,
        env=os.environ,
        config_theme=tui_themes.read_config_theme(config),
        colors=tui_themes.read_colors(config),
    )
    poll_interval = tui_themes.read_poll_interval(config)
    if args.project is not None and not _known_project(args.project):
        raise core.BifrostError(f"unknown project: {args.project}", code="PROJECT_UNKNOWN")
    # the merge runs in a thread: its checks are stopped and its clean-up gets time to end
    signals.stop_commands_first(merge.wait_idle)
    _launch_tui(appearance=appearance, project=args.project, poll_interval=poll_interval)
    return 0


# Commands that never open the state database.
_NO_DB = {
    "install-hook": _install_hook,
    "init": _start,
    "new": _new,
    "migrate": _migrate,
    "specs": _specs,
    "docs": _docs,
    "brain": brain_cli.run,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "liberar-rodada":  # the old name of `grant-round`
        args.command = "grant-round"
    try:
        if args.command in _NO_DB:
            return _NO_DB[args.command](args)
        if args.command == "sync":
            _print(_synchronize(args))
            return 0
        if args.command in ("connect", "disconnect", "doctor"):
            return _manage(args)
        if args.command == "tui":
            return _tui(args)
        result = _execute(args)
    except _TimedOut:
        print("bifrost: timed out with nothing new", file=sys.stderr)
        return 2
    except core.BifrostError as e:
        print(f"bifrost: {e}", file=sys.stderr)
        return 1
    if result is not None:
        _print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
