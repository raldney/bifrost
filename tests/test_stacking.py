"""One stacking model: `base_branch` is always the root base, `stacked_on` names the parent."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import cli, core, owner, plan, pr, specs, state_mirror
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_phase
from bifrost.tui import actions
from tests.conftest import commit_file, git, phase

T0 = 1_000_000.0


def stacked(con, phase_id, parent, *, base="integ", **kw):
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=f"Fase {phase_id}",
        instructions="x", base_branch=base, touches=("**",), stack_on=parent, **kw,
    )  # fmt: skip


def started(con, repo, agent, phase_id, **kw):
    data = core.start_phase(con, repo, agent, phase_id, now=T0, **kw)
    return Path(data["worktree"]), data


def approve(con, repo, wt, agent):
    r = core.request_review(con, wt, agent, "summary", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    return r


def approved(con, repo, agent, phase_id, file, **kw):
    wt, _ = started(con, repo, agent, phase_id, **kw)
    commit_file(wt, file)
    approve(con, repo, wt, agent)
    return wt


def column(con, phase_id, name):
    return con.execute(f"SELECT {name} FROM phases WHERE id=?", (phase_id,)).fetchone()[0]


def set_pr_open(con, phase_id):
    """What `pr open` records: the phase is PR_OPEN from here on."""
    sha = con.execute(
        "SELECT head_sha FROM reviews WHERE phase_id=? ORDER BY id DESC", (phase_id,)
    ).fetchone()[0]
    con.execute("UPDATE phases SET pr_url='u', pr_sha=? WHERE id=?", (sha, phase_id))


def integration(repo):
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n")
    git(repo, "checkout", "-q", "integ")


def test_a_stack_on_phase_starts_from_its_approved_parent_and_keeps_the_root_base(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    phase(con, "c", blocked_by=("a",))
    wt_a, _ = started(con, repo, "g1", "a")
    commit_file(wt_a, "a.txt", "parent\n")
    r = core.request_review(con, wt_a, "g1", "summary", "ok", now=T0)
    with pytest.raises(BifrostError) as e:  # in review is not approved yet
        core.start_phase(con, repo, "g2", "b", now=T0)
    assert e.value.code == "PHASE_BLOCKED"
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    queue = core.ready_work(con, "g2", T0)
    assert [x["phase"] for x in queue["queue"]] == ["b"]  # `c` only depends: it still waits
    assert {"phase": "c", "reason": "waits for a"} in queue["waiting"]

    wt_b, data = started(con, repo, "g2", "b")
    assert data["base_branch"] == column(con, "b", "base_branch") == "integ"
    assert (data["stacked_on"], data["stacked_branch"]) == ("a", "feat/t-a")
    assert (wt_b / "a.txt").read_text() == "parent\n"


def test_review_and_list_pending_compare_a_stacked_phase_with_its_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b, _ = started(con, repo, "g2", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g2", "summary", "ok", now=T0)
    assert (r["files"], r["commits"]) == (["b.txt"], 1)
    (waiting,) = core.list_pending(con, T0)
    assert (waiting["compare_with"], waiting["stacked_on"]) == ("feat/t-a", "a")
    assert waiting["base_branch"] == "integ"
    diff = git(wt_b, "diff", "--name-only", f"{waiting['compare_with']}...{waiting['head_sha']}")
    assert diff.split() == ["b.txt"]

    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")  # merged: like any other phase
    (waiting,) = core.list_pending(con, T0)
    assert waiting["compare_with"] == "integ" and "stacked_on" not in waiting


def test_a_stacked_phase_is_not_merged_before_its_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    approved(con, repo, "g2", "b", "b.txt")
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"
    assert not (repo / "a.txt").exists()
    merge_phase(con, repo, Config(), "a")
    merge_phase(con, repo, Config(), "b")
    assert [core.phase_status(con, x) for x in ("a", "b")] == ["MERGED", "MERGED"]


def test_the_integration_script_is_not_run_before_the_parent_is_merged(
    repo, tmp_path, monkeypatch, capsys
):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    approved(con, repo, "g2", "b", "b.txt")
    con.close()
    mark = tmp_path / "ran"
    script = tmp_path / "merge.sh"
    script.write_text(f"#!/bin/sh\ntouch '{mark}'\n")
    script.chmod(0o755)
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text('branch_pattern = "feat/t-(?P<phase>.+)"\n')
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    argv = ["--db", str(db), "--repo", str(repo), "merge", "b", "--script", str(script)]
    assert cli.main(argv) != 0
    assert "merge a first" in capsys.readouterr().err
    assert not mark.exists()


def test_a_pr_is_not_opened_on_a_parent_without_a_pr(con, repo, monkeypatch):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    approved(con, repo, "g2", "b", "b.txt")
    monkeypatch.setattr(pr, "_run_gh", lambda *_a: pytest.fail("gh must not run"))
    with pytest.raises(BifrostError) as e:
        pr.open_pr(con, repo, Config(merge=MergeCfg(strategy="pr")), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"


def test_pr_sync_lists_apart_a_pr_merged_into_the_parent_branch(con, repo, monkeypatch):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    set_pr_open(con, "a")
    approved(con, repo, "g2", "b", "b.txt")
    set_pr_open(con, "b")
    bases = iter(["integ", "feat/t-a"])  # phases are checked in id order

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        assert "baseRefName" in args[-1]
        data = {"state": "MERGED", "mergeCommit": {"oid": "c0ffee"}, "baseRefName": next(bases)}
        return subprocess.CompletedProcess(["gh"], 0, json.dumps(data), "")

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    res = pr.sync_prs(con, repo)
    assert [x["phase"] for x in res["merged"]] == ["a"]
    assert res["merged_elsewhere"] == [{"phase": "b", "pr_url": "u", "base": "feat/t-a"}]
    assert column(con, "b", "merged_sha") is None


def test_a_stack_three_phases_deep_shares_its_lane_and_files(con, repo):
    phase(con, "a", lane="x")
    stacked(con, "b", "a", lane="x")
    stacked(con, "c", "b", lane="x")
    cfg = Config(max_agents=3)
    approved(con, repo, "g1", "a", "a.txt", config=cfg)
    approved(con, repo, "g2", "b", "b.txt", config=cfg)
    wt_c, data = started(con, repo, "g3", "c", config=cfg)  # `a` is its grandparent
    assert (data["base_branch"], data["stacked_on"]) == ("integ", "b")
    assert (wt_c / "a.txt").exists() and (wt_c / "b.txt").exists()
    commit_file(wt_c, "c.txt")
    r = core.request_review(con, wt_c, "g3", "summary", "ok", now=T0)
    assert r["files"] == ["c.txt"]


def test_an_approved_parent_plus_another_pr_open_dependency_cannot_stack(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "p", touches=("p.txt",))
    stacked(con, "b", "a", blocked_by=("p",))
    approved(con, repo, "g1", "a", "a.txt")
    approved(con, repo, "g2", "p", "p.txt")
    set_pr_open(con, "p")
    with pytest.raises(BifrostError, match="cannot stack on multiple unmerged") as e:
        core.start_phase(con, repo, "g3", "b", now=T0)
    assert e.value.code == "PHASE_BLOCKED"
    (reason,) = [w["reason"] for w in core.ready_work(con, "g3", T0)["waiting"]]
    assert "p" in reason and "a" in reason


def test_a_resync_keeps_the_parent_start_phase_recorded(con, repo):
    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    approved(con, repo, "g1", "a", "a.txt")
    set_pr_open(con, "a")
    started(con, repo, "g2", "b")
    phase(con, "b", blocked_by=("a",))
    assert (column(con, "b", "stacked_on"), column(con, "b", "base_branch")) == ("a", "integ")


def test_a_resync_of_a_phase_not_started_follows_the_unit(con):
    phase(con, "a")
    stacked(con, "b", "a")
    assert column(con, "b", "stacked_on") == "a"
    phase(con, "b", blocked_by=("a",))
    assert column(con, "b", "stacked_on") is None


def test_a_failed_worktree_leaves_no_parent_recorded(con, repo):
    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    wt_a = approved(con, repo, "g1", "a", "a.txt")
    set_pr_open(con, "a")
    git(repo, "worktree", "remove", "--force", str(wt_a))
    git(repo, "branch", "-D", "feat/t-a")
    with pytest.raises(BifrostError) as e:
        core.start_phase(con, repo, "g2", "b", now=T0)
    assert e.value.code == "STACK_PARENT_MISSING"
    assert (column(con, "b", "stacked_on"), column(con, "b", "started")) == (None, 0)


def test_status_says_when_the_parent_moved_under_a_stacked_phase(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    wt_a = approved(con, repo, "g1", "a", "a.txt")
    started(con, repo, "g2", "b")

    def row():
        return next(x for x in core.status(con, T0, repo=repo)["phases"] if x["id"] == "b")

    assert (row()["stacked_on"], row()["parent_moved"]) == ("a", False)
    commit_file(wt_a, "a2.txt")
    assert row()["parent_moved"] is True


def test_stacking_needs_the_same_base_and_adds_the_dependency(con):
    phase(con, "a")
    with pytest.raises(BifrostError) as e:
        stacked(con, "b", "a", base="other")
    assert e.value.code == "PHASE_FIELD_INVALID"
    stacked(con, "b", "a")
    assert core.blockers(con, "b", T0) == ["a"]


def legacy(con):
    """What `main` wrote: `base_branch` overwritten with the parent's branch."""
    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    phase(con, "c", blocked_by=("b",))
    for child, parent in (("b", "a"), ("c", "b")):
        con.execute(
            "UPDATE phases SET stacked_on=?, base_branch=?, pr_url='u', started=1 WHERE id=?",
            (parent, f"feat/t-{parent}", child),
        )


