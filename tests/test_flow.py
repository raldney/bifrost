"""`flow.flow_stats`: where the time of a plan goes, checked against numbers worked out by hand."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bifrost import cli, core, flow, merge
from bifrost.config import Config, MergeCfg
from tests.conftest import commit_file, git, phase

T0 = datetime(2026, 12, 28, tzinfo=UTC).timestamp()  # Monday of ISO week 2026-W53
WEEK = 7 * 86400
SMALL = "1 file changed, 50 insertions(+), 10 deletions(-)"  # 60 lines
LARGE = "2 arquivos modificados, 300 inserções(+), 150 remoções(-)"  # 450 lines


def event(con, kind, ref, ts, agent="g1", **data):
    con.execute(
        "INSERT INTO events (ts, kind, agent, ref, data) VALUES (?,?,?,?,?)",
        (ts, kind, agent, ref, json.dumps(data)),
    )


def review(con, ref, stat, lines=None, status="DONE"):
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
        " changed_files, commits, stat, changed_lines, status, verdict, created_at)"
        # with a verdict: a phase holds one open review
        " VALUES (?, 'g1', 'h', '', '', '[]', 1, ?, ?, ?, 'approved', ?)",
        (ref, stat, lines, status, T0),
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
    event(con, "phase_started", "g", T0 + 150, "g2")  # a takeover: the first start counts
    decided(con, "g", T0 + 210, "approved")
    decided(con, "g", T0 + 220, "changes_requested", core.SYSTEM_REVIEWER)
    event(con, "review_requested", "g", T0 + 230)
    decided(con, "g", T0 + 250, "approved")  # the last approval counts
    merged(con, "g", T0 + 350, T0 + 350)
    decided(con, "g", T0 + 360, "merged")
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
            "rounds_per_phase": {"n": 3, "mean": 1.67, "median": 2},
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


def test_the_size_is_of_the_first_reviewed_round_and_the_stored_count_wins(con):
    phase(con, "a")
    event(con, "phase_started", "a", T0)
    review(con, "a", SMALL, lines=50, status="SUPERSEDED")
    review(con, "a", SMALL, lines=500)  # the text says 60 lines
    event(con, "review_requested", "a", T0 + 10)
    decided(con, "a", T0 + 100, "approved")
    merged(con, "a", T0 + 120, T0 + 120)
    sizes = flow.flow_stats(con)["t"]["returns_by_first_review_size"]
    assert [sizes[s]["phases"] for s in flow.SIZES] == [0, 0, 1]


@pytest.mark.parametrize("missing", ["phase_started", "review_requested"])
def test_an_approved_phase_missing_a_stage_time_is_not_measured(con, missing):
    phase(con, "a")
    for kind in {"phase_started", "review_requested"} - {missing}:
        event(con, kind, "a", T0)
    decided(con, "a", T0 + 100, "approved")
    merged(con, "a", T0 + 120, T0 + 120)
    stats = flow.flow_stats(con)["t"]
    assert stats["measured"] == 0 and stats["apart"]["no_stage_times"] == 1


def test_an_event_without_a_verdict_is_no_round(con):
    phase(con, "a")
    event(con, "phase_started", "a", T0)
    event(con, "review_requested", "a", T0 + 10)
    event(con, "review_decided", "a", T0 + 50)
    decided(con, "a", T0 + 100, "approved")
    merged(con, "a", T0 + 120, T0 + 120)
    assert flow.flow_stats(con)["t"]["rounds_per_phase"]["mean"] == 1


def test_a_phase_merged_and_then_dropped_still_counts(con):
    phase(con, "a")
    merged(con, "a", T0, T0)
    con.execute("UPDATE phases SET dropped_at=?", (T0,))
    assert flow.flow_stats(con)["t"]["merged"] == 1


def test_a_phase_that_went_through_the_real_flow_is_measured(con, repo, tmp_path):
    phase(con, "a")
    wt = Path(core.start_phase(con, repo, "g1", "a")["worktree"])
    commit_file(wt, "a.txt")
    review_id = core.request_review(con, wt, "g1", "r", "ok")["review"]
    core.claim_review(con, "c1", review_id)
    core.submit_review(con, repo, "c1", review_id, "approved")
    checkout = tmp_path / "integration"
    git(repo, "worktree", "add", "-q", str(checkout), "integ")
    merge.merge_phase(con, repo, Config(merge=MergeCfg(worktree=checkout)), "a")
    stats = flow.flow_stats(con)["t"]
    assert stats["measured"] == 1 and stats["apart"]["outside_flow"] == 0
    assert stats["returns_by_first_review_size"]["small"]["phases"] == 1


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


@pytest.mark.parametrize(
    ("lines", "bucket"), [(100, "small"), (101, "medium"), (400, "medium"), (401, "large")]
)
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
