"""Pure formatting and selection for the TUI screens: no Textual import, no I/O.

Cell widths are measured in terminal cells (a CJK glyph takes two, a combining mark none), never in
`len()`. Values are clipped in tables; the full value is always in the detail text.
"""

import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from bifrost.overview import Doc, Event, Finding, PhaseDetail, QueueFacts, QueueItem, Stamp
from bifrost.tui import themes

SEVERITIES: tuple[str, ...] = ("BLOCKER", "MAJOR", "MINOR")
# Phase statuses that mean an agent is working on the phase right now.
_HELD = frozenset({"IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED", "BLOCKED"})
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_SECONDS_PER_DAY = 86400
STRIP_LINES = 2  # the event strip under the tabs: the newest events, one per line


def humanize_age(seconds: float) -> str:
    """`12s`, `4m`, `3h`, `2d`: the largest whole unit. Never negative."""
    whole = max(0, int(seconds))
    if whole < _SECONDS_PER_MINUTE:
        return f"{whole}s"
    if whole < _SECONDS_PER_HOUR:
        return f"{whole // _SECONDS_PER_MINUTE}m"
    if whole < _SECONDS_PER_DAY:
        return f"{whole // _SECONDS_PER_HOUR}h"
    return f"{whole // _SECONDS_PER_DAY}d"


def _char_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def cell_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def clip(text: str, width: int, *, ascii_only: bool) -> str:
    """`text` cut to at most `width` terminal cells, ending in an ellipsis when it was cut. A wide
    glyph is never split. Narrower than the marker: cut without one."""
    if cell_width(text) <= width:
        return text
    marker = "..." if ascii_only else "…"
    marker_width = cell_width(marker)
    budget = width - marker_width
    if budget < 0:
        budget = width
        marker = ""
    kept: list[str] = []
    used = 0
    for char in text:
        step = _char_width(char)
        if used + step > budget:
            break
        kept.append(char)
        used += step
    return "".join(kept) + marker


def filter_queue(items: Sequence[QueueItem], text: str) -> list[QueueItem]:
    """Substring match (case-insensitive) on id, title or lane; a blank filter keeps everything."""
    needle = text.strip().lower()
    if not needle:
        return list(items)
    return [
        item
        for item in items
        if needle in item.id.lower()
        or needle in item.title.lower()
        or needle in (item.lane or "").lower()
    ]


# ── the queue, grouped by next action ────────────────────────────────────────────────────────────

GROUP_ORDER: tuple[str, ...] = (
    "approved", "pr_open", "review", "working", "ready", "blocked", "merged", "dropped", "other",
)  # fmt: skip
HIDDEN_GROUPS: frozenset[str] = frozenset({"merged", "dropped"})  # shown only with `h`
# phase status (`core.phase_status`) -> group. An OPEN phase with a pending blocker is "blocked"
# (`_group_key`). A status not listed here is "other".
_GROUP_OF_STATUS: Mapping[str, str] = {
    "APPROVED": "approved",
    "PR_OPEN": "pr_open",
    "IN_REVIEW": "review",
    "CHANGES_REQUESTED": "review",
    "IN_PROGRESS": "working",
    "OPEN": "ready",
    "BLOCKED": "blocked",
    "MERGED": "merged",
    "ABANDONED": "dropped",
    "DROPPED": "dropped",
}  # fmt: skip
_CLOSED = frozenset({"MERGED", "DROPPED", "PR_OPEN"})  # no longer blocks anything


@dataclass(frozen=True)
class QueueGroup:
    key: str
    items: tuple[QueueItem, ...]

    @property
    def hidden(self) -> bool:
        return self.key in HIDDEN_GROUPS


def is_history(status: str) -> bool:
    """True for a status whose group is hidden by default (merged, dropped, abandoned)."""
    return _GROUP_OF_STATUS.get(status) in HIDDEN_GROUPS


