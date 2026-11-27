"""The queue grouped by next action: the pure ordering (`format.order_queue`), the group filter and
the group header text, and the one read that feeds the ordering (`overview.queue_facts`).

Items and timestamps are fixed by hand, so every expected order follows from the rule under test.
Skipped without the `tui` extra only where Textual is needed; these tests need none."""

import json
from pathlib import Path

import pytest

from bifrost import core, overview
from bifrost.overview import QueueFacts, QueueItem, Stamp
from bifrost.tui import format as fmt


def item(phase_id: str, status: str, priority: int = 2, title: str | None = None) -> QueueItem:
    return QueueItem(
        id=phase_id, title=title or f"title {phase_id}", priority=priority, lane=None,
        status=status, agent=None, branch=f"feat/{phase_id}",
    )  # fmt: skip


def group_ids(groups: list[fmt.QueueGroup]) -> dict[str, list[str]]:
    return {group.key: [i.id for i in group.items] for group in groups}


def keys(groups: list[fmt.QueueGroup]) -> list[str]:
    return [group.key for group in groups]


def ordered(items: list[QueueItem], facts: QueueFacts | None = None) -> dict[str, list[str]]:
    return group_ids(fmt.order_queue(items, facts or QueueFacts()))


# ── the groups and their order ───────────────────────────────────────────────────────────────────


def test_groups_come_in_the_spec_order_and_empty_groups_are_left_out() -> None:
    groups = fmt.order_queue(
        [
            item("a", "DROPPED"), item("b", "MERGED"), item("c", "BLOCKED"), item("d", "OPEN"),
            item("e", "IN_PROGRESS"), item("f", "IN_REVIEW"), item("g", "APPROVED"),
        ],
        QueueFacts(),
    )  # fmt: skip

    assert keys(groups) == [
        "approved",
        "review",
        "working",
        "ready",
        "blocked",
        "merged",
        "dropped",
    ]
    assert [g.hidden for g in groups] == [False, False, False, False, False, True, True]


# ── approved: oldest approval first ──────────────────────────────────────────────────────────────


def test_a_phase_approved_just_now_sits_in_the_first_group_not_at_the_end() -> None:
    # p-009 has the newest id and the newest approval; p-002 was approved long ago. The approved
    # group is first, so p-009 comes before the ready phase p-001 (lower id, higher priority).
    facts = QueueFacts(
        requested={"p-009": Stamp(400.0, review=9), "p-002": Stamp(50.0, review=2)},
        decided={("p-009", 9): Stamp(500.0, review=9, verdict="approved"),
                 ("p-002", 2): Stamp(100.0, review=2, verdict="approved")},
    )  # fmt: skip
    items = [
        item("p-001", "OPEN", priority=1),
        item("p-002", "APPROVED"),
        item("p-009", "APPROVED"),
    ]

    groups = fmt.order_queue(items, facts)

    assert keys(groups) == ["approved", "ready"]
    assert group_ids(groups)["approved"] == ["p-002", "p-009"]


def test_approval_time_is_the_decision_of_the_current_review_only() -> None:
    # p-x was approved on review 1 (ts 10), then review 2 (ts 950) is the current one.
    facts = QueueFacts(
        requested={"p-x": Stamp(900.0, review=2), "p-y": Stamp(800.0, review=3)},
        decided={("p-x", 1): Stamp(10.0, review=1, verdict="approved"),
                 ("p-x", 2): Stamp(950.0, review=2, verdict="approved"),
                 ("p-y", 3): Stamp(500.0, review=3, verdict="approved")},
    )  # fmt: skip
    items = [item("p-x", "APPROVED"), item("p-y", "APPROVED")]

    assert ordered(items, facts)["approved"] == ["p-y", "p-x"]


def test_an_approved_phase_without_a_decision_event_sorts_after_the_dated_ones_by_id() -> None:
    facts = QueueFacts(decided={("p-b", 1): Stamp(50.0, review=1, verdict="approved")},
                       requested={"p-b": Stamp(40.0, review=1)})  # fmt: skip
    items = [item("p-a", "APPROVED"), item("p-b", "APPROVED"), item("p-c", "APPROVED")]

    assert ordered(items, facts)["approved"] == ["p-b", "p-a", "p-c"]


