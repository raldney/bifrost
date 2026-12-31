"""`merge --queue` and `--queue --batch`: the combined result is tested, the phase that breaks it
goes back to its author, and what holds the queue shows in `bifrost stats`."""

import json
import sys
from pathlib import Path

import pytest

from bifrost import cli, core, merge
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_batch, merge_phase
from tests import test_native_merge
from tests.conftest import commit_file, git, phase
from tests.test_native_merge import cfg as merge_cfg

T0 = 1_000_000.0
built = test_native_merge.built  # fixture: an APPROVED phase and an integration checkout


def stacked(con, phase_id, parent, **kw):
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=phase_id, instructions="x",
        base_branch="integ", touches=(f"{phase_id}.txt",), stack_on=parent, **kw,
    )  # fmt: skip


def approved(con, repo, phase_id, content="x\n", **kw):
    """Starts `phase_id` (author `g-<id>`), commits `<id>.txt` and gets it APPROVED."""
    agent = f"g-{phase_id}"
    data = core.start_phase(con, repo, agent, phase_id, now=T0, **kw)
    wt = Path(data["worktree"])
    commit_file(wt, f"{phase_id}.txt", content)
    r = core.request_review(con, wt, agent, "summary", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    return wt


PASSING = f"{sys.executable} -c pass"


def with_check(repo):
    """The CLI reads the config from disk; `--batch` needs a check there."""
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(f"[merge]\nchecks = [{json.dumps(PASSING)}]\n")


def integration(repo):
    """The repository is its own integration checkout: on `integ`, worktrees ignored."""
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n.bifrost/\n")
    git(repo, "checkout", "-q", "integ")


def three_approved(con, repo, contents=("x\n", "x\n", "x\n")):
    for name, content in zip("abc", contents, strict=True):
        phase(con, name, touches=(f"{name}.txt",))
        approved(con, repo, name, content, config=Config(max_agents=5))
    integration(repo)


def statuses(con, ids="abc"):
    return [core.phase_status(con, x) for x in ids]


def checks(tmp_path, body=None):
    """`[merge].checks` = a script run in the integration checkout."""
    body = body or "raise SystemExit(0)\n"  # --batch needs a check
    script = tmp_path / "check.py"
    script.write_text(body)
    return Config(merge=MergeCfg(checks=(f"{sys.executable} {script}",)))


QUEBRA = (
    "import pathlib, sys\n"
    "bad = [p.name for p in pathlib.Path('.').glob('*.txt') if 'QUEBRA' in p.read_text()]\n"
    "print('broken by', bad)\nsys.exit(1 if bad else 0)\n"
)
TOGETHER = (
    "import pathlib, sys\n"
    "sys.exit(1 if pathlib.Path('a.txt').exists() and pathlib.Path('b.txt').exists() else 0)\n"
)


# ── a conflict goes back to the author ───────────────────────────────────────────────────────


def test_merge_conflict_hands_the_phase_back_to_its_author(built, repo):
    con, _, wt, integration_checkout, first = built
    commit_file(integration_checkout, "a.txt", "outra coisa\n", "conflita")
    git(integration_checkout, "push", "-q", "origin", "staging")
    with pytest.raises(BifrostError, match="went back to g1") as e:
        merge_phase(con, repo, merge_cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_CONFLICT"
    assert core.phase_status(con, "cancel-1.1") == "CHANGES_REQUESTED"
    verdict = core.inbox(con, "g1")[-1]
    assert verdict["verdict"] == "changes_requested" and verdict["review"] != first
    assert verdict["findings"][0]["file"] == "a.txt"
    assert "merge conflict with staging" in verdict["findings"][0]["problem"]
    # not a round the author lost: the limit of returns still has all its room
    git(wt, "fetch", "-q", "origin", "staging")
    git(wt, "merge", "-q", "-X", "ours", "-m", "resolve", "origin/staging")
    again = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=Config(max_rounds=1))
    assert again["review"] > verdict["review"]


def test_a_child_is_not_merged_natively_while_its_parent_only_has_a_pr(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "b", blocked_by=("a",), touches=("b.txt",))
    approved(con, repo, "a")
    head = con.execute("SELECT head_sha FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.execute("UPDATE phases SET pr_url='u', pr_sha=? WHERE id='a'", (head,))
    approved(con, repo, "b")
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"


def test_a_dropped_parent_refusal_says_how_to_get_out(con, repo):
    phase(con, "a", touches=("a.txt",))
    stacked(con, "b", "a")
    approved(con, repo, "a")
    approved(con, repo, "b")
    integration(repo)
    con.execute("UPDATE phases SET dropped_at=? WHERE id='a'", (T0 + 10,))
    with pytest.raises(BifrostError, match=r"rebase .* without .* a") as e:
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"


# ── merge --queue ────────────────────────────────────────────────────────────────────────────


def queue(repo, db, *args):
    return cli.main(["--db", str(db), "--repo", str(repo), "merge", *args])


@pytest.fixture
def answers(monkeypatch):
    """A terminal that says yes; the questions asked."""
    asked: list[str] = []
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "y")
    return asked


@pytest.fixture
def two_approved(repo, tmp_path):
    db = tmp_path / "q.db"
    con = core.open_db(db)
    phase(con, "a", touches=("a.txt",), priority=2)
    phase(con, "b", touches=("b.txt",), priority=1)
    approved(con, repo, "a")
    approved(con, repo, "b")
    con.close()
    integration(repo)
    return db


def read(db, ids="ab"):
    con = core.open_db(db)
    out = statuses(con, ids)
    con.close()
    return out


def test_merge_queue_merges_every_approved_phase_after_one_answer(two_approved, repo, answers):
    assert queue(repo, two_approved, "--queue") == 0
    assert len(answers) == 1 and "in this order: b, a" in answers[0]  # priority first
    assert read(two_approved) == ["MERGED", "MERGED"]
    con = core.open_db(two_approved)
    confirmed = con.execute("SELECT ref FROM events WHERE kind='merge_confirmed'").fetchall()
    assert len(confirmed) == 2
    con.close()


def test_merge_queue_stops_at_the_first_failure_and_keeps_what_merged(
    two_approved, repo, answers, capsys
):
    commit_file(repo, "a.txt", "outra coisa\n", "conflita")
    git(repo, "push", "-q", "origin", "integ")
    assert queue(repo, two_approved, "--queue") == 1
    assert "the queue stopped at a" in capsys.readouterr().err
    assert read(two_approved) == ["CHANGES_REQUESTED", "MERGED"]


def test_merge_queue_goes_on_when_a_hook_after_the_merge_fails(
    two_approved, repo, answers, capsys
):
    hook = f'{sys.executable} -c \'import os, sys; sys.exit(os.environ["BIFROST_PHASE"] == "b")\''
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(f"[merge]\nafter = [{json.dumps(hook)}]\n")
    capsys.readouterr()
    assert queue(repo, two_approved, "--queue") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["merged"] == ["b", "a"]
    assert [(f["phase"], f["code"]) for f in result["failed"]] == [("b", "MERGE_HOOK_FAILED")]
    assert read(two_approved) == ["MERGED", "MERGED"]


def test_merge_queue_merges_nothing_on_a_no(two_approved, repo, answers, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert queue(repo, two_approved, "--queue") == 1
    assert read(two_approved) == ["APPROVED", "APPROVED"]


@pytest.mark.parametrize(
    ("args", "wanted"),
    [
        ((), "--queue"),
        (("a", "--queue"), "not both"),
        (("a", "--batch"), "--batch needs --queue"),
        (("--queue", "--message", "m"), "--message"),
    ],
)
def test_merge_refuses_an_argument_it_would_ignore(
    two_approved, repo, answers, capsys, args, wanted
):
    assert queue(repo, two_approved, *args) == 1
    assert wanted in capsys.readouterr().err
    assert not answers and read(two_approved) == ["APPROVED", "APPROVED"]


def test_merge_queue_is_refused_when_the_repository_opens_prs(
    two_approved, repo, answers, capsys
):
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text('[merge]\nstrategy = "pr"\n')
    before = git(repo, "rev-parse", "origin/integ")
    assert queue(repo, two_approved, "--queue") == 1
    assert "pr open" in capsys.readouterr().err
    assert not answers and git(repo, "rev-parse", "origin/integ") == before


@pytest.mark.parametrize("why", ["critical", "pr_open"])
def test_the_child_of_a_phase_left_out_is_left_out_too(repo, tmp_path, answers, capsys, why):
    db = tmp_path / "q.db"
    con = core.open_db(db)
    phase(con, "a", touches=("a.txt",), critical=why == "critical")
    phase(con, "b", blocked_by=("a",), touches=("b.txt",))
    if why == "critical":
        stacked(con, "b", "a")
    approved(con, repo, "a")
    if why == "pr_open":
        head = con.execute("SELECT head_sha FROM reviews WHERE phase_id='a'").fetchone()[0]
        con.execute("UPDATE phases SET pr_url='u', pr_sha=? WHERE id='a'", (head,))
    approved(con, repo, "b")
    con.close()
    integration(repo)
    capsys.readouterr()
    assert queue(repo, db, "--queue") == 0
    result = json.loads(capsys.readouterr().out)
    assert result["merged"] == [] and "b" in [x["phase"] for x in result["skipped"]]
    assert not answers and read(db)[1] == "APPROVED"


def test_the_queue_puts_parents_first_and_survives_a_cycle(repo, tmp_path, answers, capsys):
    db = tmp_path / "q.db"
    con = core.open_db(db)
    phase(con, "z", touches=("z.txt",), priority=3)
    stacked(con, "y", "z", priority=2)
    stacked(con, "x", "y", priority=1)
    for name in "zyx":
        approved(con, repo, name, config=Config(max_agents=5))
    con.close()
    integration(repo)
    with_check(repo)
    capsys.readouterr()
    assert queue(repo, db, "--queue", "--batch") == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "merged": ["z", "y", "x"], "returned": [], "skipped": [], "failed": [],
    }  # fmt: skip
    con = core.open_db(db)
    con.execute("UPDATE phases SET merged_sha=NULL")
    con.execute("UPDATE phases SET stacked_on='x' WHERE id='z'")
    assert cli._parents_first(con, core.status(con)["phases"]) == []  # no crash
    con.execute("UPDATE reviews SET verdict='approved' WHERE verdict='merged'")
    assert sorted(cli._parents_first(con, core.status(con)["phases"])) == ["x", "y", "z"]


# ── the batch ────────────────────────────────────────────────────────────────────────────────


def test_batch_merges_everything_with_one_run_of_the_checks(con, repo, tmp_path):
    three_approved(con, repo)
    runs = tmp_path / "runs"
    r = merge_batch(con, repo, checks(tmp_path, f"open(r'{runs}', 'a').write('x')\n"), list("abc"))
    assert r == {"merged": ["a", "b", "c"], "returned": [], "skipped": [], "failed": []}
    assert runs.read_text() == "x"
    assert statuses(con) == ["MERGED"] * 3
    git(repo, "fetch", "-q", "origin", "integ")
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/integ")


def test_two_phases_that_break_only_together_return_the_second(con, repo, tmp_path):
    three_approved(con, repo)
    r = merge_batch(con, repo, checks(tmp_path, TOGETHER), ["a", "b"])
    assert r["merged"] == ["a"] and [x["phase"] for x in r["returned"]] == ["b"]
    assert statuses(con, "ab") == ["MERGED", "CHANGES_REQUESTED"]


def test_batch_returns_the_phase_that_breaks_the_result_with_the_output(con, repo, tmp_path):
    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    r = merge_batch(con, repo, checks(tmp_path, QUEBRA), list("abc"))
    assert r["merged"] == ["a", "c"] and r["skipped"] == []
    (back,) = r["returned"]
    assert statuses(con) == ["MERGED", "CHANGES_REQUESTED", "MERGED"]
    message = core.inbox(con, "g-b", T0)[-1]
    assert message["review"] == back["review"] and "broken by ['b.txt']" in message["notes"]
    assert not (repo / "b.txt").exists() and (repo / "c.txt").exists()


def test_a_phase_returned_before_a_refused_push_is_not_merged_or_returned_again(
    con, repo, tmp_path
):
    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    mark = tmp_path / "refused"
    hook = repo.parent / "origem.git" / "hooks" / "pre-receive"
    hook.write_text(f"#!/bin/sh\n[ -e {mark} ] && exit 0\ntouch {mark}\nexit 1\n")
    hook.chmod(0o755)
    r = merge_batch(con, repo, checks(tmp_path, QUEBRA), list("abc"))
    assert [x["phase"] for x in r["returned"]] == ["b"] and r["merged"] == ["a", "c"]
    assert statuses(con) == ["MERGED", "CHANGES_REQUESTED", "MERGED"]


def test_batch_does_not_blame_a_phase_for_a_base_that_already_fails(con, repo, tmp_path):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, checks(tmp_path, "raise SystemExit(2)\n"), list("abc"))
    assert e.value.code == "MERGE_CHECK_FAILED"
    assert statuses(con) == ["APPROVED"] * 3
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""