def bases(con):
    return {r[0]: r[1] for r in con.execute("SELECT id, base_branch FROM phases")}


def test_a_legacy_database_gets_the_root_base_back_on_every_open(tmp_path):
    db = tmp_path / "main.db"
    con = core.open_db(db)
    legacy(con)
    con.close()
    for _ in range(2):
        con = core.open_db(db)
        assert bases(con) == {"a": "integ", "b": "integ", "c": "integ"}
        assert column(con, "c", "stacked_on") == "b"
        con.close()


@pytest.mark.parametrize("broken", ["cycle", "missing"])
def test_a_cycle_or_a_missing_parent_leaves_the_row_and_logs_it(
    tmp_path, broken, monkeypatch, capsys
):
    db = tmp_path / "main.db"
    con = core.open_db(db)
    legacy(con)
    if broken == "cycle":
        con.execute("UPDATE phases SET stacked_on='c', base_branch='feat/t-c' WHERE id='a'")
    else:
        con.execute("UPDATE phases SET stacked_on='gone', base_branch='feat/t-gone' WHERE id='a'")
    before = bases(con)
    con.close()
    monkeypatch.delenv("BIFROST_QUIET")
    con = core.open_db(db)
    assert bases(con) == before  # every chain runs into the broken link
    out = capsys.readouterr()
    assert out.out == "" and "a" in out.err and "base_branch" in out.err
    con.close()


