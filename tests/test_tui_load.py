"""Live refresh without Textual: which tabs an event batch reloads, partial reads, the merge of a
partial read into the data on screen, and one poll against a real database built with the core
writer."""

import os
import re
import sqlite3
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.tui import load

CORE = Path(__file__).resolve().parent.parent / "bifrost" / "core.py"
ALL = load.ALL_TABS
KNOWN_KINDS = {
    "phase_started": {"queue", "events"},
    "phase_reassigned": {"queue", "events"},
    "review_requested": {"queue", "reviews", "events"},
    "review_claimed": {"queue", "reviews", "events"},
    "review_decided": {"queue", "reviews", "events"},
    "phase_merged": {"queue", "reviews", "events"},
    "agent_connected": {"agents", "queue", "events"},
    "agent_disconnected": {"agents", "queue", "events"},
    "agent_lost": {"agents", "queue", "events"},
}


def _project(root: Path) -> overview.Project:
    db = root / "alpha-1a2b3c4d" / "state.db"
    core.open_db(db).close()
    return overview.Project(id="alpha-1a2b3c4d", name="alpha", db=db, has_db=True, repo=None)


def _connect(project: overview.Project, agent: str = "claude-1", now: float | None = None) -> None:
    con = core.open_db(project.db)
    try:
        core.agent_connect(con, agent, pid=os.getpid(), client="test", now=now)
    finally:
        con.close()


def _phase(project: overview.Project, phase_id: str) -> None:
    con = core.open_db(project.db)
    try:
        core.upsert_phase(
            con, phase_id, plan="plan", phase=phase_id, slug=phase_id,
            title=f"title {phase_id}", instructions="do it", base_branch="main",
            priority=2, lane=None,
        )  # fmt: skip
    finally:
        con.close()


def _queue_item(phase_id: str) -> overview.QueueItem:
    return overview.QueueItem(
        id=phase_id, title="t", priority=2, lane=None, status="OPEN", agent=None, branch="b"
    )


@pytest.mark.parametrize(("kind", "tabs"), list(KNOWN_KINDS.items()))
def test_each_known_event_kind_reloads_its_tabs(kind: str, tabs: set[str]):
    assert load.tabs_for_kinds([kind]) == frozenset(tabs)


def test_a_batch_reloads_the_union_of_its_kinds():
    assert load.tabs_for_kinds(["phase_started", "agent_lost"]) == frozenset(
        {"queue", "events", "agents"}
    )


def test_an_unknown_kind_in_a_batch_reloads_every_tab():
    assert load.tabs_for_kinds(["phase_started", "mystery_kind"]) == ALL


def test_an_empty_batch_reloads_nothing():
    assert load.tabs_for_kinds([]) == frozenset()


def test_every_kind_core_emits_is_mapped_to_tabs():
    emitted = set(re.findall(r'_event\(\s*con,\s*"([a-z_]+)"', CORE.read_text(encoding="utf-8")))
    assert emitted == set(KNOWN_KINDS)
    for kind in emitted:
        assert load.tabs_for_kinds([kind]) != ALL, kind


def test_a_partial_read_leaves_the_other_tabs_unread(tmp_path: Path):
    project = _project(tmp_path)
    _phase(project, "p-001")
    _connect(project)
    data = load.load_tabs(project, tabs=frozenset({"agents"}))
    assert [a.agent for a in data.agents] == ["claude-1"]
    assert data.queue == ()
    assert data.events == ()


def test_merge_replaces_only_the_reloaded_tabs_and_their_errors():
    previous = load.TabData(
        queue=(_queue_item("p-001"),), errors={"memory": "old", "pending": "stale"}
    )
    fresh = load.TabData(errors={"verdicts": "boom"})
    merged = load.merge(previous, fresh, frozenset({"reviews"}))
    assert merged.queue == previous.queue
    assert merged.pending == ()
    assert merged.errors == {"memory": "old", "verdicts": "boom"}


def test_merge_of_the_queue_keeps_the_events_on_screen():
    events = (overview.Event(id=1, ts=1.0, kind="agent_connected", agent="a", ref="s", data={}),)
    previous = load.TabData(events=events)
    fresh = load.TabData(queue=(_queue_item("p-002"),))
    merged = load.merge(previous, fresh, frozenset({"queue"}))
    assert merged.events == events
    assert [item.id for item in merged.queue] == ["p-002"]


def test_latest_event_id_is_zero_for_an_empty_log_and_the_newest_otherwise(tmp_path: Path):
    project = _project(tmp_path)
    assert overview.latest_event_id(project) == 0
    _connect(project)
    _connect(project, "claude-2")
    assert overview.latest_event_id(project) == 2


def test_latest_event_id_is_zero_without_a_database(tmp_path: Path):
    project = overview.Project(
        id="x", name="x", db=tmp_path / "missing.db", has_db=False, repo=None
    )
    assert overview.latest_event_id(project) == 0


def test_poll_with_no_new_events_reloads_nothing(tmp_path: Path):
    project = _project(tmp_path)
    _connect(project)
    last = overview.latest_event_id(project)
    assert load.poll(project, last) == load.Poll(last_id=last, tabs=frozenset(), data=None)


def test_poll_reloads_the_affected_tabs_once_and_advances_the_cursor(tmp_path: Path):
    project = _project(tmp_path)
    last = overview.latest_event_id(project)
    _connect(project)
    _connect(project, "claude-2")
    result = load.poll(project, last)
    assert result.tabs == frozenset({"agents", "queue", "events"})
    assert result.last_id == overview.latest_event_id(project)
    assert result.data is not None
    assert len(result.data.agents) == 2


def test_poll_after_the_log_was_replaced_starts_over_and_reloads_everything(tmp_path: Path):
    project = _project(tmp_path)
    _connect(project)
    result = load.poll(project, last_id=50)
    assert result.tabs == ALL
    assert result.last_id == 1
    assert result.data is not None


def test_poll_of_a_missing_database_raises_the_sqlite_error(tmp_path: Path):
    project = _project(tmp_path)
    project.db.unlink()
    with pytest.raises(sqlite3.Error):
        load.poll(project, 0)


def test_poll_without_a_cursor_seeds_it_and_reloads_everything(tmp_path: Path):
    project = _project(tmp_path)
    _connect(project)
    result = load.poll(project, None)
    assert result.last_id == 1
    assert result.tabs == ALL
