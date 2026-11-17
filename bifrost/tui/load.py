"""The reads behind the tabs of one project, gathered in one place so the app can run them in a
thread worker. No Textual import.

Each read is isolated: a read that fails with `BifrostError` or `sqlite3.Error` becomes that tab's
error message, and the other tabs still get their data.
"""

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from bifrost import overview
from bifrost.errors import BifrostError

EVENTS_SHOWN = 50
VERDICTS_SHOWN = 20


@dataclass(frozen=True)
class TabData:
    queue: tuple[overview.QueueItem, ...] = ()
    pending: tuple[overview.PendingReview, ...] = ()
    verdicts: tuple[overview.Verdict, ...] = ()
    agents: tuple[overview.AgentSession, ...] = ()
    memory: tuple[overview.MemoryFact, ...] = ()
    events: tuple[overview.Event, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict[str, str])


def load_tabs(project: overview.Project, now: float | None = None) -> TabData:
    errors: dict[str, str] = {}
    queue = _attempt(errors, "queue", lambda: overview.queue(project, now))
    pending = _attempt(errors, "pending", lambda: overview.pending_reviews(project, now))
    verdicts = _attempt(
        errors, "verdicts", lambda: overview.latest_verdicts(project, VERDICTS_SHOWN)
    )
    agents = _attempt(errors, "agents", lambda: overview.agents(project))
    memory = _attempt(errors, "memory", lambda: overview.memory_facts(project))
    events = _attempt(errors, "events", lambda: overview.recent_events(project, EVENTS_SHOWN))
    return TabData(
        queue=tuple(queue), pending=tuple(pending), verdicts=tuple(verdicts),
        agents=tuple(agents), memory=tuple(memory), events=tuple(events), errors=errors,
    )  # fmt: skip


def _attempt[T](errors: dict[str, str], tab: str, read: Callable[[], list[T]]) -> list[T]:
    try:
        return read()
    except (BifrostError, sqlite3.Error) as exc:
        errors[tab] = str(exc)
        return []
