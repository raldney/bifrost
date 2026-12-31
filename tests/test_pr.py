"""Pull-request workflow (`[merge] strategy = "pr"`, `bifrost pr open|sync|mark-merged`)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import cli, config, core, pr
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git
from tests.test_cli import phase

T0 = 1_000_000.0
PR_URL = "https://github.com/org/legaldesk/pull/42"


@pytest.fixture
def approved_phase(repo, tmp_path):
    """Phase `ld-1` APPROVED on base `integ`, plus dependent phase `ld-2` in same lane/touches."""
    db = tmp_path / "pr.db"
    con = core.open_db(db)
    core.seed(
        con,
        repo,
        [
            phase("ld-1", base_branch="integ", lane="api", touches=["a.txt"]),
            phase("ld-2", base_branch="integ", lane="api", touches=["a.txt"], blocked_by=["ld-1"]),
        ],
    )
    data = core.start_phase(con, repo, "g1", "ld-1", now=T0)
    wt = Path(data["worktree"])
    commit_file(wt, "a.txt", "ajuste legaldesk\n")
    r = core.request_review(con, wt, "g1", "ajusta endpoint", "pytest ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    return con, db, wt, r["review"]


def _ok(stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["gh"], 0, stdout, "")


def _py(tmp_path: Path, name: str, body: str) -> str:
    p = tmp_path / name
    p.write_text(body)
    return f"{sys.executable} {p}"


def test_config_loads_pr_strategy_and_rejects_invalid(tmp_path):
    cfg_file = tmp_path / ".bifrost" / "config.toml"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text('[merge]\nstrategy = "pr"\npr_draft = true\n', encoding="utf-8")
    loaded = config.load(tmp_path)
    assert loaded.merge.strategy == "pr"
    assert loaded.merge.pr_draft is True

    cfg_file.write_text('[merge]\nstrategy = "unknown"\n', encoding="utf-8")
    with pytest.raises(BifrostError) as exc:
        config.load(tmp_path)
    assert exc.value.code == "CONFIG_INVALID"


def test_open_pr_pushes_branch_creates_pr_sets_pr_open_and_runs_hooks(
    approved_phase, repo, tmp_path, monkeypatch
):
    con, _, wt, review_id = approved_phase
    calls: list[tuple[str, ...]] = []

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return _ok("[]")
        if args[:2] == ("pr", "create"):
            return _ok(f"{PR_URL}\n")
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    hook_out = tmp_path / "hook.txt"
    hook = _py(
        tmp_path,
        "h.py",
        f"import os;open(r'{hook_out}','w')"
        ".write(os.environ['BIFROST_PR_URL']+'|'+os.environ['BIFROST_PHASE'])",
    )
    cfg = Config(merge=MergeCfg(strategy="pr", pr_draft=True, after=(hook,)))
    res = pr.open_pr(con, repo, cfg, "ld-1")

    assert res["pr"] == "ok"
    assert res["pr_url"] == PR_URL
    assert res["reused"] is False
    assert res["review"] == review_id
    assert core.phase_status(con, "ld-1") == "PR_OPEN"
    assert any("--draft" in c for c in calls if c[:2] == ("pr", "create"))
    assert hook_out.read_text() == f"{PR_URL}|ld-1"
    # branch pushed to origin
    remote_sha = git(repo, "rev-parse", "origin/feat/t-ld-1")
    assert remote_sha == git(wt, "rev-parse", "HEAD")


def test_open_pr_reuses_existing_open_pr(approved_phase, repo, monkeypatch):
    con, _, _, _ = approved_phase
    calls: list[tuple[str, ...]] = []

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:2] == ("pr", "list"):
            return _ok(json.dumps([{"url": PR_URL}]))
        raise AssertionError(f"should not call {args}")

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    res = pr.open_pr(con, repo, Config(merge=MergeCfg(strategy="pr")), "ld-1")
    assert res["pr_url"] == PR_URL
    assert res["reused"] is True
    assert len(calls) == 1


def test_pr_open_stacks_dependent_phase_on_pr_branch_and_opens_stacked_pr(
    approved_phase, repo, monkeypatch
):
    con, _, wt1, _ = approved_phase
    # Give ld-2 its own disjoint touches (`b.txt`) to prove diff is computed against ld-1's branch
    core.upsert_phase(
        con,
        "ld-2",
        plan="t",
        phase="ld-2",
        slug="ld-2",
        title="fase ld-2",
        instructions="inst",
        base_branch="integ",
        branch="feat/t-ld-2",
        lane="api",
        touches=["b.txt"],
        blocked_by=["ld-1"],
    )
    cfg = Config(max_agents=1, merge=MergeCfg(strategy="pr"))
    # While APPROVED, ld-2 is blocked by ld-1
    rw_before = core.ready_work(con, "g2", now=T0, config=cfg)
    assert rw_before["queue"] == []
    assert rw_before["active"] == ["ld-1"]

    gh_calls: list[tuple[str, ...]] = []

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        gh_calls.append(args)
        if args[:2] == ("pr", "list"):
            return _ok("[]")
        return _ok(f"{PR_URL}/{len(gh_calls)}\n")

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    pr.open_pr(con, repo, cfg, "ld-1")

    # Once PR_OPEN, slot, lane, touches, and blocked_by are all released
    rw_after = core.ready_work(con, "g2", now=T0, config=cfg)
    assert rw_after["active"] == []
    assert [item["phase"] for item in rw_after["queue"]] == ["ld-2"]

    # Starting ld-2 stacks it on ld-1's branch and inherits ld-1's commits
    started = core.start_phase(con, repo, "g2", "ld-2", now=T0, config=cfg)
    assert started["base_branch"] == "integ"
    assert (started["stacked_on"], started["stacked_branch"]) == ("ld-1", "feat/t-ld-1")
    wt2 = Path(started["worktree"])
    assert (wt2 / "a.txt").read_text() == "ajuste legaldesk\n"

    # base_branch stays the root base through plan sync / upsert_phase
    core.upsert_phase(
        con,
        "ld-2",
        plan="t",
        phase="ld-2",
        slug="ld-2",
        title="fase ld-2",
        instructions="inst",
        base_branch="integ",
        branch="feat/t-ld-2",
        lane="api",
        touches=["b.txt"],
        blocked_by=["ld-1"],
    )
    base = con.execute("SELECT base_branch FROM phases WHERE id='ld-2'").fetchone()[0]
    assert base == "integ"

    # Committing b.txt passes touches check (a.txt from ld-1 is not counted in ld-2's diff)
    commit_file(wt2, "b.txt", "stack step 2\n")
    r2 = core.request_review(con, wt2, "g2", "stack 2", "pytest ok", now=T0)
    assert r2["files"] == ["b.txt"]
    core.claim_review(con, "c1", r2["review"], T0)
    core.submit_review(con, repo, "c1", r2["review"], "approved", now=T0)

    # Opening PR for ld-2 targets ld-1's branch on GitHub
    pr.open_pr(con, repo, cfg, "ld-2")
    create_calls = [c for c in gh_calls if c[:2] == ("pr", "create")]
    assert "--base" in create_calls[-1]
    base_idx = create_calls[-1].index("--base")
    assert create_calls[-1][base_idx + 1] == "feat/t-ld-1"

    # Parent branch ld-1 can still request a new review (not falsely treated as protected base)
    commit_file(wt1, "a.txt", "ajuste pos review PR\n")
    r1_again = core.request_review(con, wt1, "g1", "fix pr comment", "pytest ok", now=T0)
    assert r1_again["phase"] == "ld-1"


def test_multiple_pr_open_blockers_cannot_stack_until_one_merges(repo, tmp_path, monkeypatch):
    db = tmp_path / "diamond.db"
    con = core.open_db(db)
    core.seed(
        con,
        repo,
        [
            phase("p1", base_branch="integ", touches=["p1.txt"]),
            phase("p2", base_branch="integ", touches=["p2.txt"]),
            phase("p3", base_branch="integ", touches=["p3.txt"], blocked_by=["p1", "p2"]),
        ],
    )
    monkeypatch.setattr(
        pr,
        "_run_gh",
        lambda _r, *a: _ok("[]" if a[:2] == ("pr", "list") else f"{PR_URL}\n"),
    )
    cfg = Config(max_agents=3, merge=MergeCfg(strategy="pr"))
    for pid, fname in (("p1", "p1.txt"), ("p2", "p2.txt")):
        wt = Path(core.start_phase(con, repo, f"g-{pid}", pid, now=T0, config=cfg)["worktree"])
        commit_file(wt, fname, "ok\n")
        rev = core.request_review(con, wt, f"g-{pid}", "s", "t", now=T0)["review"]
        core.claim_review(con, "c1", rev, T0)
        core.submit_review(con, repo, "c1", rev, "approved", now=T0)
        pr.open_pr(con, repo, cfg, pid)

    rw = core.ready_work(con, "g3", now=T0, config=cfg)
    assert rw["queue"] == []
    assert any(w["phase"] == "p3" and "multiple PR_OPEN" in w["reason"] for w in rw["waiting"])
    with pytest.raises(BifrostError) as exc:
        core.start_phase(con, repo, "g3", "p3", now=T0, config=cfg)
    assert exc.value.code == "PHASE_BLOCKED"


def test_sync_prs_marks_squash_merged_pr_as_merged(approved_phase, repo, monkeypatch):
    con, _, _, review_id = approved_phase
    squash_sha = "deadbeef" * 5

    def fake_gh(_repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("pr", "list"):
            return _ok("[]")
        if args[:2] == ("pr", "create"):
            return _ok(f"{PR_URL}\n")
        if args[:2] == ("pr", "view"):
            return _ok(json.dumps({"state": "MERGED", "mergeCommit": {"oid": squash_sha}}))
        raise AssertionError(args)

    monkeypatch.setattr(pr, "_run_gh", fake_gh)
    pr.open_pr(con, repo, Config(merge=MergeCfg(strategy="pr")), "ld-1")
    summary = pr.sync_prs(con, repo)

    assert summary["checked"] == 1
    assert summary["merged"] == [{"phase": "ld-1", "pr_url": PR_URL, "sha": squash_sha}]
    assert core.phase_status(con, "ld-1") == "MERGED"
    assert con.execute("SELECT merged_sha FROM phases WHERE id='ld-1'").fetchone()[0] == squash_sha
    verdict = con.execute("SELECT verdict FROM reviews WHERE id=?", (review_id,)).fetchone()[0]
    assert verdict == "merged"


def test_mark_pr_merged_manual_fallback(approved_phase, repo, monkeypatch):
    con, _, _, _ = approved_phase
    monkeypatch.setattr(
        pr,
        "_run_gh",
        lambda _r, *a: _ok("[]" if a[:2] == ("pr", "list") else f"{PR_URL}\n"),
    )
    pr.open_pr(con, repo, Config(merge=MergeCfg(strategy="pr")), "ld-1")
    with pytest.raises(BifrostError) as e:
        pr.mark_pr_merged(con, repo, "ld-1", sha="cafebabe" * 5)
    assert e.value.code == "MERGE_SHA_UNKNOWN" and core.phase_status(con, "ld-1") == "PR_OPEN"
    res = pr.mark_pr_merged(con, repo, "ld-1", sha=git(repo, "rev-parse", "origin/integ"))
    assert res["merge"] == "ok"
    assert core.phase_status(con, "ld-1") == "MERGED"


def test_cli_merge_refuses_when_strategy_is_pr_and_pr_commands_work(
    approved_phase, repo, capsys, monkeypatch
):
    _, db, _, _ = approved_phase
    cfg_file = repo / ".bifrost" / "config.toml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text('[merge]\nstrategy = "pr"\n', encoding="utf-8")

    # Direct `bifrost merge` refuses with guidance to use `bifrost pr open`
    code = cli.main(["--repo", str(repo), "--db", str(db), "merge", "ld-1"])
    out, err = capsys.readouterr()
    assert code == 1
    assert "bifrost pr open ld-1" in err

    # `bifrost pr open` succeeds without TTY by default (pr_require_owner = false)
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    monkeypatch.setattr(
        pr,
        "_run_gh",
        lambda _r, *a: _ok("[]" if a[:2] == ("pr", "list") else f"{PR_URL}\n"),
    )
    code = cli.main(["--repo", str(repo), "--db", str(db), "pr", "open", "ld-1"])
    out, err = capsys.readouterr()
    assert code == 0, err
    payload = json.loads(out)
    assert payload["pr_url"] == PR_URL

    # `bifrost pr mark-merged` closes it manually, for the owner only
    assert cli.main(["--repo", str(repo), "--db", str(db), "pr", "mark-merged", "ld-1"]) == 1
    assert "MERGE_NEEDS_OWNER" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    code = cli.main(["--repo", str(repo), "--db", str(db), "pr", "mark-merged", "ld-1"])
    out, err = capsys.readouterr()
    assert code == 0, err
    assert json.loads(out)["merge"] == "ok"


def test_cli_pr_open_requires_owner_only_when_configured(approved_phase, repo, capsys, monkeypatch):
    _, db, _, _ = approved_phase
    cfg_file = repo / ".bifrost" / "config.toml"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text('[merge]\nstrategy = "pr"\npr_require_owner = true\n', encoding="utf-8")

    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    code = cli.main(["--repo", str(repo), "--db", str(db), "pr", "open", "ld-1"])
    _, err = capsys.readouterr()
    assert code == 1
    assert "MERGE_NEEDS_OWNER" in err


def test_tui_overview_format_dash_and_pr_sync_action(approved_phase, repo, monkeypatch):
    from bifrost import overview
    from bifrost.tui import actions, dash
    from bifrost.tui import format as tui_fmt

    con, db, _, _ = approved_phase
    monkeypatch.setattr(
        pr,
        "_run_gh",
        lambda _r, *a: _ok("[]" if a[:2] == ("pr", "list") else f"{PR_URL}\n"),
    )
    cfg = Config(merge=MergeCfg(strategy="pr"))
    pr.open_pr(con, repo, cfg, "ld-1")
    core.start_phase(con, repo, "g2", "ld-2", now=T0, config=cfg)

    project = overview.Project(id="ld", name="legaldesk", db=db, has_db=True, repo=repo)
    items = overview.queue(project, now=T0)
    by_id = {i.id: i for i in items}
    assert by_id["ld-1"].status == "PR_OPEN"
    assert by_id["ld-1"].pr_url == PR_URL
    assert by_id["ld-2"].stacked_on == "ld-1"

    # Dedicated PR open group
    groups = tui_fmt.order_queue(items, overview.queue_facts(project))
    assert any(g.key == "pr_open" and [i.id for i in g.items] == ["ld-1"] for g in groups)

    # Phase detail shows pr url and stacked_on
    d1 = tui_fmt.detail_text(overview.phase_detail(project, "ld-1", now=T0), ascii_only=True)
    d2 = tui_fmt.detail_text(overview.phase_detail(project, "ld-2", now=T0), ascii_only=True)
    assert f"pr: {PR_URL}" in d1
    assert "stacked on: ld-1" in d2

    # Dash KPIs, Fronts, and Attention reflect PR_OPEN
    kpis = dash.compute_kpis(items, [], [], 0, None)
    assert kpis.pr_open == 1
    assert "PR 1" in dash.format_kpi_strip(kpis, scope="proj", wide=True, ascii_only=True)
    assert "PR 1" in dash.format_kpi_rich(kpis, scope="proj", wide=True, ascii_only=True).plain
    fronts = dash.compute_fronts(items)
    assert fronts[0].review == 1  # ld-1 PR_OPEN counted in review, not open
    attn = dash.build_attention(items, [], ascii_only=True)
    assert any(a.kind == "PR" and a.ref == "ld-1" and "#42" in a.detail for a in attn)

    # TUI pr_sync action marks PR merged
    monkeypatch.setattr(
        pr,
        "_run_gh",
        lambda _r, *a: _ok(json.dumps({"state": "MERGED", "mergeCommit": {"oid": "a" * 40}})),
    )
    done = actions.pr_sync(db, repo)
    assert "1 merged" in done.message
    assert core.phase_status(con, "ld-1") == "MERGED"