def test_batch_returns_a_conflict_and_leaves_out_the_whole_stack_on_it(con, repo, tmp_path):
    phase(con, "a", touches=("a.txt",))
    stacked(con, "b", "a")
    stacked(con, "d", "b")
    phase(con, "c", touches=("c.txt",))
    approved(con, repo, "a", "from the phase\n")
    approved(con, repo, "b")
    approved(con, repo, "d")
    approved(con, repo, "c", config=Config(max_agents=5))
    integration(repo)
    commit_file(repo, "a.txt", "somebody else's\n")
    git(repo, "push", "-q", "origin", "integ")
    r = merge_batch(con, repo, checks(tmp_path), ["a", "b", "d", "c"])
    assert r["merged"] == ["c"]
    assert [x["phase"] for x in r["returned"]] == ["a"]
    assert [x["phase"] for x in r["skipped"]] == ["b", "d"]
    assert statuses(con, "abdc") == ["CHANGES_REQUESTED", "APPROVED", "APPROVED", "MERGED"]


def test_batch_refuses_a_child_without_its_parent(con, repo):
    phase(con, "a", touches=("a.txt",))
    stacked(con, "b", "a")
    approved(con, repo, "a")
    approved(con, repo, "b")
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, Config(), ["b"])
    assert e.value.code == "MERGE_PARENT_PENDING"