def order_queue(items: Sequence[QueueItem], facts: QueueFacts) -> list[QueueGroup]:
    """The queue in groups of next action, in `GROUP_ORDER`; a group with no phase is left out.
    Each group is sorted by its own rule (see the spec in `docs`); the graph (pending blockers and
    unblocked phases) is built from all `items`, so a filter applied afterwards cannot change it."""
    graph = _Graph(items, facts)
    buckets: dict[str, list[QueueItem]] = {key: [] for key in GROUP_ORDER}
    for item in items:
        buckets[_group_key(item, graph)].append(item)
    groups: list[QueueGroup] = []
    for key in GROUP_ORDER:
        if buckets[key]:
            ranked = sorted(buckets[key], key=_rank(key, graph, facts))
            groups.append(QueueGroup(key, tuple(ranked)))
    return groups


def filter_groups(groups: Sequence[QueueGroup], text: str) -> list[QueueGroup]:
    """The groups with the phases that match `text` (`filter_queue`), in the same order. A group
    with no match is left out, so the filter hides empty groups."""
    kept: list[QueueGroup] = []
    for group in groups:
        matched = filter_queue(group.items, text)
        if matched:
            kept.append(QueueGroup(group.key, tuple(matched)))
    return kept


def group_header(
    label: str, count: int, *, hidden: bool, show_hidden: bool, wide: bool, ascii_only: bool
) -> str:
    """`label · count`; a hidden group says how to show it (or hide it again). Narrow: `(h)`."""
    separator = "-" if ascii_only else "·"
    text = f"{label} {separator} {count}"
    if not hidden:
        return text
    if not wide:
        return f"{text} (h)"
    return f"{text} (h to hide)" if show_hidden else f"{text} (h to show)"


class _Graph:
    """The blocking graph of the queue, built once per ordering. Pending blockers and unblocked
    counts are memoized; the traversal keeps a seen set, so a cycle ends."""

    def __init__(self, items: Sequence[QueueItem], facts: QueueFacts) -> None:
        self._status: dict[str, str] = {item.id: item.status for item in items}
        self._blockers: dict[str, list[str]] = defaultdict(list)
        self._dependents: dict[str, list[str]] = defaultdict(list)
        for before, after in facts.blocks:
            self._blockers[after].append(before)
            self._dependents[before].append(after)
        self._unblocks: dict[str, int] = {}

    def pending(self, phase_id: str) -> int:
        """Blockers that are not closed. A blocker outside the queue counts as pending."""
        return sum(1 for b in self._blockers[phase_id] if self._status.get(b) not in _CLOSED)

    def unblocks(self, phase_id: str) -> int:
        """Live phases this one unblocks, directly or through others, not counting itself."""
        if phase_id not in self._unblocks:
            seen = {phase_id}
            stack = list(self._dependents[phase_id])
            count = 0
            while stack:
                phase = stack.pop()
                if phase in seen:
                    continue
                seen.add(phase)
                status = self._status.get(phase)
                if status is not None and status not in _CLOSED:
                    count += 1
                stack.extend(self._dependents[phase])
            self._unblocks[phase_id] = count
        return self._unblocks[phase_id]


def _group_key(item: QueueItem, graph: _Graph) -> str:
    if item.status == "OPEN" and graph.pending(item.id) > 0:
        return "blocked"
    return _GROUP_OF_STATUS.get(item.status, "other")


def _rank(key: str, graph: _Graph, facts: QueueFacts) -> Callable[[QueueItem], tuple[object, ...]]:
    """The sort key of one group. Dated groups put a phase with no event last, then by id."""
    if key == "approved":
        return lambda i: _dated(_approved_at(i.id, facts), i)
    if key == "review":
        return lambda i: _dated(_stamp_ts(facts.requested.get(i.id)), i)
    if key == "working":
        return lambda i: _dated(_stamp_ts(facts.started.get(i.id)), i)
    if key == "ready":
        return lambda i: (i.priority, -graph.unblocks(i.id), i.id)
    if key == "blocked":
        return lambda i: (graph.pending(i.id), i.priority, i.id)
    if key == "merged":
        return lambda i: _newest_first(_merged_at(i.id, facts), i)
    return lambda i: (i.priority, i.id)  # dropped, other: core order


