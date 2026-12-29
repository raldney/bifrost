"""Where the time of each plan goes: waiting for review, rework or waiting for the merge.

Read from the events. Averages take only `measured` phases: merged through the flow, with a known
merge date and all stage times. The others (`outside_flow`, `unknown_merge_date`,
`no_stage_times`) are counted under `apart`, never guessed; `unreadable_size` and
`merged_before_approval` are measured phases left out of one number each. Reads only."""

import json
import re
import sqlite3
import statistics
from datetime import UTC, datetime
from typing import Any

from bifrost import core

# first-review size, in changed lines (insertions plus deletions)
SMALL_LINES = 100
MEDIUM_LINES = 400
SIZES = ("small", "medium", "large")
# merges recorded after the fact: their events say nothing about the stages
_OUTSIDE_FLOW = frozenset({"mark_merged", "reconcile", "seed", "state_import"})
# the words of `git diff --shortstat` follow the locale; the (+) and (-) marks do not
_CHANGED = re.compile(r"(\d+)[^,\d]*\([+-]\)")


def changed_lines(stat: str) -> int | None:
    """Insertions plus deletions of a stored `--shortstat` text, or None when it cannot be read."""
    counts = [int(n) for n in _CHANGED.findall(stat)]
    return sum(counts) if counts else None


def size_bucket(lines: int) -> str:
    if lines <= SMALL_LINES:
        return "small"
    return "medium" if lines <= MEDIUM_LINES else "large"


def _summary(values: list[float] | list[int], digits: int = 1) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "median": None}
    return {
        "n": len(values),
        "mean": round(statistics.fmean(values), digits),
        "median": round(statistics.median(values), digits),
    }


def _week(ts: float) -> str:
    year, week, _ = datetime.fromtimestamp(ts, UTC).isocalendar()
    return f"{year}-W{week:02d}"


def _events(con: sqlite3.Connection) -> dict[str, list[tuple[str, float, str, dict[str, Any]]]]:
    """phase -> its (kind, time, agent, data), in the order they were written."""
    found: dict[str, list[tuple[str, float, str, dict[str, Any]]]] = {}
    for r in con.execute(
        "SELECT ref, kind, ts, agent, data FROM events WHERE kind IN"
        " ('phase_started', 'review_requested', 'review_decided', 'phase_merged') ORDER BY id"
    ):
        item = (r["kind"], r["ts"], r["agent"] or "", json.loads(r["data"]))
        found.setdefault(r["ref"], []).append(item)
    return found


class _Plan:
    """What is gathered of one plan while its phases are read."""

    def __init__(self) -> None:
        self.phases = self.merged = self.measured = 0
        self.to_review: list[float] = []
        self.to_merge: list[float] = []
        self.rounds: list[int] = []
        self.weeks: dict[str, int] = {}
        self.sizes = {s: {"phases": 0, "returns": 0} for s in SIZES}
        self.apart = dict.fromkeys(
            ("outside_flow", "unknown_merge_date", "no_stage_times", "unreadable_size",
             "merged_before_approval"),
            0,
        )

    def add(self, lines: int | None, events: list[tuple[str, float, str, dict[str, Any]]]) -> None:
        """A merged phase: the changed lines of its first review, if they can be told."""
        self.merged += 1
        recorded: dict[str, Any] = {}
        for kind, _, _, data in events:
            if kind == "phase_merged":
                recorded = data
        merged_at = recorded.get("merged_at")
        if merged_at is not None:
            week = _week(merged_at)
            self.weeks[week] = self.weeks.get(week, 0) + 1
        if recorded.get("via") in _OUTSIDE_FLOW:
            self.apart["outside_flow"] += 1
            return
        if merged_at is None:
            self.apart["unknown_merge_date"] += 1
            return
        started = [ts for kind, ts, _, _ in events if kind == "phase_started"]
        asked = [ts for kind, ts, _, _ in events if kind == "review_requested"]
        verdicts = [
            (ts, data.get("verdict"))
            for kind, ts, agent, data in events
            # a conflict bifrost returned is not a round, and `merged` closes one already counted
            if kind == "review_decided" and agent != core.SYSTEM_REVIEWER
            and data.get("verdict") not in (None, "merged")
        ]  # fmt: skip
        approved = [ts for ts, verdict in verdicts if verdict == "approved"]
        if not (started and asked and approved):
            self.apart["no_stage_times"] += 1
            return
        self.measured += 1
        self.to_review.append(min(asked) - min(started))
        # git dates are whole seconds: a merge right after the approval can read as before it
        waited = merged_at - approved[-1]
        if waited > -1:
            self.to_merge.append(max(0.0, waited))
        else:  # merged by hand before the verdict: there was no wait to measure
            self.apart["merged_before_approval"] += 1
        self.rounds.append(len(verdicts))
        if lines is None:
            self.apart["unreadable_size"] += 1
            return
        size = self.sizes[size_bucket(lines)]
        size["phases"] += 1
        size["returns"] += sum(verdict == "changes_requested" for _, verdict in verdicts)

    def result(self) -> dict[str, Any]:
        sizes = {
            name: {**s, "per_phase": round(s["returns"] / s["phases"], 2) if s["phases"] else None}
            for name, s in self.sizes.items()
        }
        return {
            "phases": self.phases,
            "merged": self.merged,
            "measured": self.measured,
            "start_to_first_review_s": _summary(self.to_review),
            "rounds_per_phase": _summary(self.rounds, 2),
            "approval_to_merge_s": _summary(self.to_merge),
            "merged_per_week": dict(sorted(self.weeks.items())),
            "returns_by_first_review_size": sizes,
            "apart": self.apart,
        }


def flow_stats(con: sqlite3.Connection) -> dict[str, Any]:
    """Flow numbers per `phases.plan`; dropped phases are left out."""
    first_size: dict[str, int | None] = {}
    # a superseded review was never reviewed; reviews older than `changed_lines` have only `stat`
    for r in con.execute(
        "SELECT phase_id, stat, changed_lines AS counted FROM reviews"
        " WHERE status<>'SUPERSEDED' ORDER BY id"
    ):
        counted = r["counted"]
        lines = changed_lines(r["stat"]) if counted is None else counted
        first_size.setdefault(r["phase_id"], lines)
    events = _events(con)
    plans: dict[str, _Plan] = {}
    for f in con.execute(
        "SELECT id, plan, merged_sha FROM phases WHERE dropped_at IS NULL OR merged_sha IS NOT NULL"
        " ORDER BY plan, id"
    ):
        plan = plans.setdefault(f["plan"], _Plan())
        plan.phases += 1
        if f["merged_sha"]:
            plan.add(first_size.get(f["id"]), events.get(f["id"], []))
    return {name: plan.result() for name, plan in plans.items()}
