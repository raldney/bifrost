"""Pure formatting and selection for the TUI screens: no Textual import, no I/O.

Cell widths are measured in terminal cells (a CJK glyph takes two, a combining mark none), never in
`len()`. Values are clipped in tables; the full value is always in the detail text.
"""

import time
import unicodedata
from collections.abc import Iterable, Mapping, Sequence

from bifrost.overview import Doc, Event, Finding, PhaseDetail, QueueItem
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
        f"agent: {detail.agent or 'none'}",
        f"touches: {_join(detail.touches)}",
        f"blocked by: {_join(detail.blocked_by)}",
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
    lines = [
        f"last review: #{last.review} by {last.implemented_by}",
        f"verdict: {last.verdict or 'waiting'}",
        f"summary: {last.summary}",
        "findings: " + " · ".join(f"{s} {counts[s]}" for s in SEVERITIES),
    ]
    lines += [f"  {f.severity} {f.where} {f.problem}" for f in last.findings]
    return lines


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
    kind: str, status: str, date: str, note_id: str, tags: Sequence[str] = ()
) -> str:
    """Header line above a brain note in the reader."""
    parts = [kind, status, date, note_id]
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