def _approved_at(phase_id: str, facts: QueueFacts) -> float | None:
    """When the current review (the newest request) was approved; None when there is no decision."""
    request = facts.requested.get(phase_id)
    if request is None or request.review is None:
        return None
    decision = facts.decided.get((phase_id, request.review))
    if decision is None or decision.verdict != "approved":
        return None
    return decision.ts


def _merged_at(phase_id: str, facts: QueueFacts) -> float | None:
    """When the phase was merged: the merged decision of its current review, else the owner's
    `merge_confirmed` event."""
    request = facts.requested.get(phase_id)
    if request is not None and request.review is not None:
        decision = facts.decided.get((phase_id, request.review))
        if decision is not None and decision.verdict == "merged":
            return decision.ts
    return _stamp_ts(facts.merge_confirmed.get(phase_id))


def _stamp_ts(stamp: Stamp | None) -> float | None:
    return None if stamp is None else stamp.ts


def _dated(ts: float | None, item: QueueItem) -> tuple[object, ...]:
    return (ts is None, ts or 0.0, item.id)


def _newest_first(ts: float | None, item: QueueItem) -> tuple[object, ...]:
    return (ts is None, -(ts or 0.0), item.id)


def held_phase(agent: str, items: Iterable[QueueItem]) -> str | None:
    """The active phase the agent claimed, if any (the first one in queue order)."""
    for item in items:
        if item.agent == agent and item.status in _HELD:
            return item.id
    return None


def count_findings(findings: Iterable[Finding]) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(SEVERITIES, 0)
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    return counts


def clock(ts: float) -> str:
    """Local time of day, `HH:MM:SS`."""
    return time.strftime("%H:%M:%S", time.localtime(ts))


def pr_label(pr_url: str | None) -> str | None:
    """Extracts `#42` from a GitHub/GitLab PR URL when present."""
    if not pr_url:
        return None
    tail = pr_url.rstrip("/").rsplit("/", 1)[-1]
    return f"#{tail}" if tail.isdigit() else None


def detail_text(detail: PhaseDetail, *, ascii_only: bool) -> str:
    """The phase detail as plain text: every field in full, status with its word."""
    status = themes.status_cell(
        themes.phase_status_key(detail.status), wide=True, ascii_only=ascii_only
    )
    lines = [
        detail.title,
        "",
        f"id: {detail.id}    priority: {detail.priority}    critical: {_yes_no(detail.critical)}",
        f"status: {status}",
        f"lane: {detail.lane or 'none'}",
        f"branch: {detail.branch} (base {detail.base_branch})",
    ]
    if detail.stacked_on:
        lines.append(f"stacked on: {detail.stacked_on}")
    if detail.pr_url:
        lines.append(f"pr: {detail.pr_url}")
    lines += [
        f"agent: {detail.agent or 'none'}",
    ]
    if detail.implementers:
        multi = " (multi-agent)" if len(detail.implementers) > 1 else ""
        lines.append(f"implementers: {', '.join(detail.implementers)}{multi}")
    if detail.reviewers:
        multi = " (multi-agent)" if len(detail.reviewers) > 1 else ""
        lines.append(f"reviewers: {', '.join(detail.reviewers)}{multi}")
    lines += [
        f"touches: {_join(detail.touches)}",
        f"blocked by: {_join(detail.blocked_by)}",
        *detail.notes,
        "",
        "instructions:",
        detail.instructions,
        "",
    ]
    lines += _review_lines(detail)
    return "\n".join(lines)


