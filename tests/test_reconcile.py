"""`reconcile`: the report writes nothing; apply records only what git proves and nothing changed
since the report."""

import signal
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from bifrost import core, reconcile
from tests.conftest import commit_file, git

T0 = 1_000_000.0
MERGE_DATE = "2011-01-01T00:00:00+00:00"
MERGED_AT = 1_293_840_000.0


def register(con, phase_id: str, *, base: str = "integ", blocked_by=()) -> None:
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=phase_id, instructions="x",
        base_branch=base, branch=f"feat/{phase_id}", touches=(f"{phase_id}.txt",),
        blocked_by=blocked_by,
    )  # fmt: skip


def branch_with_work(repo: Path, phase_id: str, base: str = "integ") -> None:
    git(repo, "checkout", "-q", "-b", f"feat/{phase_id}", base)
    commit_file(repo, f"{phase_id}.txt")
    git(repo, "checkout", "-q", base)


def merge_in_git(repo: Path, phase_id: str, base: str = "integ") -> str:
    """Merged and pushed the way `bifrost merge` writes it, unknown to the database."""
    git(repo, "checkout", "-q", base)
    subject = f"merge: {phase_id} Title (feat/{phase_id} -> {base})"
    git(repo, "merge", "-q", "--no-ff", "-m", subject, f"feat/{phase_id}")
    git(repo, "push", "-q", "origin", base)
    return git(repo, "rev-parse", "HEAD")


def delivered(con, repo, phase_id: str, base: str = "integ", **kw: Any) -> str:
    register(con, phase_id, base=base, **kw)
    branch_with_work(repo, phase_id, base)
    return merge_in_git(repo, phase_id, base)


def by_phase(con, repo, now: float = T0) -> dict[str, reconcile.Item]:
    return {i.phase: i for i in reconcile.report(con, repo, now)}


def apply(con, repo, items=None, now: float = T0) -> reconcile.Applied:
    wanted = list(items) if items is not None else reconcile.report(con, repo, now)
    return reconcile.apply(con, repo, [i for i in wanted if i.recordable], now)


def status(con, phase_id: str, now: float = T0) -> str:
    return core.phase_status(con, phase_id, now)


def merged_events(con) -> list[dict[str, Any]]:
    return [e for e in core.events_since(con, limit=500) if e["kind"] == "phase_merged"]


@pytest.fixture(autouse=True)
def merge_dates(monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", MERGE_DATE)


@pytest.fixture
def extractor(con, repo) -> list[str]:
    """Phases merged in git and OPEN (one ABANDONED) in the database, with no review."""
    ids = ["aud-1", "aud-10", "aud-2", "aud-e27"]
    delivered(con, repo, "aud-1")
    delivered(con, repo, "aud-10")
    delivered(con, repo, "aud-2", blocked_by=("aud-1",))
    delivered(con, repo, "aud-e27", blocked_by=("aud-2",))
    con.execute("UPDATE phases SET started=1, claimed_by='g9', lease_until=1 WHERE id='aud-e27'")
    return ids


def test_every_merged_phase_is_reported_and_after_apply_none_is_offered(con, repo, extractor):
    items = by_phase(con, repo)

    assert sorted(items) == sorted(extractor)
    assert all(i.recordable for i in items.values())
    done = apply(con, repo, items.values())
    assert sorted(done.recorded) == sorted(extractor) and done.skipped == []
    assert core.ready_work(con, "g1", T0)["queue"] == []
    events = merged_events(con)
    assert sorted(e["ref"] for e in events) == sorted(extractor)
    assert {(e["data"]["via"], e["data"]["merged_at"]) for e in events} == {
        ("reconcile", MERGED_AT)
    }


def test_the_report_leaves_the_database_byte_for_byte(con, repo, extractor, tmp_path):
    files = [tmp_path / "estado" / name for name in ("state.db", "state.db-wal")]
    before = [f.read_bytes() for f in files]
    readonly = sqlite3.connect(f"file:{files[0]}?mode=ro", uri=True, isolation_level=None)
    readonly.row_factory = sqlite3.Row

    assert len(reconcile.report(readonly, repo, T0)) == len(extractor)

    readonly.close()
    assert [f.read_bytes() for f in files] == before


def test_applying_twice_changes_nothing_the_second_time(con, repo, extractor):
    items = reconcile.report(con, repo, T0)
    apply(con, repo, items)
    before = list(con.iterdump())

    again = apply(con, repo, items)

    assert again.recorded == [] and len(again.skipped) == len(extractor)
    assert list(con.iterdump()) == before
    assert reconcile.report(con, repo, T0) == []


@pytest.mark.parametrize("session", [True, False], ids=["with session", "without"])
def test_a_phase_started_after_the_report_is_not_recorded(con, repo, session):
    delivered(con, repo, "a")
    items = reconcile.report(con, repo, T0)
    own = core.agent_connect(con, "g1", pid=9**8, now=T0) if session else None
    core.start_phase(con, repo, "g1", "a", now=T0, fetch=False, session=own)

    done = apply(con, repo, items)

    assert done.recorded == [] and [p for p, _ in done.skipped] == ["a"]
    assert status(con, "a") == "IN_PROGRESS"


def in_progress(con, repo, pid: int) -> None:
    delivered(con, repo, "a")
    session = core.agent_connect(con, "g1", pid=pid, now=T0)
    con.execute(
        "UPDATE phases SET started=1, claimed_by='g1', claimed_session=?, lease_until=?",
        (session, T0 + 100),
    )
    con.execute("UPDATE agents SET ended_at=? WHERE session=?", (T0, session))  # silent


def test_a_silent_session_with_a_live_process_keeps_its_phase(con, repo):
    import os

    in_progress(con, repo, os.getpid())

    item = by_phase(con, repo)["a"]

    assert not item.recordable and item.reason == "session_alive"


def test_a_dead_session_does_not_hold_a_phase_already_merged(con, repo):
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    in_progress(con, repo, dead.pid)

    assert apply(con, repo).recorded == ["a"]


@pytest.mark.parametrize("where", ["local", "origin"])
def test_work_outside_the_base_refuses_a_phase_in_progress(con, repo, where):
    delivered(con, repo, "a")
    con.execute("UPDATE phases SET started=1, claimed_by='g1', lease_until=?", (T0 + 100,))
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "more.txt")
    if where == "origin":
        git(repo, "push", "-q", "origin", "feat/a")
        git(repo, "reset", "-q", "--hard", "HEAD~1")
    git(repo, "checkout", "-q", "integ")

    item = by_phase(con, repo)["a"]

    assert not item.recordable and item.reason == "branch_ahead"