def test_batch_does_not_call_a_refused_merge_a_conflict(con, repo, tmp_path):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")
    hook = repo / ".git" / "hooks" / "pre-merge-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, checks(tmp_path), list("abc"))
    assert e.value.code == "MERGE_FAILED" and "refused" in str(e.value)
    assert statuses(con) == ["APPROVED"] * 3
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""


def test_an_interrupted_batch_goes_back_to_its_starting_commit(con, repo, tmp_path, monkeypatch):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")

    def interrupted(_checkout, _cfg):
        assert git(repo, "rev-parse", "HEAD") != before
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "_combined_failure", interrupted)
    with pytest.raises(KeyboardInterrupt):
        merge_batch(con, repo, checks(tmp_path), list("abc"))
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""
    assert statuses(con) == ["APPROVED"] * 3


def test_a_failing_after_hook_does_not_leave_the_rest_approved(con, repo, tmp_path):
    three_approved(con, repo)
    script = tmp_path / "after.py"
    script.write_text("import os, sys\nsys.exit(1 if os.environ['BIFROST_PHASE'] == 'a' else 0)\n")
    cfg = Config(merge=MergeCfg(checks=(PASSING,), after=(f"{sys.executable} {script}",)))
    r = merge_batch(con, repo, cfg, list("abc"))
    assert r["merged"] == ["a", "b", "c"]
    assert [(x["phase"], x["code"]) for x in r["failed"]] == [("a", "MERGE_HOOK_FAILED")]
    assert statuses(con) == ["MERGED"] * 3