def _review_lines(detail: PhaseDetail) -> list[str]:
    last = detail.last_review
    if last is None:
        return ["last review: none"]
    counts = count_findings(last.findings)
    reviewer = f" (reviewed by {last.reviewer})" if last.reviewer else ""
    lines = [
        f"last review: #{last.review} by {last.implemented_by}{reviewer}",
        f"verdict: {last.verdict or 'waiting'}",
        f"summary: {last.summary}",
    ]
    if last.notes:
        lines.append(f"notes: {last.notes}")
    lines.append("findings: " + " · ".join(f"{s} {counts[s]}" for s in SEVERITIES))
    for f in last.findings:
        tail = f" -> {f.expected}" if f.expected else ""
        lines.append(f"  {f.severity} {f.where} {f.problem}{tail}")
    if last.evidence:
        lines += ["evidence:", *(f"  {line}" for line in last.evidence)]
    previous = [r for r in detail.reviews if r.review != last.review]
    if previous:
        lines += ["", f"previous reviews ({len(previous)}):"]
        for rev in reversed(previous):
            who = f" -> {rev.reviewer}" if rev.reviewer else ""
            verdict = rev.verdict or "waiting"
            lines.append(f"  #{rev.review} {rev.implemented_by}{who}: {verdict}")
            if rev.notes:
                lines.append(f"    notes: {rev.notes}")
            for f in rev.findings:
                tail = f" -> {f.expected}" if f.expected else ""
                lines.append(f"    {f.severity} {f.where} {f.problem}{tail}")
    return lines


