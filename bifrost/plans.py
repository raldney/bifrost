# pyright: reportPrivateUsage=false
"""The plan an agent writes before the code, when the phase asks for one.

A wrong approach found in a code review costs the whole round; found in a paragraph, it costs a
minute. With `plan_review = true` (in the config, for every phase, or in one unit) the agent that
started a phase sends how it means to do it (`submit_plan`) and `request_review` is refused until
that plan is approved.

Who approves is `plan_reviewer`: `"agent"` (any agent but the author and whoever holds the phase
now, under the same family rule as code reviews) or `"owner"` (only `bifrost plan-review`). There
is no claim: the first verdict on a pending plan is the one that counts. The plan belongs to the
phase, so an agent that takes the phase over inherits it.
"""

import sqlite3
from typing import Any

from bifrost import core
from bifrost.config import Config
from bifrost.errors import BifrostError

VERDICTS = ("approved", "changes_requested")
SUPERSEDED = "superseded"  # a pending plan its author replaced before any verdict


def _row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "plan": r["id"], "phase": r["phase_id"], "agent": r["agent"], "status": r["status"],
        "text": r["text"], "reviewer": r["reviewer"], "notes": r["notes"] or "",
    }  # fmt: skip


def required(con: sqlite3.Connection, phase_id: str, config: Config | None = None) -> bool:
    return bool(core._phase(con, phase_id)["plan_review"] or core._cfg(config).plan_review)


def submit(
    con: sqlite3.Connection, agent: str, phase_id: str, text: str, now: float | None = None
) -> dict[str, Any]:
    """Sends the plan of a phase the agent holds. Sent again while nobody decided, it replaces
    the pending one under a new number (the old one is `superseded` and takes no verdict). A plan
    already approved is final: the code review is where the rest is discussed."""
    now = core._now(now)
    if not text.strip():
        raise BifrostError("the plan is empty: say what you will change and how", code="PLAN_EMPTY")
    with core.transaction(con):
        f = core._phase(con, phase_id)
        if f["claimed_by"] != agent:
            raise BifrostError(
                f"phase '{phase_id}' is reserved for {f['claimed_by']}, not for {agent}",
                code="PHASE_RESERVED_BY_OTHER_AGENT",
            )
        last = con.execute(
            "SELECT * FROM plans WHERE phase_id=? ORDER BY id DESC LIMIT 1", (phase_id,)
        ).fetchone()
        if last is not None and last["status"] == "approved":
            raise BifrostError(
                f"the plan of '{phase_id}' is already approved (plan {last['id']})",
                code="PLAN_ALREADY_APPROVED",
            )
        if last is not None and last["status"] == "pending":
            # a new text is a new plan: a verdict aimed at the one that was read cannot land on it
            con.execute(
                "UPDATE plans SET status=?, decided_at=? WHERE id=?", (SUPERSEDED, now, last["id"])
            )
        plan_id = int(
            con.execute(
                "INSERT INTO plans (phase_id, agent, text, created_at) VALUES (?,?,?,?)",
                (phase_id, agent, text.strip(), now),
            ).lastrowid
            or 0
        )
        core._renew(con, agent, now)
        core._event(con, "plan_submitted", agent, phase_id, now, plan=plan_id)
    return {"plan": plan_id, "phase": phase_id, "status": "pending"}


def listing(
    con: sqlite3.Connection, agent: str | None = None, *, config: Config | None = None
) -> dict[str, Any]:
    """For an agent: `mine` (the newest plan of each phase it holds, with the verdict) and
    `to_review` (pending plans of others it may decide; empty when the owner decides). With no
    agent (the owner): every pending plan in `to_review`."""
    newest = con.execute(
        "SELECT * FROM plans WHERE id IN (SELECT MAX(id) FROM plans GROUP BY phase_id) ORDER BY id"
    ).fetchall()
    pending = [r for r in newest if r["status"] == "pending"]
    if agent is None:
        return {"to_review": [_row(r) for r in pending]}
    cfg = core._cfg(config)
    holders = core.plan_holders(con)
    # the plan belongs to the phase: whoever holds it now reads it, the one who lost it does not
    mine = [_row(r) for r in newest if (holders.get(r["phase_id"]) or r["agent"]) == agent]
    others = core.reviewable_plans(con, agent, cfg)
    return {"mine": mine, "to_review": [_row(r) for r in others]}


def _refusal(
    reviewer: str, r: sqlite3.Row, holder: str | None, cfg: Config
) -> tuple[str, str] | None:
    """(code, message) when `reviewer` may not decide the plan `r` of a phase `holder` has now."""
    if reviewer in (r["agent"], holder):
        return "REVIEWER_IS_AUTHOR", "the reviewer cannot be the plan's author or hold its phase"
    family = core.agent_family(reviewer)
    for other in dict.fromkeys(a for a in (r["agent"], holder) if a):
        if cfg.review_other_family and family is not None and family == core.agent_family(other):
            return (
                "REVIEWER_SAME_FAMILY",
                f"{reviewer} and {other} (the plan's author or the phase's holder) are both "
                f"'{family}': this repository asks for a reviewer of another agent family "
                "(review_other_family)",
            )
    return None


def decide(
    con: sqlite3.Connection,
    reviewer: str,
    plan_id: int,
    verdict: str,
    *,
    notes: str = "",
    owner: bool = False,
    config: Config | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The verdict on a pending plan. `owner=True` is the terminal (`bifrost plan-review`): it
    skips the rules between agents and is the only way in when `plan_reviewer = "owner"`."""
    now = core._now(now)
    cfg = core._cfg(config)
    if verdict not in VERDICTS:
        raise BifrostError(
            f"invalid verdict '{verdict}'; use {list(VERDICTS)}", code="VERDICT_INVALID"
        )
    if verdict == "changes_requested" and not notes.strip():
        raise BifrostError(
            "changes_requested requires `notes`: what the plan must change", code="NOTES_REQUIRED"
        )
    with core.transaction(con):
        r = con.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
        if r is None:
            raise BifrostError(f"plan {plan_id} does not exist", code="PLAN_NOT_FOUND")
        if r["status"] != "pending":
            raise BifrostError(f"plan {plan_id} was already {r['status']}", code="PLAN_DECIDED")
        if not owner:
            if cfg.plan_reviewer == "owner":
                raise BifrostError(
                    "plans are approved by the owner in this repository (plan_reviewer = "
                    '"owner"): `bifrost plan-review approve`',
                    code="PLAN_OWNER_ONLY",
                )
            holder = core._phase(con, r["phase_id"])["claimed_by"]
            if (refusal := _refusal(reviewer, r, holder, cfg)) is not None:
                raise BifrostError(refusal[1], code=refusal[0])
        con.execute(
            "UPDATE plans SET status=?, reviewer=?, notes=?, decided_at=? WHERE id=?",
            (verdict, reviewer, notes.strip(), now, plan_id),
        )
        core._event(
            con, "plan_decided", reviewer, r["phase_id"], now, plan=plan_id, verdict=verdict
        )
    return {"plan": plan_id, "phase": r["phase_id"], "verdict": verdict}