def refuse_push(repo):
    hook = repo.parent / "origem.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)


def test_a_batch_that_stops_after_returning_a_phase_still_says_so(
    con, repo, tmp_path, monkeypatch
):
    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    refuse_push(repo)
    r = merge_batch(con, repo, checks(tmp_path, QUEBRA), list("abc"))
    assert [x["phase"] for x in r["returned"]] == ["b"] and r["merged"] == []
    assert [(x["phase"], x["code"]) for x in r["failed"]] == [
        ("a", "MERGE_PUSH_FAILED"), ("c", "MERGE_PUSH_FAILED"),
    ]  # fmt: skip


def test_a_batch_that_fails_before_anything_happened_raises(con, repo, tmp_path, monkeypatch):
    three_approved(con, repo)
    refuse_push(repo)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, checks(tmp_path), list("abc"))
    assert e.value.code == "MERGE_PUSH_FAILED"


@pytest.mark.parametrize(("edited", "undone"), [("owner.txt", True), ("a.txt", False)])
def test_a_batch_never_resets_away_an_edit_made_while_it_ran(con, repo, tmp_path, edited, undone):
    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    commit_file(repo, "owner.txt", "v1\n")
    git(repo, "push", "-q", "origin", "integ")
    start = git(repo, "rev-parse", "HEAD")
    body = (
        "import pathlib, sys\n"
        f"pathlib.Path({edited!r}).write_text('edited by hand\\n')\n"
        "sys.exit(1 if 'QUEBRA' in pathlib.Path('b.txt').read_text() else 0)\n"
    )
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, checks(tmp_path, body), list("abc"))
    assert e.value.code == "MERGE_DIRTY" and edited in str(e.value)
    assert (repo / edited).read_text() == "edited by hand\n"
    assert (git(repo, "rev-parse", "HEAD") == start) is undone
    assert ("NOT pushed" in str(e.value)) is not undone
    assert statuses(con) == ["APPROVED"] * 3


