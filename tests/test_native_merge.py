"""Native `bifrost merge`: head == approved review, checks, merge --no-ff into the PHASE's base,
push, MERGED verified in git, `depois` hooks. Branch outside the pattern, base `staging`."""

import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import cli, core
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_phase
from tests.conftest import commit_file, git
from tests.test_cli import phase, run

T0 = 1_000_000.0
# does not match the `pjc-<UT>` the extractor's integrar.sh assumes
BRANCH = "feat/cancel-1-1-perfect"


@pytest.fixture
def built(repo, tmp_path):
    """Phase `cancel-1.1` APPROVED on base `staging`, with an integration checkout in a worktree."""
    git(repo, "branch", "staging", "origin/integ")
    git(repo, "push", "-q", "origin", "staging")
    db = tmp_path / "m.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("cancel-1.1", base_branch="staging", branch=BRANCH)])
    data = core.start_phase(con, repo, "g1", "cancel-1.1", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "a.txt", "feito\n")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    integration_checkout = tmp_path / "integracao"
    git(repo, "worktree", "add", "-q", str(integration_checkout), "staging")
    return con, db, wt, integration_checkout, r["review"]


def cfg(integration_checkout, **kw):
    return Config(merge=MergeCfg(worktree=integration_checkout, **kw))


def py(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body)
    return f"{sys.executable} {p}"


def test_native_merge_integrates_into_phase_base_marks_merged_and_runs_hooks(built, repo, tmp_path):
    con, _, wt, integration_checkout, review = built
    mark = tmp_path / "check-cwd"
    after = tmp_path / "depois"
    checks = py(tmp_path, "c.py", f"import os;open(r'{mark}','w').write(os.getcwd())")
    hook = py(
        tmp_path, "h.py",
        f"import os;open(r'{after}','w').write('|'.join(os.environ[k] for k in "
        "('BIFROST_PHASE','BIFROST_FASE','BIFROST_BRANCH','BIFROST_BASE_BRANCH','BIFROST_REVIEW')))",
    )  # fmt: skip
    r = merge_phase(
        con, repo, cfg(integration_checkout, checks=(checks,), after=(hook,)), "cancel-1.1"
    )
    assert r["merge"] == "ok"
    head = git(wt, "rev-parse", "HEAD")
    git(repo, "fetch", "-q", "origin", "staging")
    assert git(repo, "merge-base", "--is-ancestor", head, "origin/staging") == ""  # on the remote
    assert len(git(repo, "log", "-1", "--format=%P", "origin/staging").split()) == 2  # --no-ff
    assert core.phase_status(con, "cancel-1.1") == "MERGED"
    assert con.execute("SELECT merged_sha FROM phases").fetchone()[0] == head
    # the checks run on the merged result, in the integration checkout
    assert mark.read_text() == str(integration_checkout.resolve())
    # the hook gets the new variable name and the old one (hooks written before the rename)
    assert after.read_text() == f"cancel-1.1|cancel-1.1|{BRANCH}|staging|{review}"


def test_refuses_if_branch_head_diverges_from_approved_review(built, repo):
    con, _, wt, integration_checkout, _ = built
    commit_file(wt, "b.txt", "depois da aprovação\n")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_HEAD_DIVERGED"
    assert core.phase_status(con, "cancel-1.1") != "MERGED"
    assert not (integration_checkout / "a.txt").exists()


def test_failing_check_refuses_and_does_not_merge(built, repo, tmp_path):
    con, _, _, integration_checkout, _ = built
    bad = py(tmp_path, "r.py", "print('FALHOU-AQUI');raise SystemExit(3)")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout, checks=(bad,)), "cancel-1.1")
    assert e.value.code == "MERGE_CHECK_FAILED" and "FALHOU-AQUI" in str(e.value)
    assert not (integration_checkout / "a.txt").exists()