# ── review and changes requested: oldest request first ───────────────────────────────────────────


def test_review_group_sorts_by_request_time_with_changes_requested_included() -> None:
    facts = QueueFacts(requested={"r-1": Stamp(300.0, review=1), "r-2": Stamp(100.0, review=2),
                                  "r-3": Stamp(200.0, review=3)})  # fmt: skip
    items = [item("r-1", "IN_REVIEW"), item("r-2", "CHANGES_REQUESTED"), item("r-3", "IN_REVIEW")]

    groups = fmt.order_queue(items, facts)

    assert keys(groups) == ["review"]
    assert group_ids(groups)["review"] == ["r-2", "r-3", "r-1"]


# ── working: oldest start first ──────────────────────────────────────────────────────────────────


def test_working_sorts_by_start_time_and_a_phase_without_a_start_goes_last() -> None:
    facts = QueueFacts(started={"w-2": Stamp(50.0), "w-1": Stamp(80.0)})
    items = [item("w-1", "IN_PROGRESS"), item("w-2", "IN_PROGRESS"), item("w-3", "IN_PROGRESS")]

    assert ordered(items, facts)["working"] == ["w-2", "w-1", "w-3"]


# ── ready: priority, then unblocks, then id ──────────────────────────────────────────────────────


def test_ready_sorts_by_priority_then_by_unblocks_then_id() -> None:
    # c unblocks x and y (x -> y chain); a and d unblock nothing. b has priority 1.
    facts = QueueFacts(blocks=(("c", "x"), ("x", "y")))
    items = [item("a", "OPEN"), item("b", "OPEN", priority=1), item("c", "OPEN"),
             item("d", "OPEN"), item("x", "OPEN"), item("y", "OPEN")]  # fmt: skip

    assert ordered(items, facts)["ready"] == ["b", "c", "a", "d"]


def test_unblocks_counts_live_dependents_transitively_and_skips_merged_ones() -> None:
    # a -> one live dependent and three merged ones (count 1); b -> two live dependents (count 2).
    facts = QueueFacts(blocks=(("a", "a1"), ("a", "m1"), ("a", "m2"), ("a", "m3"),
                               ("b", "b1"), ("b1", "b2")))  # fmt: skip
    items = [
        item("a", "OPEN"),
        item("a1", "OPEN"),
        item("m1", "MERGED"),
        item("m2", "MERGED"),
        item("m3", "MERGED"),
        item("b", "OPEN"),
        item("b1", "OPEN"),
        item("b2", "OPEN"),
    ]

    assert ordered(items, facts)["ready"] == ["b", "a"]


def test_a_cycle_in_the_edges_terminates_and_counts_each_phase_once() -> None:
    # x -> y -> m -> x, with m merged: x is ready (its only blocker is merged), y waits for x.
    facts = QueueFacts(blocks=(("x", "y"), ("y", "m"), ("m", "x")))
    items = [item("x", "OPEN"), item("y", "OPEN"), item("m", "MERGED"), item("w", "OPEN")]

    result = ordered(items, facts)

    # x unblocks y, so x comes before w, although w sorts first by id
    assert result["blocked"] == ["y"]
    assert result["merged"] == ["m"]


# ── blocked: fewest pending blockers, then priority, then id ─────────────────────────────────────


def test_blocked_sorts_by_pending_blockers_then_priority_then_id() -> None:
    # u1 and u2 are live and ready; m is merged and d is dropped (neither counts as pending).
    facts = QueueFacts(blocks=(("u1", "b2"), ("u2", "b2"), ("u1", "b3"), ("m", "o"),
                               ("dropped", "b1")))  # fmt: skip
    items = [
        item("u1", "OPEN"), item("u2", "OPEN"), item("b1", "BLOCKED", priority=4),
        item("b2", "OPEN", priority=1), item("b3", "OPEN", priority=3),
        item("b4", "BLOCKED", priority=1), item("o", "OPEN"), item("m", "MERGED"),
        item("dropped", "DROPPED"),
    ]  # fmt: skip

    groups = ordered(items, facts)

    assert groups["blocked"] == ["b4", "b1", "b3", "b2"]
    assert groups["ready"] == ["u1", "u2", "o"]