@pytest.mark.parametrize("stopped_by", [KeyboardInterrupt, BifrostError])
def test_a_stopped_batch_says_when_it_could_not_undo_its_merges(
    con, repo, tmp_path, monkeypatch, capsys, stopped_by
):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")

    def stop(_checkout, _cfg):
        (repo / "a.txt").write_text("edited by hand\n")
        raise stopped_by("the check stopped")

    monkeypatch.setattr(merge, "_combined_failure", stop)
    monkeypatch.delenv("BIFROST_QUIET", raising=False)
    monkeypatch.delenv("BIFROST_SILENCIO", raising=False)
    capsys.readouterr()
    with pytest.raises(stopped_by) as e:
        merge_batch(con, repo, checks(tmp_path), list("abc"))
    assert git(repo, "rev-parse", "HEAD") != before
    assert (repo / "a.txt").read_text() == "edited by hand\n"
    assert "NOT pushed" in capsys.readouterr().err
    if stopped_by is BifrostError:
        assert "the check stopped" in str(e.value) and "NOT pushed" in str(e.value)


def test_an_error_after_every_phase_of_the_base_was_returned_is_still_told(
    con, repo, tmp_path, monkeypatch
):
    three_approved(con, repo, ("QUEBRA\n", "x\n", "x\n"))
    commit_file(repo, "owner.txt", "v1\n")
    git(repo, "push", "-q", "origin", "integ")
    real = merge._settle

    def settle_then_edit(*args):
        left = real(*args)
        (repo / "owner.txt").write_text("edited by hand\n")
        return left

    monkeypatch.setattr(merge, "_settle", settle_then_edit)
    r = merge_batch(con, repo, checks(tmp_path, QUEBRA), ["a"])
    assert [x["phase"] for x in r["returned"]] == ["a"]
    (told,) = r["failed"]
    assert (told["phase"], told["base"], told["code"]) == ("", "integ", "MERGE_DIRTY")
    assert (repo / "owner.txt").read_text() == "edited by hand\n"


