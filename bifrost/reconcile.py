# pyright: reportPrivateUsage=false
"""Makes the queue agree with git: which phases are already merged into their base, and recording
those the owner confirms.

`report` writes nothing and works on a read-only connection. `apply` takes items of a report and
checks each one again, so a phase that changed since (claimed, reviewed, reverted) is left alone.
Only local refs are read: whoever calls decides whether to fetch first.

Limit, from `gitproof`: only a revert of the proving merge is seen. A phase merged through a side
branch stays proven after the outer merge is reverted on the base."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bifrost import core, gitproof
from bifrost.errors import BifrostError


@dataclass(frozen=True)
class Item:
    """One phase neither merged nor dropped, as the report saw it."""

    phase: str
    branch: str
    base: str
    status: str
    proof: gitproof.Proven | None
    reason: str  # why it cannot be recorded; "" when it can
    detail: str
    claim: tuple[Any, ...]  # holder, session, status and last review: must not change until apply
    ahead: bool = False  # the branch has commits the base lacks: show it before confirming

    @property
    def recordable(self) -> bool:
        return self.proof is not None and not self.reason


@dataclass
class Applied:
    recorded: list[str] = field(default_factory=list[str])
    skipped: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])


class _Histories:
    """One `git log` per base; a base that cannot be read affects only its own phases."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self._read: dict[str, tuple[str, gitproof.History | None, str, str]] = {}

    def get(self, base: str) -> tuple[str, gitproof.History | None, str, str]:
        """(ref, history, reason, detail)."""
        if base not in self._read:
            self._read[base] = self._load(base)
        return self._read[base]

    def _load(self, base: str) -> tuple[str, gitproof.History | None, str, str]:
        try:
            ref = core._base_ref(self.repo, base)
        except BifrostError as e:
            return "", None, "base_missing", str(e)
        try:
            return ref, gitproof.read_history(self.repo, ref), "", ""
        except (BifrostError, ValueError) as e:  # ValueError: a commit date git cannot print
            return ref, None, "history_unreadable", f"{ref}: {e}"


def _root_base(con: sqlite3.Connection, f: sqlite3.Row) -> str:
    """The base of the stack's root, for a row whose `base_branch` still holds its parent's
    branch (see `core.repair_stacked_bases`, which a read-only connection never ran)."""
    base, node, visited = str(f["base_branch"]), f, {f["id"]}
    while node["stacked_on"] and node["stacked_on"] not in visited:
        parent = con.execute("SELECT * FROM phases WHERE id=?", (node["stacked_on"],)).fetchone()
        if parent is None or base != parent["branch"]:
            break
        visited.add(parent["id"])
        base, node = str(parent["base_branch"]), parent
    return base


def _session_alive(con: sqlite3.Connection, f: sqlite3.Row) -> bool:
    """A session closed for silence still holds its phase while its process lives. A phase whose
    session is another agent's was taken over by an old server (`core._HOLDER`): any session of
    its holder counts."""
    row = con.execute("SELECT * FROM agents WHERE session=?", (f["claimed_session"],)).fetchone()
    if row is None or row["agent"] == f["claimed_by"]:
        return row is not None and not core._dead(row)
    rows = con.execute("SELECT * FROM agents WHERE agent=?", (f["claimed_by"],))
    return any(not core._dead(r) for r in rows)


def _ahead(repo: Path, base_ref: str, branch: str) -> bool:
    """Does the branch, here or on `origin`, have commits the base lacks? No branch, no commits."""
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        found = core._git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
        if found.returncode == 0:
            count = core._git(repo, "rev-list", "--count", f"{base_ref}..{ref}").stdout
            if int(count):
                return True
    return False


def _contains(repo: Path, commit: str, head: str) -> bool:
    return core._git(repo, "merge-base", "--is-ancestor", head, commit, check=False).returncode == 0


def _reviewed_head(con: sqlite3.Connection, phase_id: str) -> tuple[str, str]:
    """(head, verdict) of the last review that was not replaced; ("", "") when there is none."""
    r = con.execute(
        "SELECT head_sha, verdict FROM reviews WHERE phase_id=?"
        " AND COALESCE(verdict, '') <> 'superseded' ORDER BY id DESC LIMIT 1",
        (phase_id,),
    ).fetchone()
    return (str(r["head_sha"]), str(r["verdict"])) if r else ("", "")