def test_commits_that_appear_after_the_report_stop_the_record(con, repo):
    delivered(con, repo, "a")
    con.execute("UPDATE phases SET started=1, claimed_by='g1', lease_until=?", (T0 + 100,))
    items = reconcile.report(con, repo, T0)
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "more.txt")
    git(repo, "checkout", "-q", "integ")

    assert apply(con, repo, items).recorded == []


def test_a_merge_reverted_after_the_report_is_not_recorded(con, repo):
    merge = delivered(con, repo, "a")
    items = reconcile.report(con, repo, T0)
    git(repo, "revert", "--no-edit", "-m", "1", merge)
    git(repo, "push", "-q", "origin", "integ")

    done = apply(con, repo, items)

    assert done.recorded == [] and status(con, "a") == "OPEN"


def test_a_phase_with_a_pull_request_is_listed_and_never_recorded(con, repo):
    delivered(con, repo, "a")
    con.execute("UPDATE phases SET pr_url='https://github.com/o/r/pull/1'")

    item = by_phase(con, repo)["a"]

    assert not item.recordable and item.reason == "has_pull_request"
    assert reconcile.apply(con, repo, [item], T0).recorded == []


def test_work_that_never_reached_the_base_is_not_proven(con, repo):
    register(con, "a")
    branch_with_work(repo, "a")
    register(con, "b", base="gone")

    items = by_phase(con, repo)

    assert items["a"].reason == "not_found" and items["b"].reason == "base_missing"


def test_an_unreadable_date_leaves_only_its_base_unproven(con, repo):
    delivered(con, repo, "a")
    delivered(con, repo, "m", base="main")
    git(repo, "checkout", "-q", "integ")
    raw = (
        f"tree {git(repo, 'rev-parse', 'HEAD^{tree}')}\n"
        f"parent {git(repo, 'rev-parse', 'HEAD')}\n"
        "author t <t@t> 1 +0000\ncommitter t <t@t> abc +0000\n\nbad date\n"
    )
    command = ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"]
    command.append("--literally")
    bad = subprocess.run(command, input=raw, capture_output=True, text=True, check=True).stdout
    git(repo, "reset", "-q", "--hard", bad.strip())
    git(repo, "push", "-q", "origin", "integ")

    items = by_phase(con, repo)

    assert items["a"].reason == "history_unreadable" and not items["a"].recordable
    assert apply(con, repo).recorded == ["m"]


def reviewed(con, repo, phase_id: str, verdict: str | None, head: str = "") -> None:
    head = head or git(repo, "rev-parse", f"feat/{phase_id}")
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, verdict, created_at) VALUES (?, 'g1', ?, 's', 't', '[]', 1, ?, ?)",
        (phase_id, head, verdict, T0),
    )


def test_an_open_review_is_closed_with_the_record(con, repo):
    delivered(con, repo, "a")
    reviewed(con, repo, "a", None)

    assert apply(con, repo).recorded == ["a"]

    assert con.execute("SELECT verdict FROM reviews").fetchone()[0] == "superseded"