def test_a_phase_that_conflicts_only_with_one_left_out_stays_approved(con, repo, tmp_path):
    phase(con, "a", touches=("**",))
    approved(con, repo, "a", "QUEBRA\n")
    con.execute("UPDATE phases SET touches='[\"none\"]' WHERE id='a'")  # so `b` may touch a.txt
    phase(con, "b", touches=("a.txt",))
    wt = Path(core.start_phase(con, repo, "impl-b", "b", fetch=False)["worktree"])
    commit_file(wt, "a.txt", "good\n")
    review = core.request_review(con, wt, "impl-b", "s", "t")["review"]
    core.claim_review(con, "rev", review)
    core.submit_review(con, repo, "rev", review, "approved", fetch=False)
    integration(repo)
    r = merge_batch(con, repo, checks(tmp_path, QUEBRA), ["a", "b"])
    assert [x["phase"] for x in r["returned"]] == ["a"]
    assert [x["phase"] for x in r["skipped"]] == ["b"]
    assert statuses(con, "ab") == ["CHANGES_REQUESTED", "APPROVED"]
    assert merge_batch(con, repo, checks(tmp_path, QUEBRA), ["b"])["merged"] == ["b"]


def test_the_second_of_two_that_conflict_goes_back_once_the_first_is_in(con, repo, tmp_path):
    phase(con, "a", touches=("**",))
    approved(con, repo, "a", "first\n")
    con.execute("UPDATE phases SET touches='[\"none\"]' WHERE id='a'")
    phase(con, "b", touches=("a.txt",))
    wt = Path(core.start_phase(con, repo, "impl-b", "b", fetch=False)["worktree"])
    commit_file(wt, "a.txt", "second\n")
    review = core.request_review(con, wt, "impl-b", "s", "t")["review"]
    core.claim_review(con, "rev", review)
    core.submit_review(con, repo, "rev", review, "approved", fetch=False)
    integration(repo)
    r = merge_batch(con, repo, checks(tmp_path), ["a", "b"])
    assert r["merged"] == ["a"] and [x["phase"] for x in r["returned"]] == ["b"]
    (back,) = [m for m in core.inbox(con, "impl-b") if m["verdict"] == "changes_requested"]
    assert [x["file"] for x in back["findings"]] == ["a.txt"]


# ── what holds the queue ─────────────────────────────────────────────────────────────────────


def test_blocking_lists_who_holds_the_queue_and_the_contended_paths(con, repo, tmp_path, capsys):
    phase(con, "a", touches=("src/api/**",))
    phase(con, "b", blocked_by=("a",), touches=("src/api/routes.py",))
    phase(con, "c", blocked_by=("a",), touches=("docs/**",))
    phase(con, "d", blocked_by=("c",), touches=("web/**",))
    core.start_phase(con, repo, "g1", "a", now=T0)
    held = core.blocking(con, T0 + 600)
    assert held["phases"] == [
        {"phase": "a", "status": "IN_PROGRESS", "agent": "g1", "blocks": ["b", "c"], "minutes": 10},
        {"phase": "c", "status": "OPEN", "agent": None, "blocks": ["d"], "minutes": None},
    ]
    assert held["paths"] == [
        {"path": "src/api/**", "phases": ["a", "b"]},
        {"path": "src/api/routes.py", "phases": ["a", "b"]},
    ]
    before = core.stats(con)
    db = tmp_path / "estado" / "state.db"
    assert cli.main(["--repo", str(repo), "--db", str(db), "stats"]) == 0
    text = capsys.readouterr().out
    assert "holding the queue" in text and "-> b, c" in text and "src/api/**: a, b" in text
    assert core.stats(con) == before == {}