def test_an_open_phase_with_a_pending_blocker_is_blocked_not_ready() -> None:
    facts = QueueFacts(blocks=(("up", "down"),))
    items = [item("up", "IN_PROGRESS"), item("down", "OPEN")]

    assert ordered(items, facts) == {"working": ["up"], "blocked": ["down"]}


# ── merged and dropped/abandoned: hidden by default ──────────────────────────────────────────────


def test_merged_sorts_by_the_most_recent_merge_first() -> None:
    facts = QueueFacts(
        requested={"m-1": Stamp(1.0, review=1), "m-2": Stamp(2.0, review=2)},
        decided={("m-1", 1): Stamp(100.0, review=1, verdict="merged"),
                 ("m-2", 2): Stamp(300.0, review=2, verdict="merged")},
        merge_confirmed={"m-3": Stamp(200.0)},
    )  # fmt: skip
    items = [item("m-1", "MERGED"), item("m-2", "MERGED"), item("m-3", "MERGED")]

    groups = fmt.order_queue(items, facts)

    assert group_ids(groups)["merged"] == ["m-2", "m-3", "m-1"]
    assert groups[0].hidden


def test_abandoned_and_dropped_share_one_hidden_group_in_core_order() -> None:
    items = [item("z-1", "DROPPED", priority=2), item("a-1", "ABANDONED", priority=1),
             item("a-2", "DROPPED", priority=2)]  # fmt: skip

    groups = fmt.order_queue(items, QueueFacts())

    assert keys(groups) == ["dropped"]
    assert [i.id for i in groups[0].items] == ["a-1", "a-2", "z-1"]
    assert groups[0].hidden


# ── every status of the core has exactly one group; an unknown one never raises ──────────────────


@pytest.mark.parametrize(
    ("status", "group"),
    [
        ("OPEN", "ready"), ("IN_PROGRESS", "working"), ("IN_REVIEW", "review"),
        ("CHANGES_REQUESTED", "review"), ("APPROVED", "approved"), ("BLOCKED", "blocked"),
        ("ABANDONED", "dropped"), ("MERGED", "merged"), ("DROPPED", "dropped"),
    ],
)  # fmt: skip
def test_each_core_status_maps_to_exactly_one_group(status: str, group: str) -> None:
    groups = fmt.order_queue([item("p", status)], QueueFacts())

    assert keys(groups) == [group]


def test_an_unknown_status_goes_to_the_last_visible_other_group_and_never_raises() -> None:
    items = [item("u-1", "SOMEDAY", priority=1), item("r-1", "APPROVED")]

    groups = fmt.order_queue(items, QueueFacts())

    assert keys(groups) == ["approved", "other"]
    assert groups[-1].hidden is False
    assert [i.id for i in groups[-1].items] == ["u-1"]


# ── the filter keeps the grouping ────────────────────────────────────────────────────────────────


def test_the_filter_keeps_the_groups_and_drops_the_empty_ones() -> None:
    items = [
        item("p-001", "OPEN", title="docs"),
        item("p-002", "APPROVED", title="auth"),
        item("p-010", "APPROVED", title="auth core"),
        item("p-006", "MERGED", title="ui"),
    ]
    groups = fmt.order_queue(items, QueueFacts())

    filtered = fmt.filter_groups(groups, "auth")

    assert [(g.key, [i.id for i in g.items]) for g in filtered] == [
        ("approved", ["p-002", "p-010"]),
    ]


