"""The reads behind the tabs of one project, gathered in one place so the app can run them in a
thread worker. No Textual import.

Each read is isolated: a read that fails with `BifrostError`, `sqlite3.Error` or `ValueError` (a
corrupted JSON cell) becomes that tab's error message, and the other tabs still get their data.

A poll reads the event log after the last id seen and says which tabs the new events touch. Only
those tabs are read again: one batch, one read.
"""

import contextlib
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from bifrost import brain, overview
from bifrost import config as config_module
from bifrost.brain import config as brain_config
from bifrost.brain import git as brain_git
from bifrost.brain import index as brain_index
from bifrost.errors import BifrostError
from bifrost.tui import dash, themes
from bifrost.tui import format as fmt

EVENTS_SHOWN = 50
VERDICTS_SHOWN = 20

ALL_TABS: frozenset[str] = frozenset({"queue", "reviews", "agents", "memory", "events"})
# The data fields each tab fills. `reviews` fills two: the waiting list and the verdicts.
TAB_FIELDS: Mapping[str, tuple[str, ...]] = {
    "queue": ("queue", "queue_facts"),
    "reviews": ("pending", "verdicts"),
    "agents": ("agents",),
    "memory": ("memory",),
    "events": ("events",),
}
# Event kind (`core._event`) -> the tabs that show what it changes. The events tab shows every kind.
_KIND_TABS: Mapping[str, frozenset[str]] = {
    "phase_started": frozenset({"queue"}),
    "phase_reassigned": frozenset({"queue"}),
    "review_requested": frozenset({"queue", "reviews"}),
    "review_claimed": frozenset({"queue", "reviews"}),
    "review_decided": frozenset({"queue", "reviews"}),
    "phase_merged": frozenset({"queue", "reviews"}),
    "agent_connected": frozenset({"agents", "queue"}),
    "agent_disconnected": frozenset({"agents", "queue"}),
    "agent_lost": frozenset({"agents", "queue"}),
}
_ALWAYS = "events"
_EVENTS_READ_LIMIT = 100