# ── who may merge, and how ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("extra", [(), ("--batch",)])
def test_merge_queue_needs_a_terminal(two_approved, repo, monkeypatch, capsys, extra):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    before = git(repo, "rev-parse", "origin/integ")
    assert queue(repo, two_approved, "--queue", *extra) == 1
    assert "terminal" in capsys.readouterr().err
    assert read(two_approved) == ["APPROVED", "APPROVED"]
    assert git(repo, "rev-parse", "origin/integ") == before


@pytest.mark.parametrize("by", ["flag", "config"])
def test_merge_queue_never_goes_round_the_project_script(
    two_approved, repo, answers, capsys, by
):
    args = ["--queue"]
    if by == "flag":
        args += ["--script", "merge.sh"]
    else:
        (repo / ".bifrost").mkdir(exist_ok=True)
        (repo / ".bifrost" / "config.toml").write_text('integration_script = "merge.sh"\n')
    assert queue(repo, two_approved, *args) == 1
    assert "native merge only" in capsys.readouterr().err
    assert not answers and read(two_approved) == ["APPROVED", "APPROVED"]


def test_batch_refuses_a_child_of_a_parent_that_only_has_a_pr(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "b", blocked_by=("a",), touches=("b.txt",))
    approved(con, repo, "a")
    head = con.execute("SELECT head_sha FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.execute("UPDATE phases SET pr_url='u', pr_sha=? WHERE id='a'", (head,))
    approved(con, repo, "b")
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, Config(), ["b"])
    assert e.value.code == "MERGE_PARENT_PENDING"


def test_merge_queue_batch_records_one_confirmation_per_phase(two_approved, repo, answers):
    with_check(repo)
    assert queue(repo, two_approved, "--queue", "--batch") == 0
    assert len(answers) == 1
    con = core.open_db(two_approved)
    confirmed = con.execute("SELECT ref FROM events WHERE kind='merge_confirmed' ORDER BY ref")
    assert [r[0] for r in confirmed] == ["a", "b"]
    con.close()


def test_blocking_does_not_count_the_files_of_a_pr_open_phase(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "b", touches=("a.txt",))
    assert core.blocking(con, T0)["paths"] == [{"path": "a.txt", "phases": ["a", "b"]}]
    approved(con, repo, "a")
    head = con.execute("SELECT head_sha FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.execute("UPDATE phases SET pr_url='u', pr_sha=? WHERE id='a'", (head,))
    assert core.phase_status(con, "a") == "PR_OPEN"
    assert core.blocking(con, T0)["paths"] == []


def test_a_base_that_stops_does_not_stop_the_other_base(con, repo, tmp_path):
    other = tmp_path / "main-checkout"
    integration(repo)
    git(repo, "worktree", "add", "-q", str(other), "main")
    phase(con, "a", touches=("a.txt",))
    core.upsert_phase(
        con, "m", plan="t", phase="m", slug="m", title="m", instructions="x",
        base_branch="main", touches=("m.txt",),
    )  # fmt: skip
    approved(con, repo, "a")
    approved(con, repo, "m", config=Config(max_agents=5))
    (other / "stray.txt").write_text("dirty")
    cfg = Config(merge=MergeCfg(checks=(PASSING,), worktrees={"main": str(other)}))
    r = merge_batch(con, repo, cfg, ["a", "m"])
    assert r["merged"] == ["a"]
    assert [(x["phase"], x["base"], x["code"]) for x in r["failed"]] == [
        ("m", "main", "MERGE_DIRTY")
    ]
    assert statuses(con, "am") == ["MERGED", "APPROVED"]