def test_checkout_of_integration_branch_elsewhere_is_refused(built, repo, tmp_path):
    con, _, _, _, _ = built
    wrong = tmp_path / "errado"
    git(repo, "worktree", "add", "-q", str(wrong), "-b", "outra", "origin/integ")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(wrong), "cancel-1.1")
    assert e.value.code == "MERGE_WRONG_BASE" and "staging" in str(e.value)


def test_conflict_aborts_merge_and_leaves_base_clean(built, repo):
    con, _, _, integration_checkout, _ = built
    commit_file(integration_checkout, "a.txt", "outra coisa\n", "conflita")
    git(integration_checkout, "push", "-q", "origin", "staging")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_CONFLICT"
    assert git(integration_checkout, "status", "--porcelain") == ""
    assert core.phase_status(con, "cancel-1.1") != "MERGED"


def test_base_behind_is_updated_before_merge(built, repo, tmp_path):
    con, _, _, integration_checkout, _ = built
    other = tmp_path / "outro"
    source = git(repo, "remote", "get-url", "origin")
    subprocess.run(["git", "clone", "-q", "-b", "staging", source, str(other)], check=True)
    git(other, "config", "user.email", "t@t")
    git(other, "config", "user.name", "t")
    commit_file(other, "z.txt", "alheio\n")
    git(other, "push", "-q", "origin", "staging")
    merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert (integration_checkout / "z.txt").exists() and (integration_checkout / "a.txt").exists()


def test_cli_without_script_uses_merge_native(built, repo, tmp_path, monkeypatch):
    con, db, _, integration_checkout, _ = built
    con.close()
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(
        'branch_pattern = "wip/(?P<phase>.+)"\n[merge]\n'
        f'worktree = "{integration_checkout}"\nchecks = []\n'
    )
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert run(repo, db, "merge", "cancel-1.1") == 0
    con = core.open_db(db)
    assert core.phase_status(con, "cancel-1.1") == "MERGED"


def test_worktree_map_chooses_checkout_by_phase_base(built, repo, tmp_path):
    con, _, _, integration_checkout, _ = built
    other = tmp_path / "outro-wt"
    git(repo, "worktree", "add", "-q", str(other), "-b", "refactor", "origin/integ")
    c = Config(merge=MergeCfg(worktree=other, worktrees={"staging": integration_checkout}))
    assert merge_phase(con, repo, c, "cancel-1.1")["merge"] == "ok"  # map wins over `worktree`
    assert (integration_checkout / "a.txt").exists() and not (other / "a.txt").exists()


def test_config_reads_merge_worktrees_map(tmp_path):
    from bifrost import config

    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[merge.worktrees]\nstaging = "."\n"refactor/x" = ".claude/worktrees/integ"\n'
    )
    w = config.load(tmp_path).merge.worktrees
    assert w == {"staging": Path("."), "refactor/x": Path(".claude/worktrees/integ")}


def test_rejected_push_retries_after_fetching_remote_integrate(built, repo, tmp_path):
    con, _, _, integration_checkout, _ = built
    hook = repo.parent / "origem.git" / "hooks" / "pre-receive"
    mark = tmp_path / "ja-recusou"
    hook.write_text(f"#!/bin/sh\nif [ ! -e {mark} ]; then touch {mark}; exit 1; fi\n")
    hook.chmod(0o755)
    assert merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")["merge"] == "ok"
    assert mark.exists()


def test_doctor_repair_end_to_end_via_cli(built, repo, capsys):
    con, db, _, _, _ = built
    con.execute("DROP INDEX idx_reviews_one_open")
    for t in (1, 2):
        con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, created_at) VALUES ('cancel-1.1','g1','x','s','t','[]',1,?)",
            (T0 + t,),
        )
    con.close()
    assert run(repo, db, "doctor") == 1
    assert "open reviews" in capsys.readouterr().out
    run(repo, db, "doctor", "--repair")
    assert "marked SUPERSEDED" in capsys.readouterr().out
    c = core.open_db(db)
    assert core.phases_with_duplicate_review(c) == {}
