# pyright: reportPrivateUsage=false
"""What `bifrost run` would start next, in order, and why not the rest (F3).

`plan_runs` only reads: it works on a read-only connection, renews no claim and reaps no dead
session, so a claim of a process that died shows IN_PROGRESS until its lease ends or whoever runs
calls `core.reap_dead` first. The answer is one snapshot of the database: what it offers is checked
again by the server when the client acts.

The runner only continues its own work: a phase is its own when it is held by exactly
`factory-<phase>-impl`. That holds for pending reviews too, so the work of a person's session is
never handed to a configured client."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from bifrost import core
from bifrost.config import Config

_PLACEHOLDER = re.compile(r"\{(phase|review|worktree|agent)\}")
_CLOSED = ("MERGED", "DROPPED")
_RESUMABLE = ("CHANGES_REQUESTED", "ABANDONED")


@dataclass(frozen=True)
class Run:
    """One client process to start. `command` is the configured command it uses (`impl`, `fix` or
    `rev`) and `role` the boundary it runs under (`impl` or `rev`)."""

    phase: str
    command: str
    role: str
    agent: str
    review: str  # "" when the run answers no review
    worktree: str
    argv: tuple[str, ...]

    @property
    def values(self) -> dict[str, str]:
        """The placeholders' values, which the process also gets in its environment."""
        return {
            "phase": self.phase,
            "review": self.review,
            "worktree": self.worktree,
            "agent": self.agent,
        }


@dataclass(frozen=True)
class Skipped:
    phase: str
    reason: str


@dataclass(frozen=True)
class Plan:
    runs: tuple[Run, ...]
    skipped: tuple[Skipped, ...]


@dataclass(frozen=True)
class _Queue:
    """What every phase is classified against."""

    con: sqlite3.Connection
    board: core._Board
    now: float
    config: Config
    parked: Collection[str]


@dataclass(frozen=True)
class _Offer:
    """A phase that can run: `order` puts reviews first, then returned, abandoned and open."""

    order: tuple[int, int]
    command: str
    review: str = ""


def plan_runs(
    con: sqlite3.Connection,
    repo: Path,
    commands: Mapping[str, Sequence[str]],
    *,
    parked: Collection[str] = frozenset(),
    config: Config | None = None,
    now: float | None = None,
) -> Plan:
    """The runs that could start now, the first one first, and every other phase still to be
    merged with the reason it is left out. `commands` has the argument list of `impl`, `fix` and
    `rev`; `parked` are the phases the runner gave up on."""
    own_snapshot = not con.in_transaction
    if own_snapshot:
        con.execute("BEGIN")  # deferred: a consistent read that locks out no writer
    try:
        now = core._now(now)
        queue = _Queue(con, core._board(con, now), now, config or Config(), parked)
        offers: list[tuple[_Offer, sqlite3.Row]] = []
        skipped: list[Skipped] = []
        for f in queue.board.phases:
            if queue.board.status[f["id"]] in _CLOSED:
                continue
            found = _classify(queue, f)
            if isinstance(found, str):
                skipped.append(Skipped(f["id"], found))
            else:
                offers.append((found, f))
        offers.sort(key=lambda x: x[0].order)  # stable: ties keep the queue's order
        runs = tuple(_run(repo, commands, offer, f) for offer, f in offers)
        return Plan(runs, tuple(skipped))
    finally:
        if own_snapshot:
            con.execute("ROLLBACK")


def plan_for_phase(
    con: sqlite3.Connection,
    repo: Path,
    commands: Mapping[str, Sequence[str]],
    phase_id: str,
    *,
    config: Config | None = None,
    now: float | None = None,
    ignore_agent_limit: bool = True,
) -> Run:
    """Plan a manual `impl` run for one specific ready phase (`OPEN` or `ABANDONED`).
    With `ignore_agent_limit=True`, bypasses `max_agents` while still checking blockers and
    file/lane conflicts."""
    cfg = config or Config()
    ts = core._now(now)
    f = core._phase(con, phase_id)
    board = core._board(con, ts, cfg)
    status = board.status[phase_id]
    if status not in ("OPEN", "ABANDONED"):
        raise core.BifrostError(
            f"phase '{phase_id}' is {status}; only OPEN or ABANDONED can be started",
            code="PHASE_STATUS_INVALID",
        )
    reason = core._ineligible_reason(
        board, f, cfg.max_agents, cfg.shared_paths, ignore_agent_limit=ignore_agent_limit
    )
    if reason is not None:
        code = "AGENT_LIMIT" if reason.startswith("limit of ") else "PHASE_BLOCKED"
        raise core.BifrostError(f"phase '{phase_id}' is not unblocked: {reason}", code=code)
    return _run(repo, commands, _Offer((0, 0), "impl"), f)