@pytest.mark.parametrize(("verdict", "method"), [("approved", "head"), (None, "subject")])
def test_the_head_proof_is_used_only_for_an_approved_review(con, repo, verdict, method):
    delivered(con, repo, "a")
    reviewed(con, repo, "a", verdict)

    proof = by_phase(con, repo)["a"].proof

    assert proof is not None and proof.method == method


def test_an_approved_head_missing_from_the_merge_is_not_recorded(con, repo):
    delivered(con, repo, "a")
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "second-round.txt")
    reviewed(con, repo, "a", "approved")
    git(repo, "checkout", "-q", "integ")

    item = by_phase(con, repo)["a"]

    assert not item.recordable and item.reason == "reviewed_head_not_merged"


def test_a_stacked_row_with_the_parents_branch_as_base_is_proven_on_the_root(con, repo):
    delivered(con, repo, "a")
    delivered(con, repo, "b")
    con.execute("UPDATE phases SET stacked_on='a', base_branch='feat/a' WHERE id='b'")

    item = by_phase(con, repo)["b"]

    assert item.base == "integ" and item.recordable


def test_another_merge_than_the_one_confirmed_is_not_recorded(con, repo):
    """The base was rewritten between the report and the apply."""
    delivered(con, repo, "a")
    items = reconcile.report(con, repo, T0)
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    git(repo, "merge", "-q", "--no-ff", "-m", "redone (feat/a -> integ)", "feat/a")
    git(repo, "push", "-q", "--force", "origin", "integ")

    done = apply(con, repo, items)

    assert done.recorded == [] and "merge that proves it changed" in done.skipped[0][1]


def second_round(con, repo, verdict: str | None, **columns: Any) -> None:
    """Merged once in git, then one more commit on the branch and a review of it."""
    delivered(con, repo, "a")
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "second-round.txt")
    reviewed(con, repo, "a", verdict)
    git(repo, "checkout", "-q", "integ")
    for name, value in columns.items():
        con.execute(f"UPDATE reviews SET {name}=?", (value,))


@pytest.mark.parametrize(
    ("verdict", "columns"),
    [
        (None, {}),
        (None, {"status": "CLAIMED", "claimed_by": "c1", "claim_until": T0 + 100}),
        ("changes_requested", {}),
        ("blocked", {}),
    ],
    ids=["pending", "claimed", "changes_requested", "blocked"],
)
def test_a_reviewed_head_outside_the_merge_is_not_recorded(con, repo, verdict, columns):
    second_round(con, repo, verdict, **columns)

    item = by_phase(con, repo)["a"]

    assert not item.recordable and item.reason == "reviewed_head_not_merged"
    assert reconcile.apply(con, repo, [item], T0).recorded == []
    assert con.execute("SELECT verdict FROM reviews").fetchone()[0] == verdict


def test_a_superseded_review_does_not_hide_or_replace_the_one_before_it(con, repo):
    second_round(con, repo, "changes_requested")
    reviewed(con, repo, "a", "superseded", head=git(repo, "rev-parse", "feat/a~1"))

    assert by_phase(con, repo)["a"].reason == "reviewed_head_not_merged"


def test_the_item_says_that_the_branch_has_work_the_base_lacks(con, repo):
    delivered(con, repo, "a")
    delivered(con, repo, "b")
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "more.txt")
    git(repo, "checkout", "-q", "integ")

    items = by_phase(con, repo)

    assert items["a"].recordable and items["a"].ahead and "feat/a" in items["a"].detail
    assert not items["b"].ahead and items["b"].detail == ""


def test_work_that_appears_after_the_report_on_an_open_phase_stops_the_record(con, repo):
    delivered(con, repo, "a")
    items = reconcile.report(con, repo, T0)
    git(repo, "checkout", "-q", "feat/a")
    commit_file(repo, "more.txt")
    git(repo, "checkout", "-q", "integ")

    assert apply(con, repo, items).recorded == []


def test_rows_stacked_on_each_other_do_not_loop(con, repo):
    register(con, "a", base="feat/b")
    register(con, "b", base="feat/a")
    con.execute("UPDATE phases SET stacked_on='b' WHERE id='a'")
    con.execute("UPDATE phases SET stacked_on='a' WHERE id='b'")

    def looped(*_: object) -> None:
        raise AssertionError("the walk up the stack did not stop")

    previous = signal.signal(signal.SIGALRM, looped)
    signal.alarm(5)
    try:
        items = by_phase(con, repo)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    assert {i.reason for i in items.values()} == {"base_missing"}


def test_a_phase_dropped_after_the_report_is_skipped_as_dropped(con, repo):
    delivered(con, repo, "a")
    items = reconcile.report(con, repo, T0)
    con.execute("UPDATE phases SET dropped_at=?", (T0,))

    done = apply(con, repo, items)

    assert done.recorded == [] and "dropped" in done.skipped[0][1]
