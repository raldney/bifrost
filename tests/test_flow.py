"""`flow.flow_stats`: where the time of a plan goes, checked against numbers worked out by hand."""

import json
from datetime import UTC, datetime

import pytest

from bifrost import cli, core, flow
from tests.conftest import phase

T0 = datetime(2026, 12, 28, tzinfo=UTC).timestamp()  # Monday of ISO week 2026-W53
WEEK = 7 * 86400
SMALL = "1 file changed, 50 insertions(+), 10 deletions(-)"  # 60 lines
LARGE = "2 arquivos modificados, 300 inserções(+), 150 remoções(-)"  # 450 lines


def event(con, kind, ref, ts, agent="g1", **data):
    con.execute(
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (ts, kind, agent, ref, json.dumps(data)),
    )


def review(con, ref, stat):
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
        " changed_files, commits, stat, verdict, created_at)"
        " VALUES (?, 'g1', 'h', '', '', '[]', 1, ?, 'approved', ?)",  # closed: one open a phase
        (ref, stat, T0),
    )


def decided(con, ref, ts, verdict, agent="c1"):
    event(con, "review_decided", ref, ts, agent, verdict=verdict)


def merged(con, ref, ts, merged_at, via="submit_review"):
    con.execute("UPDATE phases SET merged_sha='s' WHERE id=?", (ref,))
    event(con, "phase_merged", ref, ts, via=via, sha="s", merged_at=merged_at)


@pytest.fixture
def worked(con):
    for name in "abcdefgh":
        phase(con, name)
    # a: one return, then approved; 100 s to review, 600 s from approval to merge
    event(con, "phase_started", "a", T0)
    review(con, "a", SMALL)
    review(con, "a", LARGE)  # the second round: its size does not count
    event(con, "review_requested", "a", T0 + 100)
    decided(con, "a", T0 + 200, "changes_requested")
    event(con, "review_requested", "a", T0 + 300)
    decided(con, "a", T0 + 400, "approved")
    merged(con, "a", T0 + 1000, T0 + 1000)
    # b: approved at once, merged the week after; 300 s and 200 s
    event(con, "phase_started", "b", T0)
    review(con, "b", LARGE)
    event(con, "review_requested", "b", T0 + 300)
    decided(con, "b", T0 + WEEK, "approved")
    merged(con, "b", T0 + WEEK + 200, T0 + WEEK + 200)
    # c: the whole flow, but git did not give the merge date
    event(con, "phase_started", "c", T0)
    review(con, "c", SMALL)
    event(con, "review_requested", "c", T0 + 999)
    decided(con, "c", T0 + 1000, "approved")
    merged(con, "c", T0 + 1100, None)
    # d: recorded by `mark-merged`, with events of an earlier attempt
    event(con, "phase_started", "d", T0)
    event(con, "review_requested", "d", T0 + 5000)
    merged(con, "d", T0 + 20, T0 + 10, via="mark_merged")
    # e: merged before there were events
    con.execute("UPDATE phases SET merged_sha='s' WHERE id='e'")
    # f: still in review
    event(con, "phase_started", "f", T0)
    review(con, "f", SMALL)
    event(con, "review_requested", "f", T0 + 7000)
    # g: an unreadable size and a merge conflict, which is not a round; 200 s and 100 s
    event(con, "phase_started", "g", T0)
    review(con, "g", "")
    event(con, "review_requested", "g", T0 + 200)
    decided(con, "g", T0 + 250, "approved")
    decided(con, "g", T0 + 260, "changes_requested", core.SYSTEM_REVIEWER)
    merged(con, "g", T0 + 350, T0 + 350)
    # h: a merge date, but nothing about its start
    merged(con, "h", T0 + 30, T0 + 30)
    return con


def test_flow_numbers_match_the_hand_worked_fixture(worked):
    assert flow.flow_stats(worked) == {
        "t": {
            "phases": 8,
            "merged": 7,
            "measured": 3,  # a, b, g
            "start_to_first_review_s": {"n": 3, "mean": 200.0, "median": 200},
            "rounds_per_phase": {"n": 3, "mean": 1.33, "median": 1},
            "approval_to_merge_s": {"n": 3, "mean": 300.0, "median": 200},
            "merged_per_week": {"2026-W53": 4, "2027-W01": 1},  # a, d, g, h; b
            "returns_by_first_review_size": {
                "small": {"phases": 1, "returns": 1, "per_phase": 1.0},
                "medium": {"phases": 0, "returns": 0, "per_phase": None},
                "large": {"phases": 1, "returns": 0, "per_phase": 0.0},
            },
            "apart": {
                "outside_flow": 1,  # d
                "unknown_merge_date": 2,  # c, e
                "no_stage_times": 1,  # h
                "unreadable_size": 1,  # g
                "merged_before_approval": 0,
            },
        }
    }


@pytest.mark.parametrize(("merged_at", "n", "apart"), [(99.5, 1, 0), (38.0, 0, 1)])
def test_a_merge_older_than_the_approval_is_not_a_wait_of_zero(con, merged_at, n, apart):
    phase(con, "a")
    event(con, "phase_started", "a", T0)
    review(con, "a", SMALL)
    event(con, "review_requested", "a", T0 + 10)
    decided(con, "a", T0 + 100, "approved")
    merged(con, "a", T0 + 120, T0 + merged_at)
    stats = flow.flow_stats(con)["t"]
    assert stats["approval_to_merge_s"]["n"] == n and stats["measured"] == 1
    assert stats["apart"]["merged_before_approval"] == apart


def test_a_plan_with_nothing_merged_has_no_averages(con):
    phase(con, "a")
    stats = flow.flow_stats(con)["t"]
    assert stats["approval_to_merge_s"] == {"n": 0, "mean": None, "median": None}
    assert stats["merged_per_week"] == {} and stats["measured"] == 0


def test_no_phases_and_dropped_phases_are_no_plan(con):
    assert flow.flow_stats(con) == {}
    phase(con, "a")
    con.execute("UPDATE phases SET dropped_at=?", (T0,))
    assert flow.flow_stats(con) == {}


@pytest.mark.parametrize(
    ("stat", "lines"),
    [
        (SMALL, 60),
        (LARGE, 450),
        ("1 file changed, 1 insertion(+)", 1),
        ("3 files changed, 7 deletions(-)", 7),
        ("", None),
        ("nonsense", None),
    ],
)
def test_old_stat_text_is_read_tolerantly(stat, lines):
    assert flow.changed_lines(stat) == lines


@pytest.mark.parametrize(("lines", "bucket"), [(100, "small"), (101, "medium"), (401, "large")])
def test_size_bucket_edges(lines, bucket):
    assert flow.size_bucket(lines) == bucket


def test_cli_stats_prints_the_agents_and_the_flow(worked, repo, tmp_path, capsys):
    before = core.stats(worked)
    db = tmp_path / "estado" / "state.db"
    assert cli.main(["--repo", str(repo), "--db", str(db), "stats"]) == 0
    text = capsys.readouterr().out
    assert "ret/phase" in text  # the agent table, as before
    assert "flow of plan t" in text and "approval -> merge" in text and "2026-W53: 4" in text
    assert core.stats(worked) == before


def test_cli_stats_without_phases(con, repo, tmp_path, capsys):
    db = tmp_path / "estado" / "state.db"
    assert cli.main(["--repo", str(repo), "--db", str(db), "stats"]) == 0
    assert "flow of plan" not in capsys.readouterr().out
