"""Every phase that becomes merged leaves exactly one `phase_merged` event, from every path, with
the date of the merge and never of the reviewed head."""

import json
import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bifrost import core, overview, pr, state_mirror
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_batch, merge_phase
from tests.conftest import commit_file, git, phase
from tests.test_merge_batch import PASSING, approved, integration

T0 = 1_000_000.0
HEAD_DATE = "2001-01-01T00:00:00+00:00"
MERGE_DATE = "2011-01-01T00:00:00+00:00"
MERGED_AT = 1_293_840_000.0  # MERGE_DATE
GH_DATE = "2021-01-01T00:00:00Z"
PR_URL = "https://github.com/o/r/pull/1"


def events(con: sqlite3.Connection) -> list[dict[str, Any]]:
    return [e for e in core.events_since(con, limit=500) if e["kind"] == "phase_merged"]


def ready(con, repo, monkeypatch) -> str:
    """Phase `a` APPROVED; its head is dated 2001. Returns the head."""
    phase(con, "a", touches=("a.txt",))
    monkeypatch.setenv("GIT_COMMITTER_DATE", HEAD_DATE)
    wt = approved(con, repo, "a")
    monkeypatch.setenv("GIT_COMMITTER_DATE", MERGE_DATE)
    integration(repo)
    return git(wt, "rev-parse", "HEAD")


def merged_by_owner(repo: Path) -> str:
    """The owner merges by hand and pushes. Returns the merge commit."""
    git(repo, "merge", "-q", "--no-ff", "-m", "by hand", "feat/t-a")
    git(repo, "push", "-q", "origin", "integ")
    return git(repo, "rev-parse", "HEAD")


def native(con, repo, head, monkeypatch, tmp_path):
    merge_phase(con, repo, Config(), "a")
    return con


def batch(con, repo, head, monkeypatch, tmp_path):
    merge_batch(con, repo, Config(merge=MergeCfg(checks=(PASSING,))), ["a"])
    return con


def submit_review(con, repo, head, monkeypatch, tmp_path):
    merged_by_owner(repo)
    review = con.execute("SELECT id FROM reviews").fetchone()[0]
    core.submit_review(con, repo, "c1", review, "merged", now=T0)
    return con


def mark_merged(con, repo, head, monkeypatch, tmp_path):
    core.mark_merged_by_owner(con, repo, "a", head)
    return con


def mark_merged_with_the_merge_commit(con, repo, head, monkeypatch, tmp_path):
    core.mark_merged_by_owner(con, repo, "a", git(repo, "rev-parse", "HEAD"))
    return con


def seed(con, repo, head, monkeypatch, tmp_path):
    row = {
        "id": "a", "plan": "t", "phase": "a", "slug": "a", "title": "Fase a",
        "instructions": "faça", "base_branch": "integ", "touches": ["a.txt"], "merged_sha": head,
    }  # fmt: skip
    core.seed(con, repo, [row])
    core.seed(con, repo, [row])
    return con


def pr_sync(con, repo, head, monkeypatch, tmp_path):
    con.execute("UPDATE phases SET pr_url=?, pr_sha=?", (PR_URL, head))
    payload = {
        "state": "MERGED", "mergeCommit": {"oid": "f" * 40}, "baseRefName": "integ",
        "mergedAt": GH_DATE,
    }  # fmt: skip

    def gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        assert "mergedAt" in args[-1]
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(pr, "_run_gh", gh)
    pr.sync_prs(con, repo)
    pr.sync_prs(con, repo)
    return con


def pr_manual(con, repo, head, monkeypatch, tmp_path):
    pr.mark_pr_merged(con, repo, "a")
    return con


def mirror(con, tmp_path: Path, *, existing: bool) -> sqlite3.Connection:
    file = tmp_path / "state.jsonl"
    other = core.open_db(tmp_path / "other.db")
    if existing:
        phase(other, "a", touches=("a.txt",))
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='a'")
    state_mirror.export_jsonl(con, file)
    state_mirror.import_jsonl(other, file)
    state_mirror.import_jsonl(other, file)
    return other


def import_insert(con, repo, head, monkeypatch, tmp_path):
    return mirror(con, tmp_path, existing=False)


def import_update(con, repo, head, monkeypatch, tmp_path):
    return mirror(con, tmp_path, existing=True)


