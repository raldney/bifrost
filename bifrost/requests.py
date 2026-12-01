# pyright: reportPrivateUsage=false
"""What an agent asks of the owner instead of working around a rule.

Three kinds, all stored in `state.db` and answered by the owner from the CLI
(`bifrost requests`):

- `phase`: work the agent found that is outside its phase (a bug next door, a missing step). It
  had nowhere to put it: fixing it breaks the scope, and a private note is lost. A granted
  proposal comes back with a unit skeleton for the owner to save; the plan stays the source.
- `scope`: files outside the phase's `touches` that the phase turned out to need. Granting adds
  them to the phase at once, so the guard and the review accept them.
- `question`: a decision only the owner can make, asked instead of guessed. While it is open the
  phase shows `needs_answer` in `bifrost status` and does not count as stalled.
"""

import json
import sqlite3
from typing import Any

from bifrost import core
from bifrost.config import Config
from bifrost.errors import BifrostError

KINDS = ("phase", "scope", "question")


def _row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "request": r["id"], "kind": r["kind"], "agent": r["agent"], "phase": r["phase_id"],
        "status": r["status"], "answer": r["answer"] or "", **json.loads(r["payload"]),
    }  # fmt: skip


def _open(
    con: sqlite3.Connection,
    kind: str,
    agent: str,
    phase_id: str | None,
    payload: dict[str, Any],
    now: float,
) -> int:
    request_id = con.execute(
        "INSERT INTO requests (kind, agent, phase_id, payload, created_at) VALUES (?,?,?,?,?)",
        (kind, agent, phase_id, json.dumps(payload, ensure_ascii=False), now),
    ).lastrowid
    core._event(con, f"{kind}_requested", agent, phase_id, now, request=request_id)
    return int(request_id or 0)