def _classify(queue: _Queue, f: sqlite3.Row) -> _Offer | str:
    """The run the phase can take, or why it takes none."""
    if f["id"] in queue.parked:
        return f"parked: run `bifrost run --reset {f['id']}` to try it again"
    status = queue.board.status[f["id"]]
    if status == "IN_REVIEW":
        return _review_offer(queue, f)
    if status == "OPEN":
        return core._ineligible_reason(queue.board, f, queue.config.max_agents) or _Offer(
            (3, 0), "impl"
        )
    if status in _RESUMABLE:
        return _resume_offer(queue, f, status)
    return f"{status}, held by {f['claimed_by']}: left to the owner or to its holder"


def _review_offer(queue: _Queue, f: sqlite3.Row) -> _Offer | str:
    r = core._last_review(queue.con, f["id"])
    assert r is not None  # IN_REVIEW is derived from it
    if r["status"] != "PENDING" and (r["claim_until"] or 0) >= queue.now:
        return f"IN_REVIEW, being reviewed by {r['claimed_by']}"
    holder = f["claimed_by"] or r["implemented_by"]
    if holder != _implementer(f["id"]):
        return f"IN_REVIEW of {holder}, which is not {_implementer(f['id'])}"
    # authorship only: the runner sets the reviewer's family from its own config, and
    # `claim_review` checks `review_other_family` against it
    reviewer = f"factory-{f['id']}-rev"
    refusal = core._reviewer_refusal(queue.con, reviewer, f["id"], config=None)
    if refusal is not None:
        return f"{reviewer} cannot review it: {refusal}"
    return _Offer((0, r["id"]), "rev", str(r["id"]))


def _resume_offer(queue: _Queue, f: sqlite3.Row, status: str) -> _Offer | str:
    if f["claimed_by"] != _implementer(f["id"]):
        return f"{status}, held by {f['claimed_by']}, which is not {_implementer(f['id'])}"
    if _returns(queue.con, f["id"]) >= queue.config.max_rounds + f["extra_rounds"]:
        return (
            f"{status} at the return limit (RETURN_LIMIT_REACHED): "
            f"`bifrost grant-round {f['id']}` allows one more"
        )
    if status == "CHANGES_REQUESTED":
        r = core._last_review(queue.con, f["id"])
        assert r is not None  # the status is derived from it
        return _Offer((1, 0), "fix", str(r["id"]))
    return core._ineligible_reason(queue.board, f, queue.config.max_agents) or _Offer(
        (2, 0), "impl"
    )


def _returns(con: sqlite3.Connection, phase_id: str) -> int:
    """Rounds the author lost, counted as `request_review` counts them."""
    return con.execute(
        "SELECT COUNT(*) FROM reviews WHERE phase_id=? AND verdict='changes_requested'"
        " AND COALESCE(claimed_by, '')<>?",
        (phase_id, core.SYSTEM_REVIEWER),
    ).fetchone()[0]


def _implementer(phase_id: str) -> str:
    return f"factory-{phase_id}-impl"


def _run(repo: Path, commands: Mapping[str, Sequence[str]], offer: _Offer, f: sqlite3.Row) -> Run:
    role = "rev" if offer.command == "rev" else "impl"
    agent = f"factory-{f['id']}-{role}"
    # an OPEN phase has none yet, and one removed by hand is recreated from the repository
    tree = f["worktree"] if f["worktree"] and Path(f["worktree"]).is_dir() else str(repo)
    values = {"phase": f["id"], "review": offer.review, "worktree": tree, "agent": agent}
    argv = tuple(_PLACEHOLDER.sub(lambda m: values[m[1]], a) for a in commands[offer.command])
    return Run(f["id"], offer.command, role, agent, offer.review, tree, argv)