Path_ = Callable[..., sqlite3.Connection]
PATHS: list[tuple[Path_, str, bool, float | None]] = [
    # path, via, whether the owner merged by hand first, date expected
    (native, "merge", False, MERGED_AT),
    (batch, "batch", False, MERGED_AT),
    (submit_review, "submit_review", False, MERGED_AT),
    (mark_merged, "mark_merged", True, MERGED_AT),
    (mark_merged_with_the_merge_commit, "mark_merged", True, MERGED_AT),
    (seed, "seed", True, MERGED_AT),
    (pr_sync, "pr_sync", False, 1_609_459_200.0),
    (pr_manual, "pr_manual", True, MERGED_AT),
    (import_insert, "state_import", False, None),
    (import_update, "state_import", False, None),
]


@pytest.mark.parametrize(
    ("run", "via", "by_hand", "date"), PATHS, ids=[p[0].__name__ for p in PATHS]
)
def test_every_path_leaves_one_event_with_the_date_of_the_merge(
    con, repo, tmp_path, monkeypatch, run, via, by_hand, date
):
    head = ready(con, repo, monkeypatch)
    if by_hand:
        merged_by_owner(repo)

    target = run(con, repo, head, monkeypatch, tmp_path)

    (event,) = events(target)
    assert event["ref"] == "a"
    assert event["data"]["via"] == via
    assert event["data"]["merged_at"] == date


def test_a_merge_with_no_merge_commit_has_an_unknown_date(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    git(repo, "merge", "-q", "--ff-only", "feat/t-a")
    git(repo, "push", "-q", "origin", "integ")

    core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con)[0]["data"]["merged_at"] is None


def test_a_reviewed_head_that_is_itself_a_merge_does_not_lend_its_date(con, repo, monkeypatch):
    phase(con, "a", touches=("**",))
    monkeypatch.setenv("GIT_COMMITTER_DATE", HEAD_DATE)
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = Path(data["worktree"])
    commit_file(wt, "a.txt")
    git(wt, "checkout", "-q", "-b", "side")
    commit_file(wt, "b.txt")
    git(wt, "checkout", "-q", "feat/t-a")
    git(wt, "merge", "-q", "--no-ff", "-m", "sync", "side")
    head = git(wt, "rev-parse", "HEAD")
    git(repo, "push", "-q", "origin", "feat/t-a:integ")  # fast-forward: no merge into the base

    core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con)[0]["data"]["merged_at"] is None


def test_a_merge_that_fails_to_commit_leaves_no_event(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    merged_by_owner(repo)
    con.execute(
        "CREATE TRIGGER fail AFTER INSERT ON events WHEN NEW.kind='phase_merged'"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con) == []
    assert con.execute("SELECT merged_sha FROM phases").fetchone()[0] is None


@pytest.mark.parametrize("column", ["merged_sha", "dropped_at"])
def test_an_open_review_of_a_closed_phase_is_not_offered_or_claimable(con, repo, column):
    phase(con, "a", touches=("a.txt",))
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    commit_file(Path(data["worktree"]), "a.txt")
    wt = Path(data["worktree"])
    review = core.request_review(con, wt, "g1", "r", "ok", now=T0)["review"]
    con.execute(f"UPDATE phases SET {column}='1'")

    assert core.list_pending(con, T0) == []
    assert core.claimable_reviews(con, "c1", T0) == []
    code = "PHASE_ALREADY_MERGED" if column == "merged_sha" else "PHASE_DROPPED"
    with pytest.raises(BifrostError) as claim:
        core.claim_review(con, "c1", review, T0)
    with pytest.raises(BifrostError) as ask:
        core.request_review(con, wt, "g1", "r", "ok", now=T0)
    assert claim.value.code == ask.value.code == code


def test_the_panel_reads_pending_reviews_only_with_the_closing_columns():
    needed = overview._PENDING_PHASE_COLUMNS  # pyright: ignore[reportPrivateUsage]

    assert {"merged_sha", "dropped_at"} <= needed


def committed_at(monkeypatch, year: int) -> None:
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{year}-01-01T00:00:00+00:00")


def test_a_merge_made_inside_another_branch_does_not_give_the_date(con, repo, monkeypatch):
    """A stacked child merged its parent's head before the parent reached the base."""
    head = ready(con, repo, monkeypatch)
    committed_at(monkeypatch, 2005)
    git(repo, "checkout", "-q", "-b", "child", "integ")
    commit_file(repo, "c.txt")
    git(repo, "merge", "-q", "--no-ff", "-m", "sync parent", head)
    git(repo, "checkout", "-q", "integ")
    committed_at(monkeypatch, 2011)
    merged_by_owner(repo)
    committed_at(monkeypatch, 2015)
    git(repo, "merge", "-q", "--no-ff", "-m", "child", "child")
    git(repo, "push", "-q", "origin", "integ")

    core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con)[0]["data"]["merged_at"] == MERGED_AT