def propose_phase(
    con: sqlite3.Connection,
    agent: str,
    title: str,
    reason: str,
    *,
    touches: list[str] | None = None,
    found_in: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Records work found outside the agent's phase, for the owner to turn into a unit."""
    if not title.strip() or not reason.strip():
        raise BifrostError("title and reason are required", code="REQUEST_DATA_REQUIRED")
    with core.transaction(con):
        if found_in is not None:
            core._phase(con, found_in)
        payload = {"title": title.strip(), "reason": reason.strip(), "touches": touches or []}
        request_id = _open(con, "phase", agent, found_in, payload, core._now(now))
    return {"request": request_id, "status": "open"}


def request_scope(
    con: sqlite3.Connection,
    agent: str,
    phase_id: str,
    files: list[str],
    reason: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Asks for `files` (paths or globs) to join the phase's `touches`. Only the agent holding
    the phase may ask."""
    files = [a.strip() for a in files if a.strip()]
    if not files or not reason.strip():
        raise BifrostError("files and reason are required", code="REQUEST_DATA_REQUIRED")
    with core.transaction(con):
        f = core._phase(con, phase_id)
        if f["claimed_by"] != agent:
            raise BifrostError(
                f"phase '{phase_id}' is reserved for {f['claimed_by']}, not for {agent}",
                code="PHASE_RESERVED_BY_OTHER_AGENT",
            )
        payload = {"files": files, "reason": reason.strip()}
        request_id = _open(con, "scope", agent, phase_id, payload, core._now(now))
    return {"request": request_id, "status": "open"}


def ask_owner(
    con: sqlite3.Connection, agent: str, phase_id: str, question: str, now: float | None = None
) -> dict[str, Any]:
    """Asks the owner something about a phase the agent holds. The answer comes back in
    `my_requests`."""
    if not question.strip():
        raise BifrostError("the question is empty", code="REQUEST_DATA_REQUIRED")
    with core.transaction(con):
        f = core._phase(con, phase_id)
        if f["claimed_by"] != agent:
            raise BifrostError(
                f"phase '{phase_id}' is reserved for {f['claimed_by']}, not for {agent}",
                code="PHASE_RESERVED_BY_OTHER_AGENT",
            )
        payload = {"question": question.strip()}
        request_id = _open(con, "question", agent, phase_id, payload, core._now(now))
    return {"request": request_id, "status": "open"}


def listing(
    con: sqlite3.Connection,
    *,
    agent: str | None = None,
    only_open: bool = False,
    config: Config | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Requests, oldest first: all of them, one agent's, or only those still waiting. An open
    `scope` request whose files an active phase already holds says so in `contested_with`: what
    the owner should know before granting it."""
    rows = con.execute("SELECT * FROM requests ORDER BY id").fetchall()
    output: list[dict[str, Any]] = []
    for r in rows:
        if (agent is not None and r["agent"] != agent) or (only_open and r["status"] != "open"):
            continue
        row = _row(r)
        if r["kind"] == "scope" and r["status"] == "open":
            held = core.contested_with(con, r["phase_id"], row["files"], now, config=config)
            if held:
                row["contested_with"] = held
        output.append(row)
    return output


def _unit_skeleton(payload: dict[str, Any], request_id: int) -> str:
    touches = ", ".join(json.dumps(t) for t in payload["touches"])
    return (
        f'+++\nid = "<plan>-<n>"\ntitle = {json.dumps(payload["title"], ensure_ascii=False)}\n'
        f"touches = [{touches}]\n+++\n\n# {payload['title']}\n\n{payload['reason']}\n\n"
        f"_Proposed by an agent (request {request_id})._\n"
    )


def decide(
    con: sqlite3.Connection,
    request_id: int,
    *,
    grant: bool,
    answer: str = "",
    answering: bool = False,
    config: Config | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The owner's answer. A granted `scope` request widens the phase's `touches` now (write the
    same paths in the unit, or the next `plan sync` takes them back); when an active phase
    already holds some of those files the grant still stands, since it is the owner's call, and
    the result names them in `contested_with` with a `warning`. A granted `phase` proposal
    returns a unit skeleton to save and sync. A `question` is neither granted nor declined: it
    is `answered` (`answering`), and the answer is required. Answering a `scope` or `phase`
    request is refused, so a reply never grants anything by accident."""
    now = core._now(now)
    with core.transaction(con):
        r = con.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
        if r is None:
            raise BifrostError(f"request {request_id} does not exist", code="REQUEST_NOT_FOUND")
        if r["status"] != "open":
            raise BifrostError(
                f"request {request_id} was already {r['status']}", code="REQUEST_DECIDED"
            )
        payload = json.loads(r["payload"])
        status = "granted" if grant else "declined"
        if answering != (r["kind"] == "question"):
            verbs = "`answer`" if r["kind"] == "question" else "`grant` or `decline`"
            raise BifrostError(
                f"request {request_id} is a {r['kind']} request: use {verbs}",
                code="REQUEST_KIND_MISMATCH",
            )
        if r["kind"] == "question":
            status = "answered"
            if not answer.strip():
                raise BifrostError(
                    f"request {request_id} is a question: answer it with --answer",
                    code="REQUEST_DATA_REQUIRED",
                )
        con.execute(
            "UPDATE requests SET status=?, answer=?, decided_at=? WHERE id=?",
            (status, answer.strip(), now, request_id),
        )
        result: dict[str, Any] = {"request": request_id, "kind": r["kind"], "status": status}
        if grant and r["kind"] == "scope":
            f = core._phase(con, r["phase_id"])
            touches = sorted({*json.loads(f["touches"]), *payload["files"]})
            held = core.contested_with(con, f["id"], payload["files"], now, config=config)
            con.execute("UPDATE phases SET touches=? WHERE id=?", (json.dumps(touches), f["id"]))
            result["touches"] = touches
            if held:
                result["contested_with"] = held
                result["warning"] = (
                    f"{f['id']} now shares files with {', '.join(held)}, which is running: the "
                    "two can edit the same file until one of them merges"
                )
        if grant and r["kind"] == "phase":
            result["unit"] = _unit_skeleton(payload, request_id)
        core._event(con, f"request_{status}", "owner", r["phase_id"], now, request=request_id)
    return result