def _judge(
    con: sqlite3.Connection, repo: Path, f: sqlite3.Row, histories: _Histories, now: float
) -> Item:
    phase_id, branch = str(f["id"]), str(f["branch"])
    base = _root_base(con, f)
    claim = core._claim_snapshot(con, phase_id, now)
    head, verdict = _reviewed_head(con, phase_id)
    approved = head if verdict == "approved" else None
    ref, history, reason, detail = histories.get(base)
    proof = None
    if history is not None:
        found = history.prove(branch, base, approved)
        if isinstance(found, gitproof.NotProven):
            reason, detail = found.reason, found.detail
        else:
            proof = found
    status = core.phase_status(con, phase_id, now)
    ahead = False
    if proof is not None:
        ahead = _ahead(repo, ref, branch)
        if f["pr_url"]:
            reason, detail = "has_pull_request", "`bifrost pr sync` records it"
        elif head and not _contains(repo, proof.sha, head):
            reason = "reviewed_head_not_merged"
            detail = f"the merge {proof.sha[:12]} lacks the reviewed head {head[:12]}"
        elif status == "IN_PROGRESS" and _session_alive(con, f):
            reason, detail = "session_alive", f"{f['claimed_by']} is working on it"
        elif status == "IN_PROGRESS" and ahead:
            reason, detail = "branch_ahead", f"{branch} has commits {ref} lacks"
        elif ahead:
            detail = f"{branch} has commits {ref} lacks: recording leaves them out"
    return Item(phase_id, branch, base, status, proof, reason, detail, claim, ahead)


def _open_rows(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute(
        "SELECT * FROM phases WHERE merged_sha IS NULL AND dropped_at IS NULL ORDER BY priority, id"
    ).fetchall()


def report(con: sqlite3.Connection, repo: Path, now: float | None = None) -> list[Item]:
    """Every phase neither merged nor dropped, with the proof that it is on its base or why it
    cannot be recorded. Writes nothing."""
    now = core._now(now)
    histories = _Histories(repo)
    return [_judge(con, repo, f, histories, now) for f in _open_rows(con)]


def _changed(seen: Item, fresh: Item) -> str:
    """Why `fresh` may not be recorded as `seen` was confirmed, or ""."""
    if fresh.claim != seen.claim:
        return "the claim, the status or the review changed since the report"
    if not fresh.recordable:
        return f"{fresh.reason}: {fresh.detail}"
    if seen.proof is None or fresh.proof is None or fresh.proof.sha != seen.proof.sha:
        return "the merge that proves it changed since the report"
    if fresh.ahead and not seen.ahead:
        return "the branch got commits the base lacks since the report"
    return ""


def _record(
    con: sqlite3.Connection, repo: Path, seen: Item, histories: _Histories, now: float
) -> str:
    """Records one confirmed phase in its own transaction; returns why not, or ""."""
    histories.get(seen.base)  # read git before taking the write lock
    with core.transaction(con):
        f = con.execute("SELECT * FROM phases WHERE id=?", (seen.phase,)).fetchone()
        if f is None or f["merged_sha"] or f["dropped_at"] is not None:
            return "no longer in the queue, already merged or dropped"
        fresh = _judge(con, repo, f, histories, now)
        if why := _changed(seen, fresh):
            return why
        assert fresh.proof is not None
        core.set_merged(
            con, seen.phase, fresh.proof.sha, via="reconcile", merged_at=fresh.proof.merged_at,
            agent="owner", now=now,
        )  # fmt: skip
    return ""


def apply(
    con: sqlite3.Connection, repo: Path, items: Sequence[Item], now: float | None = None
) -> Applied:
    """Records the confirmed `items` of a report. One that changed meanwhile is skipped with the
    reason and does not stop the others. `merged_sha` gets the merge commit."""
    now = core._now(now)
    histories = _Histories(repo)
    done = Applied()
    for item in items:
        why = _record(con, repo, item, histories, now)
        if why:
            done.skipped.append((item.phase, why))
        else:
            done.recorded.append(item.phase)
    return done