def _dict_of(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _list_of_dicts(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast(dict[str, Any], item)
        for item in cast(list[object], value)
        if isinstance(item, dict)
    ]


def _authored_review_lines(authored: list[dict[str, Any]]) -> list[str]:
    if not authored:
        return ["  (none yet)"]
    lines = [""]
    for item in authored:
        unacked = " [unacked]" if not item.get("acked", True) else ""
        reviewer = f" by {item['reviewer']}" if item.get("reviewer") else ""
        lines.append(
            f"  #{item.get('review')} {item.get('phase')}: {item.get('verdict')}{reviewer}{unacked}"
        )
        if item.get("notes"):
            lines.append(f"    notes: {item['notes']}")
        lines.extend(_raw_finding_lines(_list_of_dicts(item.get("findings"))))
    return lines


def _raw_finding_lines(findings: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for finding in findings:
        sev = finding.get("severity", "MAJOR")
        where = f"{finding.get('file', '-')}:{finding.get('line', '-')}"
        prob = finding.get("problem", "")
        exp = finding.get("expected", "")
        tail = f" -> {exp}" if exp else ""
        out.append(f"    {sev} {where} {prob}{tail}")
    return out


def _decided_review_lines(reviewed: list[dict[str, Any]]) -> list[str]:
    if not reviewed:
        return ["  (none yet)"]
    lines = [""]
    for item in reviewed:
        n_f = len(_list_of_dicts(item.get("findings")))
        suffix = f" ({n_f} finding(s))" if n_f else ""
        lines.append(
            f"  #{item.get('review')} {item.get('phase')} (by {item.get('implemented_by')}): "
            f"{item.get('verdict')}{suffix}"
        )
        if item.get("notes"):
            lines.append(f"    notes: {item['notes']}")
    return lines


def agent_review_text(data: Mapping[str, Any]) -> str:
    """Plain-text report of one agent's review outcomes (authored and reviewed) for AgentScreen."""
    agent = str(data.get("agent", ""))
    stats = _dict_of(data.get("stats"))
    authored_stats = _dict_of(stats.get("authored"))
    reviewed_stats = _dict_of(stats.get("reviewed"))
    f_counts = _dict_of(authored_stats.get("findings"))
    lines = [
        f"agent: {agent}",
        "",
        "authored reviews:",
        f"  total: {authored_stats.get('reviews', 0)}    "
        f"merged: {authored_stats.get('merged', 0)}    "
        f"approved: {authored_stats.get('approved', 0)}    "
        f"changes_requested: {authored_stats.get('changes_requested', 0)}    "
        f"blocked: {authored_stats.get('blocked', 0)}    "
        f"unacked: {authored_stats.get('unacked', 0)}",
        "  findings: " + " · ".join(f"{s} {f_counts.get(s, 0)}" for s in SEVERITIES),
        *_authored_review_lines(_list_of_dicts(data.get("authored"))),
        "",
        "reviews decided (as reviewer):",
        f"  total: {reviewed_stats.get('reviews', 0)}    "
        f"merged: {reviewed_stats.get('merged', 0)}    "
        f"approved: {reviewed_stats.get('approved', 0)}    "
        f"changes_requested: {reviewed_stats.get('changes_requested', 0)}    "
        f"blocked: {reviewed_stats.get('blocked', 0)}",
        *_decided_review_lines(_list_of_dicts(data.get("reviewed"))),
    ]
    return "\n".join(lines)


def _yes_no(flag: bool) -> str:
    return "yes" if flag else "no"


def _join(values: Sequence[str]) -> str:
    return ", ".join(values) if values else "none"


def strip_lines(events: Sequence[Event], *, width: int, ascii_only: bool) -> list[str]:
    """The newest events of the strip, newest first, one line each, clipped to `width` cells."""
    newest = list(reversed(events))[:STRIP_LINES]
    return [
        clip(
            f"{clock(event.ts)} {event.agent or '-'} {event.kind} {event.ref or '-'}",
            width,
            ascii_only=ascii_only,
        )
        for event in newest
    ]


_KEY_NAMES: Mapping[str, str] = {"slash": "/", "question_mark": "?", "escape": "esc"}


_BRAIN_KIND_SHORT: Mapping[str, str] = {
    "decision": "dec",
    "pitfall": "pit",
    "meeting": "mtg",
    "note": "note",
}


def brain_kind_short(kind: str) -> str:
    """Short 3-4 char label for a brain note kind."""
    return _BRAIN_KIND_SHORT.get(kind, kind[:4])


def brain_meta_line(
    kind: str,
    status: str,
    date: str,
    note_id: str,
    tags: Sequence[str] = (),
    phase: str = "",
) -> str:
    """Header line above a brain note in the reader."""
    parts = [kind, status, f"phase: {phase}" if phase else "", date, note_id]
    if tags:
        parts.append(", ".join(tags))
    return " · ".join(p for p in parts if p)


def brain_status_bar(scope: str, kind: str | None, query: str) -> str:
    """Compact filter/scope indicator for the brain tab."""
    parts = [f"scope: {scope or 'none'}"]
    if kind:
        parts.append(f"kind: {kind}")
    if query.strip():
        parts.append(f"query: {query.strip()!r}")
    return " · ".join(parts)


def help_key(key: str) -> str:
    """A Textual key name as the user types it: `slash` is `/`, `escape` is `esc`."""
    return _KEY_NAMES.get(key, key)


DOC_KIND_LABELS: Mapping[str, str] = {
    "plan": "Plans",
    "unit": "Units",
    "spec": "Specs",
    "decision": "Decisions",
    "runbook": "Runbooks",
}


def doc_groups(docs: Sequence[Doc]) -> list[tuple[str, list[Doc]]]:
    """(label with the count, documents) per kind, in kind order; a kind with no document is left
    out of the tree."""
    groups: list[tuple[str, list[Doc]]] = []
    for kind, label in DOC_KIND_LABELS.items():
        items = [doc for doc in docs if doc.kind == kind]
        if items:
            groups.append((f"{label} ({len(items)})", items))
    return groups


def filter_docs(docs: Sequence[Doc], text: str) -> list[Doc]:
    """Substring match (case-insensitive) on title or path; a blank filter keeps everything."""
    needle = text.strip().lower()
    if not needle:
        return list(docs)
    return [doc for doc in docs if needle in doc.title.lower() or needle in doc.path.lower()]


def doc_header(doc: Doc) -> str:
    """The line above a document: its path, then the fields its front matter gives."""
    parts = [doc.path]
    if doc.status:
        parts.append(f"status: {doc.status}")
    if doc.owner:
        parts.append(f"owner: {doc.owner}")
    if doc.updated_at:
        parts.append(f"updated: {doc.updated_at}")
    return "  |  ".join(parts)