def test_a_legacy_state_mirror_is_repaired_on_import(con, tmp_path):
    source = core.open_db(tmp_path / "old.db")
    legacy(source)
    mirror = tmp_path / "state.jsonl"
    state_mirror.export_jsonl(source, mirror)
    source.close()
    state_mirror.import_jsonl(con, mirror)
    assert bases(con) == {"a": "integ", "b": "integ", "c": "integ"}


def unit(directory, name, body):
    directory.mkdir(exist_ok=True)
    (directory / f"ut-{name}.md").write_text(f"+++\n{body}+++\n")


def test_a_unit_declares_stack_on(tmp_path, con, repo):
    units = tmp_path / "u"
    unit(units, "1", 'id = "p-1"\ntitle = "A"\n')
    unit(units, "2", 'id = "p-2"\ntitle = "B"\nstack_on = "p-1"\n')
    read = plan.read_units(units)
    assert [(u.id, u.stack_on, u.depends_on) for u in read] == [
        ("p-1", None, ()),
        ("p-2", "p-1", ("p-1",)),
    ]
    plan.synchronize(con, repo, read, base_branch="integ", plan="plan.md")
    assert column(con, "p-2", "stacked_on") == "p-1"
    assert plan.synchronize(con, repo, read, base_branch="integ", plan="plan.md")["updated"] == []


def test_a_unit_that_absorbs_the_one_it_stacks_on_stacks_on_nothing(tmp_path):
    units = tmp_path / "u"
    unit(units, "1", 'id = "p-1"\ntitle = "A"\n')
    unit(units, "2", 'id = "p-2"\ntitle = "B"\nstack_on = "p-1"\nabsorbs = ["p-1"]\n')
    (only,) = plan.read_units(units)
    assert (only.id, only.stack_on, only.depends_on) == ("p-2", None, ())


@pytest.mark.parametrize(
    ("first", "second", "wanted"),
    [
        ("", 'stack_on = "p-9"\n', "does not exist"),
        ('depends_on = ["p-2"]\n', 'stack_on = "p-1"\n', "cycle"),
        ("", 'stack_on = ["p-1"]\n', "must be text"),
    ],
)
def test_specs_checks_stack_on(tmp_path, first, second, wanted):
    units = tmp_path / "u"
    unit(units, "1", f'id = "p-1"\ntitle = "A"\n{first}')
    unit(units, "2", f'id = "p-2"\ntitle = "B"\n{second}')
    report = specs.verify(tmp_path, units)
    assert any(wanted in p.message for p in report.problems), report.problems