def test_the_filter_uses_the_full_graph_for_the_order_not_only_the_matches() -> None:
    # The blocker u-1 does not match "b-", but it still makes b-2 blocked (not ready).
    facts = QueueFacts(blocks=(("u-1", "b-2"),))
    items = [item("u-1", "OPEN", title="ui"), item("b-2", "OPEN", title="core")]

    filtered = fmt.filter_groups(fmt.order_queue(items, facts), "b-")

    assert [(g.key, [i.id for i in g.items]) for g in filtered] == [("blocked", ["b-2"])]


# ── group headers ────────────────────────────────────────────────────────────────────────────────


def test_a_visible_header_has_its_label_and_count() -> None:
    header = fmt.group_header("approved", 2, hidden=False, show_hidden=False, wide=True,
                              ascii_only=False)  # fmt: skip

    assert header == "approved · 2"


def test_a_hidden_header_says_how_to_show_or_hide_it() -> None:
    hidden = fmt.group_header("merged", 3, hidden=True, show_hidden=False, wide=True,
                              ascii_only=False)  # fmt: skip
    shown = fmt.group_header("merged", 3, hidden=True, show_hidden=True, wide=True,
                             ascii_only=False)  # fmt: skip

    assert hidden == "merged · 3 (h to show)"
    assert shown == "merged · 3 (h to hide)"


def test_a_narrow_header_shortens_the_hint_and_ascii_uses_a_dash() -> None:
    narrow = fmt.group_header("merged", 3, hidden=True, show_hidden=False, wide=False,
                              ascii_only=False)  # fmt: skip
    ascii_form = fmt.group_header("merged", 3, hidden=True, show_hidden=False, wide=True,
                                  ascii_only=True)  # fmt: skip

    assert narrow == "merged · 3 (h)"
    assert ascii_form == "merged - 3 (h to show)"


# ── the one read behind the ordering ─────────────────────────────────────────────────────────────


def _event(db: Path, kind: str, ref: str, ts: float, data: dict[str, object]) -> None:
    con = core.open_db(db)
    try:
        con.execute(
            "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
            (ts, kind, "owner", ref, json.dumps(data)),
        )
        con.commit()
    finally:
        con.close()


def test_queue_facts_keep_the_latest_event_per_phase_and_review(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    con = core.open_db(db)
    try:
        for phase_id in ("q", "p"):
            core.upsert_phase(
                con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=phase_id,
                instructions="x", base_branch="main", touches=("**",),
                blocked_by=("q",) if phase_id == "p" else (), priority=2,
            )  # fmt: skip
    finally:
        con.close()
    _event(db, "phase_started", "p", 5.0, {"branch": "feat/p"})
    _event(db, "phase_started", "p", 7.0, {"branch": "feat/p"})
    _event(db, "review_requested", "p", 10.0, {"review": 1})
    _event(db, "review_decided", "p", 20.0, {"review": 1, "verdict": "changes_requested"})
    _event(db, "review_requested", "p", 30.0, {"review": 2})
    _event(db, "review_decided", "p", 40.0, {"review": 2, "verdict": "approved"})
    _event(db, "merge_confirmed", "q", 50.0, {"review": 3})

    facts = overview.queue_facts(overview.Project("alpha", "alpha", db, True, None))

    assert facts.started == {"p": Stamp(7.0)}
    assert facts.requested == {"p": Stamp(30.0, review=2)}
    assert facts.decided[("p", 1)] == Stamp(20.0, review=1, verdict="changes_requested")
    assert facts.decided[("p", 2)] == Stamp(40.0, review=2, verdict="approved")
    assert facts.merge_confirmed == {"q": Stamp(50.0, review=3)}
    assert facts.blocks == (("q", "p"),)


def test_queue_facts_of_a_database_without_events_or_for_no_database_are_empty(
    tmp_path: Path,
) -> None:
    empty = tmp_path / "none" / "state.db"
    assert overview.queue_facts(overview.Project("n", "n", empty, False, None)) == QueueFacts()
    bare = tmp_path / "bare.db"
    import sqlite3

    sqlite3.connect(bare).close()
    assert overview.queue_facts(overview.Project("b", "b", bare, True, None)) == QueueFacts()