@dataclass(frozen=True)
class TabData:
    queue: tuple[overview.QueueItem, ...] = ()
    queue_facts: overview.QueueFacts = field(default_factory=overview.QueueFacts)
    pending: tuple[overview.PendingReview, ...] = ()
    verdicts: tuple[overview.Verdict, ...] = ()
    agents: tuple[overview.AgentSession, ...] = ()
    memory: tuple[overview.MemoryFact, ...] = ()
    events: tuple[overview.Event, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Poll:
    """`last_id` is the cursor after the poll. `tabs` and `data` are set only when something was
    read again: `data` holds the fresh fields of exactly `tabs`."""

    last_id: int
    tabs: frozenset[str]
    data: TabData | None


def tabs_for_kinds(kinds: Iterable[str]) -> frozenset[str]:
    """The tabs a batch of events touches. An empty batch touches nothing; a kind not in the map
    (a newer bifrost wrote it) reloads every tab, which is always correct, just slower."""
    tabs: set[str] = set()
    for kind in kinds:
        mapped = _KIND_TABS.get(kind)
        if mapped is None:
            return ALL_TABS
        tabs |= mapped
    if not tabs:
        return frozenset()
    return frozenset(tabs | {_ALWAYS})


def load_tabs(
    project: overview.Project, now: float | None = None, tabs: frozenset[str] = ALL_TABS
) -> TabData:
    errors: dict[str, str] = {}
    reviews = "reviews" in tabs
    queue, queue_facts = _queue(errors, "queue" in tabs, project, now)
    pending = _read(errors, reviews, "pending", lambda: overview.pending_reviews(project, now))
    verdicts = _read(
        errors, reviews, "verdicts", lambda: overview.latest_verdicts(project, VERDICTS_SHOWN)
    )
    agents = _read(errors, "agents" in tabs, "agents", lambda: overview.agents(project))
    memory = _read(errors, "memory" in tabs, "memory", lambda: overview.memory_facts(project))
    events = _read(
        errors, "events" in tabs, "events", lambda: overview.recent_events(project, EVENTS_SHOWN)
    )
    return TabData(
        queue=queue,
        queue_facts=queue_facts,
        pending=pending,
        verdicts=verdicts,
        agents=agents,
        memory=memory,
        events=events,
        errors=errors,
    )


def merge(previous: TabData, fresh: TabData, tabs: frozenset[str]) -> TabData:
    """`previous` with the fields of `tabs` taken from `fresh`; the other tabs keep their data and
    their errors."""
    fields = {name for tab in tabs for name in TAB_FIELDS[tab]}
    errors = {k: v for k, v in previous.errors.items() if k not in fields}
    errors.update({k: v for k, v in fresh.errors.items() if k in fields})
    return TabData(
        queue=fresh.queue if "queue" in fields else previous.queue,
        queue_facts=fresh.queue_facts if "queue_facts" in fields else previous.queue_facts,
        pending=fresh.pending if "pending" in fields else previous.pending,
        verdicts=fresh.verdicts if "verdicts" in fields else previous.verdicts,
        agents=fresh.agents if "agents" in fields else previous.agents,
        memory=fresh.memory if "memory" in fields else previous.memory,
        events=fresh.events if "events" in fields else previous.events,
        errors=errors,
    )


def poll(project: overview.Project, last_id: int | None, now: float | None = None) -> Poll:
    """One read of the event log after `last_id`. Without a cursor (the first read of a project
    that could not seed one) it seeds the cursor and reads everything. A log that is now shorter
    than the cursor was replaced: start over and reload everything. Raises the read errors; the
    app turns them into the disconnected indicator."""
    if last_id is None:
        return Poll(overview.latest_event_id(project), ALL_TABS, load_tabs(project, now))
    batch = overview.events_after(project, last_id, _EVENTS_READ_LIMIT)
    if not batch:
        latest = overview.latest_event_id(project)
        if latest < last_id:
            return Poll(latest, ALL_TABS, load_tabs(project, now))
        return Poll(last_id, frozenset(), None)
    tabs = tabs_for_kinds(event.kind for event in batch)
    return Poll(batch[-1].id, tabs, load_tabs(project, now, tabs=tabs))


def _queue(
    errors: dict[str, str], enabled: bool, project: overview.Project, now: float | None
) -> tuple[tuple[overview.QueueItem, ...], overview.QueueFacts]:
    """The queue rows and the facts its order reads. One failed read is the queue's error."""
    if not enabled:
        return (), overview.QueueFacts()
    try:
        return tuple(overview.queue(project, now)), overview.queue_facts(project)
    except (BifrostError, sqlite3.Error, ValueError) as exc:
        errors["queue"] = str(exc)
        return (), overview.QueueFacts()


def _read[T](
    errors: dict[str, str], enabled: bool, key: str, read: Callable[[], list[T]]
) -> tuple[T, ...]:
    if not enabled:
        return ()
    return tuple(_attempt(errors, key, read))


def _attempt[T](errors: dict[str, str], key: str, read: Callable[[], list[T]]) -> list[T]:
    try:
        return read()
    except (BifrostError, sqlite3.Error, ValueError) as exc:
        errors[key] = str(exc)
        return []


# ── the Docs tab: files, read on demand (never the database) ───────────────────────────────────


@dataclass(frozen=True)
class DocsRead:
    """The documents of a project. `error` is set when the listing failed (an invalid config, a
    directory that cannot be read); `revealed` is the document of the phase asked for, if any."""

    docs: tuple[overview.Doc, ...] = ()
    globs: str = ""  # the globs searched, for the empty message
    error: str | None = None
    revealed: overview.Doc | None = None


@dataclass(frozen=True)
class BodyRead:
    text: str = ""
    error: str | None = None


def read_docs(project: overview.Project, phase_id: str | None = None) -> DocsRead:
    if project.repo is None:
        return DocsRead()  # the app says why: the repository is unknown
    try:
        docs = overview.documents(project)
        revealed = (
            None if phase_id is None else overview.document_for_phase(project, docs, phase_id)
        )
        globs = _globs_text(project.repo)
    except (BifrostError, OSError, ValueError) as exc:
        return DocsRead(error=str(exc))
    return DocsRead(tuple(docs), globs, None, revealed)


def _globs_text(repo: Path) -> str:
    cfg = config_module.load(repo.resolve()).docs
    patterns = (
        *cfg.plans_glob,
        *cfg.units_glob,
        *cfg.specs_glob,
        *cfg.decisions_glob,
        *cfg.runbooks_glob,
    )
    return ", ".join(patterns)


def read_body(project: overview.Project, path: str) -> BodyRead:
    try:
        return BodyRead(overview.read_document(project, path))
    except (BifrostError, OSError) as exc:
        return BodyRead(error=str(exc))


@dataclass(frozen=True)
class BrainRead:
    notes: tuple[brain_index.Hit, ...] = ()
    state: str = "ok"  # ok | unconfigured | missing | error
    scope: str = ""
    error: str | None = None


def _brain_slug(project: overview.Project | None, cfg: brain_config.BrainConfig) -> str | None:
    if project is None:
        return None
    if project.repo is not None:
        try:
            return brain.resolve_project(project.repo, cfg).slug
        except BifrostError:
            pass
    return brain.sanitize_slug(project.name)


def load_brain(
    project: overview.Project | None,
    *,
    query: str = "",
    kind: str | None = None,
    all_projects: bool = False,
    force_reindex: bool = False,
) -> BrainRead:
    try:
        cfg = brain_config.load_config()
        if cfg.vault_path is None:
            return BrainRead((), "unconfigured", "")
        vault = brain_config.check_vault_path(cfg.vault_path, project.repo if project else None)
        if not vault.is_dir():
            return BrainRead((), "missing", str(vault))
        now_ts = time.time()
        if force_reindex:
            brain_index.reindex(vault, now_ts)
        slug = None if all_projects else _brain_slug(project, cfg)
        scope = "all" if all_projects else (slug or "all")
        hits = brain_index.search(vault, brain_index.SearchQuery(query, slug, kind, 20), now_ts)
        return BrainRead(tuple(hits), "ok", scope)
    except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
        return BrainRead((), "error", "", str(exc))


def phase_brain_notes(
    project: overview.Project | None, phase_id: str, *, limit: int = 20
) -> tuple[brain_index.Hit, ...]:
    """Active Second Brain notes linked to `phase_id` (newest first); empty if vault unavailable."""
    if not phase_id:
        return ()
    try:
        cfg = brain_config.load_config()
        if cfg.vault_path is None:
            return ()
        vault = brain_config.check_vault_path(cfg.vault_path, project.repo if project else None)
        if not vault.is_dir():
            return ()
        slug = _brain_slug(project, cfg)
        hits = brain_index.search(
            vault,
            brain_index.SearchQuery(project=slug, phase=phase_id, limit=limit),
            time.time(),
        )
        return tuple(hits)
    except (BifrostError, OSError, sqlite3.Error, ValueError):
        return ()


def create_brain_note(
    project: overview.Project | None,
    *,
    kind: str,
    title: str,
    body: str,
    tags: tuple[str, ...],
    phase: str = "",
    branch: str = "",
) -> tuple[str, str]:
    """Write a new brain note from the TUI; returns `(rel_path, commit_warning)`."""
    draft = brain.NoteDraft(
        kind=kind,
        title=title,
        body=body,
        tags=tags,
        author=os.environ.get("USER") or "human",
        phase=phase,
        branch=branch,
        source="cli",
    )
    if project is not None and project.repo is not None:
        res = brain.journal_note(project.repo, draft)
        return res.path.as_posix(), res.commit_warning
    cfg = brain_config.load_config()
    if cfg.vault_path is None:
        raise BifrostError("set [brain].vault_path in the user config", code="BRAIN_NOT_CONFIGURED")
    vault = brain_config.check_vault_path(cfg.vault_path)
    if not vault.is_dir():
        raise BifrostError(f"vault directory does not exist: {vault}", code="BRAIN_VAULT_MISSING")
    slug = brain.sanitize_slug(project.name) if project is not None else "inbox"
    with brain_git.vault_lock(vault):
        rel = brain.write_note(vault, slug, draft, now=datetime.now(UTC))
        with contextlib.suppress(sqlite3.Error):
            brain_index.with_index(
                vault, lambda c: brain_index.record_note(c, vault, rel), time.time(), locked=True
            )
        if not cfg.auto_commit:
            return rel.as_posix(), ""
        hub = Path("projects") / slug / f"{slug}.md"
        targets = brain_git.untracked(vault, [rel.as_posix(), hub.as_posix()])
        _, warning = brain_git.commit_targets(vault, slug, draft.kind, draft.title, targets)
        return rel.as_posix(), warning


@dataclass(frozen=True)
class DashRead:
    stats: tuple[overview.AgentStat, ...] = ()
    brain_recent: int | None = None
    stats_error: str | None = None
    brain_error: str | None = None


@dataclass(frozen=True)
class ProjectsSummaryRead:
    pulses: tuple[dash.ProjectPulse, ...] = ()
    errors: tuple[str, ...] = ()


def load_dash(project: overview.Project, *, now: float) -> DashRead:
    """Read-only stats and optional 7-day brain count for the Dashboard tab."""
    stats: tuple[overview.AgentStat, ...] = ()
    stats_error: str | None = None
    try:
        stats = overview.agent_stats(project)
    except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
        stats_error = str(exc)

    brain_recent: int | None = None
    brain_error: str | None = None
    try:
        cfg = brain_config.load_config()
        if cfg.vault_path is not None:
            vault = brain_config.check_vault_path(cfg.vault_path, project.repo)
            if vault.is_dir():
                slug = _brain_slug(project, cfg)
                hits = brain_index.digest(vault, project=slug, days=7, now_ts=now)
                brain_recent = len(hits)
    except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
        brain_error = str(exc)

    return DashRead(
        stats=stats,
        brain_recent=brain_recent,
        stats_error=stats_error,
        brain_error=brain_error,
    )


def load_projects_summary(
    projects: Sequence[overview.Project], *, now: float
) -> ProjectsSummaryRead:
    """Read-only cross-project pulse for the Dashboard `all` scope."""
    pulses: list[dash.ProjectPulse] = []
    errors: list[str] = []
    for project in projects:
        if not project.has_db:
            continue
        try:
            q = overview.queue(project, now)
            pending = overview.pending_reviews(project, now)
            agents = overview.agents(project)
            events = overview.recent_events(project, limit=1)
            alive = sum(1 for i in q if themes.phase_status_key(i.status) != "dropped")
            merged = sum(1 for i in q if themes.phase_status_key(i.status) == "merged")
            approved = sum(1 for i in q if i.status == "APPROVED")
            blocked = sum(1 for i in q if i.status in ("BLOCKED", "CHANGES_REQUESTED"))
            last_age = fmt.humanize_age(max(0.0, now - events[0].ts)) if events else "-"
            pulses.append(
                dash.ProjectPulse(
                    slug=project.name,
                    name=project.name,
                    has_db=True,
                    merged=merged,
                    alive=alive,
                    pending=len(pending),
                    approved=approved,
                    blocked=blocked,
                    online=len(agents),
                    last_event_age=last_age,
                )
            )
        except (BifrostError, OSError, sqlite3.Error, ValueError) as exc:
            errors.append(f"{project.name}: {exc}")
    return ProjectsSummaryRead(pulses=dash.sort_project_pulses(pulses), errors=tuple(errors))