def test_a_dropped_parent_needs_a_review_that_saw_its_commits(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b = approved(con, repo, "g2", "b", "b.txt")
    integration(repo)
    con.execute("UPDATE phases SET dropped_at=? WHERE id='a'", (T0 + 10,))
    with pytest.raises(BifrostError, match="new review") as e:  # its diff left `a` out
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"
    r = core.request_review(con, wt_b, "g2", "summary", "ok", now=T0 + 20)
    assert r["files"] == ["a.txt", "b.txt"]
    core.claim_review(con, "c1", r["review"], T0 + 20)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0 + 20)
    merge_phase(con, repo, Config(), "b")
    assert core.phase_status(con, "b") == "MERGED"


def pr_stack(tmp_path, repo, extra=""):
    """`a` PR_OPEN and `b`, stacked on it, APPROVED, in a repository that opens PRs."""
    db = tmp_path / "pr.db"
    con = core.open_db(db)
    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    approved(con, repo, "g1", "a", "a.txt")
    git(repo, "push", "-q", "origin", "feat/t-a")
    set_pr_open(con, "a")
    approved(con, repo, "g2", "b", "b.txt")
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(
        f'[merge]\nstrategy = "pr"\npr_require_owner = true\n{extra}'
    )
    return con, db


def fake_create(calls):
    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        out = "[]" if args[:2] == ("pr", "list") else "https://x/pull/2\n"
        return subprocess.CompletedProcess(["gh"], 0, out, "")

    return fake_gh


def base_of(calls):
    (create,) = [c for c in calls if c[:2] == ("pr", "create")]
    return create[create.index("--base") + 1]


def test_cli_opens_a_stacked_pr_against_the_parent_after_the_owner_says_yes(
    repo, tmp_path, monkeypatch
):
    hook_out = tmp_path / "base.txt"
    hook = tmp_path / "h.py"
    hook.write_text(f"import os;open(r'{hook_out}','w').write(os.environ['BIFROST_BASE_BRANCH'])")
    con, db = pr_stack(tmp_path, repo, f'after = ["{sys.executable} {hook}"]\n')
    con.close()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(pr, "_run_gh", fake_create(calls))
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main(["--db", str(db), "--repo", str(repo), "pr", "open", "b"]) == 0
    assert base_of(calls) == hook_out.read_text() == "feat/t-a"


def test_tui_opens_a_stacked_pr_and_previews_the_parent_branch(repo, tmp_path, monkeypatch):
    con, db = pr_stack(tmp_path, repo)
    con.close()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(pr, "_run_gh", fake_create(calls))
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)
    seen: list[str] = []

    def ask(_question, preview):
        seen.append(preview.effect)
        return "y"

    actions.merge(db, repo, "b", ask=ask)
    assert "base feat/t-a" in seen[0] and base_of(calls) == "feat/t-a"


def test_tui_refuses_a_native_merge_of_a_child_before_asking(repo, tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    approved(con, repo, "g2", "b", "b.txt")
    con.close()
    monkeypatch.setattr(owner, "interactive_terminal", lambda: True)
    with pytest.raises(BifrostError) as e:
        actions.merge(db, repo, "b", ask=lambda *_a: pytest.fail("must not ask"))
    assert e.value.code == "MERGE_PARENT_PENDING"


def test_tui_pr_sync_names_the_pr_merged_elsewhere(repo, tmp_path, monkeypatch):
    con, db = pr_stack(tmp_path, repo)
    con.execute("UPDATE phases SET pr_url='v' WHERE id='b'")
    con.close()

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        merged = {"state": "MERGED", "mergeCommit": {"oid": "c0ffee"}, "baseRefName": "feat/t-a"}
        data = merged if args[2] == "v" else {"state": "OPEN"}
        return subprocess.CompletedProcess(["gh"], 0, json.dumps(data), "")

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    assert "b into feat/t-a" in actions.pr_sync(db, repo).message


def test_a_parent_that_exists_only_on_origin_is_fetched(con, repo):
    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    wt_a = approved(con, repo, "g1", "a", "a.txt")
    git(repo, "push", "-q", "origin", "feat/t-a")
    set_pr_open(con, "a")
    git(repo, "worktree", "remove", "--force", str(wt_a))
    git(repo, "branch", "-D", "feat/t-a")
    git(repo, "update-ref", "-d", "refs/remotes/origin/feat/t-a")
    wt_b, data = started(con, repo, "g2", "b")
    assert data["stacked_branch"] == "feat/t-a" and (wt_b / "a.txt").exists()