def test_a_reverted_merge_does_not_give_the_date(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    first = merged_by_owner(repo)
    git(repo, "revert", "--no-edit", "-m", "1", first)
    git(repo, "push", "-q", "origin", "integ")

    core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con)[0]["data"]["merged_at"] is None


def test_a_merge_that_fails_after_the_event_takes_the_event_back(con, repo, monkeypatch):
    ready(con, repo, monkeypatch)
    con.execute(
        "CREATE TRIGGER fail AFTER INSERT ON events WHEN NEW.kind='review_decided'"
        " BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        merge_phase(con, repo, Config(), "a")

    assert events(con) == []
    assert con.execute("SELECT merged_sha FROM phases").fetchone()[0] is None


def test_the_two_events_of_a_verdict_share_its_time(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    submit_review(con, repo, head, monkeypatch, None)

    stamps = {e["ts"] for e in core.events_since(con) if e["kind"] == "phase_merged"}

    assert stamps == {T0}


def bad_date_on_base(repo: Path, committer_date: str) -> None:
    """Puts on the base a commit whose committer date git cannot read back."""
    git(repo, "checkout", "-q", "integ")
    raw = (
        f"tree {git(repo, 'rev-parse', 'HEAD^{tree}')}\n"
        f"parent {git(repo, 'rev-parse', 'HEAD')}\n"
        "author t <t@t> 1 +0000\n"
        f"committer t <t@t> {committer_date}\n\nbad date\n"
    )
    command = ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"]
    command.append("--literally")
    sha = subprocess.run(command, input=raw, capture_output=True, text=True, check=True).stdout
    git(repo, "reset", "-q", "--hard", sha.strip())
    git(repo, "push", "-q", "origin", "integ")


@pytest.mark.parametrize("committer_date", ["abc +0000", "", "-1 +0000"])
@pytest.mark.parametrize("run", [native, batch], ids=["merge", "batch"])
def test_an_unreadable_date_never_stops_the_record(
    con, repo, tmp_path, monkeypatch, run, committer_date
):
    head = ready(con, repo, monkeypatch)
    bad_date_on_base(repo, committer_date)

    run(con, repo, head, monkeypatch, tmp_path)

    assert core.phase_status(con, "a") == "MERGED"
    (event,) = events(con)
    assert event["data"]["merged_at"] in (None, MERGED_AT)


def test_a_merge_commit_outside_the_base_line_is_not_the_merge(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    git(repo, "checkout", "-q", "-b", "side", "integ")
    commit_file(repo, "s.txt")
    git(repo, "checkout", "-q", "-b", "side2", "integ")
    git(repo, "merge", "-q", "--no-ff", "-m", "inside", "side")
    inside = git(repo, "rev-parse", "HEAD")
    commit_file(repo, "s2.txt")  # so `inside` is not the head the base merges
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "-q", "--no-ff", "-m", "side2", "side2")
    git(repo, "push", "-q", "origin", "integ")
    assert inside != head

    core.mark_merged_by_owner(con, repo, "a", inside)

    assert events(con)[0]["data"]["merged_at"] is None


def test_a_reviewed_head_is_known_even_after_its_branch_moved(con, repo, monkeypatch):
    head = ready(con, repo, monkeypatch)
    wt = Path(con.execute("SELECT worktree FROM phases").fetchone()[0])
    git(wt, "checkout", "-q", "-b", "side")
    commit_file(wt, "b.txt")
    git(wt, "checkout", "-q", "feat/t-a")
    git(wt, "merge", "-q", "--no-ff", "-m", "sync", "side")
    head = git(wt, "rev-parse", "HEAD")
    con.execute("UPDATE reviews SET head_sha=?", (head,))
    commit_file(wt, "later.txt")  # the branch tip is not the reviewed head any more
    git(repo, "merge", "-q", "--ff-only", head)
    git(repo, "push", "-q", "origin", "integ")

    core.mark_merged_by_owner(con, repo, "a", head)

    assert events(con)[0]["data"]["merged_at"] is None
