"""Pure formatting and aggregation for the Dashboard tab. No Textual import, no I/O."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
import re

from rich.text import Text

from bifrost.overview import AgentSession, AgentStat, PendingReview, QueueItem
from bifrost.tui import format as fmt
from bifrost.tui import themes


@dataclass(frozen=True)
class AttentionItem:
    kind: str  # REVIEW, MERGE, CHANGES, BLOCKED, ABANDONED
    ref: str
    detail: str
    target_tab: str
    target_id: str
    project_slug: str | None = None


@dataclass(frozen=True)
class ProjectPulse:
    slug: str
    name: str
    has_db: bool
    merged: int
    alive: int
    pending: int
    approved: int
    blocked: int
    online: int
    last_event_age: str
    error: str | None = None


@dataclass(frozen=True)
class DashKpis:
    merged: int
    alive: int
    pct: int
    pending: int
    approved: int
    blocked: int
    online: int
    memory_count: int
    brain_recent: int | None
    pr_open: int = 0


def compute_kpis(
    queue: Sequence[QueueItem],
    pending: Sequence[PendingReview],
    agents: Sequence[AgentSession],
    memory_count: int,
    brain_recent: int | None,
) -> DashKpis:
    """Compute high-signal KPIs from in-memory tab data."""
    alive = sum(1 for item in queue if themes.phase_status_key(item.status) != "dropped")
    merged = sum(1 for item in queue if themes.phase_status_key(item.status) == "merged")
    pct = merged * 100 // alive if alive > 0 else 0
    approved = sum(1 for item in queue if item.status == "APPROVED")
    pr_open = sum(1 for item in queue if item.status == "PR_OPEN")
    blocked = sum(1 for item in queue if item.status in ("BLOCKED", "CHANGES_REQUESTED"))
    return DashKpis(
        merged=merged,
        alive=alive,
        pct=pct,
        pending=len(pending),
        approved=approved,
        blocked=blocked,
        online=len(agents),
        memory_count=memory_count,
        brain_recent=brain_recent,
        pr_open=pr_open,
    )


def progress_bar(merged: int, alive: int, width: int = 12, *, ascii_only: bool) -> str:
    """Progress bar always paired with numeric `merged/alive pct%`."""
    pct = merged * 100 // alive if alive > 0 else 0
    filled = width * min(max(merged, 0), alive) // alive if alive > 0 else 0
    fill_char = "#" if ascii_only else "█"
    empty_char = "-" if ascii_only else "░"
    bar = fill_char * filled + empty_char * (width - filled)
    return f"[{bar}] {merged}/{alive} {pct}%"


def format_kpi_strip(kpis: DashKpis, *, scope: str, wide: bool, ascii_only: bool) -> str:
    """Compact 1-2 line KPI strip for wide (>=100) or narrow (<100) terminals."""
    bar = progress_bar(kpis.merged, kpis.alive, width=12 if wide else 8, ascii_only=ascii_only)
    pr_narrow = f"  PR:{kpis.pr_open}" if kpis.pr_open > 0 else ""
    pr_wide = f"   PR {kpis.pr_open}" if kpis.pr_open > 0 else ""
    if not wide:
        return (
            f"{bar}  Pend:{kpis.pending}  Appr:{kpis.approved}{pr_narrow}  "
            f"Blk:{kpis.blocked}  On:{kpis.online}  ({scope}, v:toggle)"
        )
    brain_part = f"   Brain: {kpis.brain_recent} (7d)" if kpis.brain_recent is not None else ""
    line1 = (
        f"Progress {bar}   Pending {kpis.pending}   Approved {kpis.approved}{pr_wide}   "
        f"Blocked {kpis.blocked}   Online {kpis.online}"
    )
    line2 = f"Memory {kpis.memory_count} facts{brain_part}   Scope: {scope} (v: all/proj)"
    return f"{line1}\n{line2}"


def _crit_rank(criticality: str) -> int:
    low = criticality.lower()
    if low == "critical":
        return 0
    if low == "high":
        return 1
    return 2


def build_attention(
    queue: Sequence[QueueItem],
    pending: Sequence[PendingReview],
    *,
    ascii_only: bool,
) -> tuple[AttentionItem, ...]:
    """Actionable items ordered by urgency: pending reviews -> approved -> changes -> blocked."""
    items: list[AttentionItem] = []
    for r in sorted(pending, key=lambda x: (_crit_rank(x.criticality), x.review)):
        crit = f" ({r.criticality})" if r.criticality else ""
        detail = fmt.clip(f"{r.phase} {r.title}{crit}", 34, ascii_only=ascii_only)
        items.append(AttentionItem("REVIEW", f"#{r.review}", detail, "reviews", f"p{r.review}"))
    for p in queue:
        if p.status == "APPROVED":
            detail = fmt.clip(f"{p.title} (approved)", 34, ascii_only=ascii_only)
            items.append(AttentionItem("MERGE", p.id, detail, "queue", p.id))
    for p in queue:
        if p.status == "PR_OPEN":
            tag = fmt.pr_label(p.pr_url)
            prefix = f"{tag} " if tag else ""
            detail = fmt.clip(f"{prefix}{p.title} (PR open)", 34, ascii_only=ascii_only)
            items.append(AttentionItem("PR", p.id, detail, "queue", p.id))
    for p in queue:
        if p.status == "CHANGES_REQUESTED":
            detail = fmt.clip(f"{p.title} (changes)", 34, ascii_only=ascii_only)
            items.append(AttentionItem("CHANGES", p.id, detail, "queue", p.id))
    for p in queue:
        if p.status in ("BLOCKED", "ABANDONED"):
            kind = "BLOCKED" if p.status == "BLOCKED" else "ABANDONED"
            detail = fmt.clip(p.title, 34, ascii_only=ascii_only)
            items.append(AttentionItem(kind, p.id, detail, "queue", p.id))
    return tuple(items)


def merge_agent_rows(
    agents: Sequence[AgentSession],
    stats: Sequence[AgentStat],
    now: float,
    *,
    ascii_only: bool,
) -> tuple[tuple[str, str, str, str, str], ...]:
    """Combine live agent sessions with historical stats into (AGENT, ON, MRG, RET/P, BLK)."""
    live = {a.agent: fmt.humanize_age(max(0.0, now - a.last_seen)) for a in agents}
    by_name = {s.agent: s for s in stats}
    names = sorted(set(live) | set(by_name), key=lambda n: (n not in live, n))
    dash = "-" if ascii_only else "—"
    rows: list[tuple[str, str, str, str, str]] = []
    for name in names:
        on = live.get(name, dash)
        st = by_name.get(name)
        if st is None:
            rows.append((name, on, "0", "0.00", "0"))
        else:
            rows.append((name, on, str(st.merged), f"{st.returns_per_phase:.2f}", str(st.blockers)))
    return tuple(rows)


def sort_project_pulses(pulses: Sequence[ProjectPulse]) -> tuple[ProjectPulse, ...]:
    """Operational projects only (`has_db=True`), sorted by urgency then online count."""
    active = [p for p in pulses if p.has_db]
    return tuple(
        sorted(
            active,
            key=lambda p: (-(p.pending + p.approved + p.blocked), -p.online, p.slug),
        )
    )


@dataclass(frozen=True)
class FrontProgress:
    front: str
    merged: int
    alive: int
    left: int
    in_progress: int
    review: int
    blocked: int
    open: int


_FRONT_SUB_RE = re.compile(r"^([a-z]+-[a-z])\d")


def front_key(phase_id: str) -> str:
    """Group phase IDs by front (e.g. `aud-e12` -> `aud-e`, `split-4` -> `split`)."""
    low = phase_id.lower()
    m = _FRONT_SUB_RE.match(low)
    if m:
        return m.group(1)
    return low.split("-", 1)[0]


def compute_fronts(queue: Sequence[QueueItem]) -> tuple[FrontProgress, ...]:
    """Per-front progress excluding DROPPED phases, sorted by most remaining work first."""
    buckets: dict[str, dict[str, int]] = defaultdict(
        lambda: {"merged": 0, "alive": 0, "in_progress": 0, "review": 0, "blocked": 0, "open": 0}
    )
    for item in queue:
        if themes.phase_status_key(item.status) == "dropped":
            continue
        b = buckets[front_key(item.id)]
        b["alive"] += 1
        st = item.status
        if st == "MERGED":
            b["merged"] += 1
        elif st == "IN_PROGRESS":
            b["in_progress"] += 1
        elif st in ("PENDING_REVIEW", "IN_REVIEW", "APPROVED", "PR_OPEN"):
            b["review"] += 1
        elif st in ("BLOCKED", "CHANGES_REQUESTED", "ABANDONED"):
            b["blocked"] += 1
        else:
            b["open"] += 1
    fronts = [
        FrontProgress(
            front=name,
            merged=b["merged"],
            alive=b["alive"],
            left=b["alive"] - b["merged"],
            in_progress=b["in_progress"],
            review=b["review"],
            blocked=b["blocked"],
            open=b["open"],
        )
        for name, b in buckets.items()
    ]
    return tuple(sorted(fronts, key=lambda f: (-f.left, f.front)))


def format_kpi_rich(kpis: DashKpis, *, scope: str, wide: bool, ascii_only: bool) -> Text:
    """Styled KPI strip with remaining count and semantic colors."""
    bar = progress_bar(kpis.merged, kpis.alive, width=14 if wide else 8, ascii_only=ascii_only)
    left = max(0, kpis.alive - kpis.merged)
    out = Text()
    out.append("Progress ", style="dim")
    out.append(bar, style="bold green" if left == 0 else "bold cyan")
    out.append("   Left ", style="dim")
    out.append(str(left), style="bold yellow" if left > 0 else "bold green")
    out.append("   Pend ", style="dim")
    out.append(str(kpis.pending), style="bold cyan" if kpis.pending > 0 else "dim")
    out.append("   Appr ", style="dim")
    out.append(str(kpis.approved), style="bold green" if kpis.approved > 0 else "dim")
    if kpis.pr_open > 0:
        out.append("   PR ", style="dim")
        out.append(str(kpis.pr_open), style="bold magenta")
    out.append("   Blk ", style="dim")
    out.append(str(kpis.blocked), style="bold red" if kpis.blocked > 0 else "dim")
    out.append("   On ", style="dim")
    out.append(str(kpis.online), style="bold green" if kpis.online > 0 else "dim")
    if wide:
        out.append("\n")
        out.append(f"Memory {kpis.memory_count} facts", style="dim")
        if kpis.brain_recent is not None:
            out.append(f"   Brain {kpis.brain_recent} (7d)", style="dim")
        out.append(f"   Scope: {scope} (v: all/proj)", style="dim")
    else:
        out.append(f"   ({scope}, v:toggle)", style="dim")
    return out
