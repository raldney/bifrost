"""A plan approved before the code, a phase stacked on an approved one, a person as the reviewer,
a question to the owner, where the queue is held and the batch merge with bisection."""

import json
import sys

import pytest

from bifrost import cli, core, plan, plans, requests
from bifrost.config import Config, MergeCfg
from bifrost.core import BifrostError
from bifrost.merge import merge_batch, merge_phase
from tests.conftest import commit_file, git, phase

T0 = 1_000_000.0


def run(repo, db, capsys, *args):
    """Runs the CLI; returns (exit code, the JSON it printed or None)."""
    capsys.readouterr()
    code = cli.main(["--repo", str(repo), "--db", str(db), *args])
    out = capsys.readouterr().out
    return code, json.loads(out) if code == 0 and out.strip() else None


@pytest.fixture
def terminal(monkeypatch):
    """The owner at a terminal: what `plan-review` and `requests` ask for before deciding."""
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)


def started(con, repo, agent, phase_id, **kw):
    data = core.start_phase(con, repo, agent, phase_id, now=kw.pop("now", T0), **kw)
    return repo / data["worktree"].split("/projeto/")[-1], data


def approved(con, repo, agent, phase_id, file, content="x\n", reviewer="c1"):
    """Starts the phase, commits `file` and gets it APPROVED. Returns (worktree, review)."""
    wt, _ = started(con, repo, agent, phase_id)
    commit_file(wt, file, content)
    r = core.request_review(con, wt, agent, "resumo", "ok", now=T0)
    core.claim_review(con, reviewer, r["review"], T0)
    core.submit_review(con, repo, reviewer, r["review"], "approved", now=T0)
    return wt, r["review"]


def stacked(con, phase_id, parent, touches=("**",), **kw):
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=f"Fase {phase_id}",
        instructions="faça", base_branch="integ", touches=touches, stack_on=parent, **kw,
    )  # fmt: skip


def integration(repo):
    """The repository itself as the integration checkout: on `integ`, worktrees ignored."""
    (repo / ".git" / "info" / "exclude").write_text(".claude/\n")
    git(repo, "checkout", "-q", "integ")


# ── the plan before the code ─────────────────────────────────────────────────────────────────

PLAN = Config(plan_review=True)


def test_a_code_review_is_refused_until_the_plan_is_approved(con, repo):
    phase(con, "a")
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=PLAN)
    assert e.value.code == "PLAN_NOT_APPROVED"
    sent = plans.submit(con, "g1", "a", "change a.txt, test with pytest", T0)
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=PLAN)
    assert e.value.code == "PLAN_NOT_APPROVED"  # sent is not approved
    plans.decide(con, "c1", sent["plan"], "approved", config=PLAN, now=T0)
    assert core.request_review(con, wt, "g1", "resumo", "ok", now=T0, config=PLAN)["phase"] == "a"


def test_the_queue_tells_the_agent_to_send_and_then_to_fix_the_plan(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")

    def actions():
        queue = core.ready_work(con, "g1", T0, config=PLAN)["queue"]
        return [(x["action"], x["phase"]) for x in queue]

    assert actions() == [("submit_plan", "a")]
    sent = plans.submit(con, "g1", "a", "plano", T0)
    assert actions() == []  # waiting for the verdict
    plans.decide(con, "c1", sent["plan"], "changes_requested", notes="falta o teste", config=PLAN)
    (item,) = core.ready_work(con, "g1", T0, config=PLAN)["queue"]
    assert (item["action"], item["notes"]) == ("fix_plan", "falta o teste")
    assert core.ready_work(con, "g1", T0)["queue"] == []  # nothing is asked without plan_review


def test_one_unit_can_ask_for_a_plan_alone(con, repo):
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="A", instructions="x", base_branch="integ",
        touches=("**",), plan_review=True,
    )  # fmt: skip
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert e.value.code == "PLAN_NOT_APPROVED"
    (row,) = core.status(con, T0)["phases"]
    assert row["plan"] == "missing"


def test_a_pending_plan_is_replaced_and_an_approved_one_is_final(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")
    first = plans.submit(con, "g1", "a", "v1", T0)
    second = plans.submit(con, "g1", "a", "v2", T0)
    assert plans.listing(con, "g1")["mine"][0]["text"] == "v2"
    with pytest.raises(BifrostError) as e:  # the verdict was for the text that was read
        plans.decide(con, "c1", first["plan"], "approved")
    assert e.value.code == "PLAN_DECIDED"
    assert [r["plan"] for r in plans.listing(con, "c1")["to_review"]] == [second["plan"]]
    first = second
    plans.decide(con, "c1", first["plan"], "approved")
    with pytest.raises(BifrostError) as e:
        plans.submit(con, "g1", "a", "v3", T0)
    assert e.value.code == "PLAN_ALREADY_APPROVED"
    with pytest.raises(BifrostError) as e:
        plans.decide(con, "c2", first["plan"], "approved")
    assert e.value.code == "PLAN_DECIDED"


def test_who_may_send_and_who_may_decide_a_plan(con, repo):
    phase(con, "a")
    started(con, repo, "claude-1", "a")
    with pytest.raises(BifrostError) as e:
        plans.submit(con, "g2", "a", "plano", T0)
    assert e.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    with pytest.raises(BifrostError) as e:
        plans.submit(con, "claude-1", "a", "  ", T0)
    assert e.value.code == "PLAN_EMPTY"
    sent = plans.submit(con, "claude-1", "a", "plano", T0)["plan"]
    refusals = {}
    for reviewer, cfg, kw in (
        ("claude-1", Config(), {}),
        ("claude-2", Config(review_other_family=True), {}),
        ("gemini-1", Config(plan_reviewer="owner"), {}),
        ("gemini-1", Config(), {"verdict": "changes_requested"}),
        ("gemini-1", Config(), {"verdict": "merged"}),
    ):
        with pytest.raises(BifrostError) as e:
            plans.decide(con, reviewer, sent, kw.get("verdict", "approved"), config=cfg)
        refusals[(reviewer, cfg.plan_reviewer, kw.get("verdict"))] = e.value.code
    assert list(refusals.values()) == [
        "REVIEWER_IS_AUTHOR", "REVIEWER_SAME_FAMILY", "PLAN_OWNER_ONLY", "NOTES_REQUIRED",
        "VERDICT_INVALID",
    ]  # fmt: skip
    owner_only = Config(plan_reviewer="owner")
    assert plans.listing(con, "gemini-1", config=owner_only)["to_review"] == []
    assert [p["plan"] for p in plans.listing(con, "gemini-1")["to_review"]] == [sent]
    assert plans.listing(con, "claude-1")["to_review"] == []  # not its own
    done = plans.decide(con, core.OWNER, sent, "approved", owner=True, config=owner_only)
    assert done["verdict"] == "approved"


def test_the_owner_lists_and_decides_plans_from_the_cli(con, repo, tmp_path, capsys, terminal):
    db = tmp_path / "estado" / "state.db"
    phase(con, "a")
    started(con, repo, "g1", "a")
    sent = plans.submit(con, "g1", "a", "plano", T0)["plan"]
    code, out = run(repo, db, capsys, "plan-review")
    assert code == 0 and [p["plan"] for p in out] == [sent]
    code, out = run(repo, db, capsys, "plan-review", "return", str(sent), "--notes", "refaça")
    assert code == 0 and out["verdict"] == "changes_requested"
    assert core.plan_state(con, "a") == "changes_requested"
    again = plans.submit(con, "g1", "a", "plano 2", T0)["plan"]
    assert again != sent  # a returned plan stays as history
    code, out = run(repo, db, capsys, "plan-review", "approve", str(again))
    assert code == 0 and core.plan_state(con, "a") == "approved"


def test_config_reads_plan_review_and_refuses_an_unknown_reviewer(repo):
    file = repo / ".bifrost" / "config.toml"
    file.parent.mkdir()
    file.write_text('plan_review = true\nplan_reviewer = "owner"\n')
    from bifrost import config

    cfg = config.load(repo)
    assert (cfg.plan_review, cfg.plan_reviewer) == (True, "owner")
    file.write_text('plan_reviewer = "ninguem"\n')
    with pytest.raises(BifrostError, match="plan_reviewer"):
        config.load(repo)


# ── a phase stacked on an approved one ───────────────────────────────────────────────────────


def test_a_stacked_phase_starts_from_its_approved_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    phase(con, "c", blocked_by=("a",))
    wt_a, _ = started(con, repo, "g1", "a")
    commit_file(wt_a, "a.txt", "da mãe\n")
    r = core.request_review(con, wt_a, "g1", "resumo", "ok", now=T0)
    with pytest.raises(BifrostError) as e:  # in review is not approved yet
        core.start_phase(con, repo, "g2", "b", now=T0)
    assert e.value.code == "PHASE_BLOCKED"
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    queue = core.ready_work(con, "g2", T0)
    assert [x["phase"] for x in queue["queue"]] == ["b"]  # `c` only depends: it still waits
    assert {"phase": "c", "reason": "waits for a"} in queue["waiting"]
    wt_b, data = started(con, repo, "g2", "b")
    assert (data["stacked_on"], data["stacked_branch"]) == ("a", "feat/t-a")
    assert (wt_b / "a.txt").read_text() == "da mãe\n"  # grew from the parent's branch


def test_the_review_of_a_stacked_phase_shows_only_its_own_work(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b, _ = started(con, repo, "g2", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g2", "resumo", "ok", now=T0)
    assert (r["files"], r["commits"]) == (["b.txt"], 1)
    (waiting,) = core.list_pending(con, T0)
    parent_branch = con.execute("SELECT branch FROM phases WHERE id='a'").fetchone()[0]
    assert (waiting["compare_with"], waiting["stacked_on"]) == (parent_branch, "a")
    # the reviewer's diff against it is the phase's own work, as `files` says
    diff = git(wt_b, "diff", "--name-only", f"{waiting['compare_with']}...{waiting['head_sha']}")
    assert diff.split() == ["b.txt"]
    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")  # merged: like any other phase
    (waiting,) = core.list_pending(con, T0)
    assert waiting["compare_with"] == "integ" and "stacked_on" not in waiting


def test_a_stacked_phase_is_not_merged_before_its_parent(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    approved(con, repo, "g1", "a", "a.txt")
    wt_b, _ = started(con, repo, "g2", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g2", "resumo", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    integration(repo)
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, Config(), "b")
    assert e.value.code == "MERGE_PARENT_PENDING"
    merge_phase(con, repo, Config(), "a")
    merge_phase(con, repo, Config(), "b")  # no rebase: its history already holds the parent's
    assert [core.phase_status(con, x) for x in ("a", "b")] == ["MERGED", "MERGED"]
    assert (repo / "a.txt").exists() and (repo / "b.txt").exists()


def test_status_says_when_the_parent_moved_under_a_stacked_phase(con, repo):
    phase(con, "a")
    stacked(con, "b", "a")
    wt_a, _ = approved(con, repo, "g1", "a", "a.txt")
    started(con, repo, "g2", "b")

    def row():
        return next(x for x in core.status(con, T0, repo=repo)["phases"] if x["id"] == "b")

    assert (row()["stacked_on"], row()["parent_moved"]) == ("a", False)
    commit_file(wt_a, "a2.txt")
    assert row()["parent_moved"] is True


def test_stacking_needs_the_same_base_and_adds_the_dependency(con):
    phase(con, "a")
    with pytest.raises(BifrostError) as e:
        core.upsert_phase(
            con, "b", plan="t", phase="b", slug="b", title="B", instructions="x",
            base_branch="outra", stack_on="a",
        )  # fmt: skip
    assert e.value.code == "PHASE_FIELD_INVALID"
    stacked(con, "b", "a")
    assert core.blockers(con, "b", T0) == ["a"]


def test_a_unit_declares_stack_on_plan_review_and_review(tmp_path):
    units = tmp_path / "u"
    units.mkdir()
    (units / "ut-1.md").write_text('+++\nid = "p-1"\ntitle = "A"\n+++\n')
    (units / "ut-2.md").write_text(
        '+++\nid = "p-2"\ntitle = "B"\nstack_on = "p-1"\nplan_review = true\n'
        'review = "human"\n+++\n'
    )
    _, b = plan.read_units(units)
    assert (b.stack_on, b.depends_on, b.plan_review, b.review) == ("p-1", ("p-1",), True, "human")
    (units / "ut-2.md").write_text('+++\nid = "p-2"\ntitle = "B"\nreview = "none"\n+++\n')
    with pytest.raises(BifrostError, match="review = 'none'"):
        plan.read_units(units)


def test_a_unit_that_absorbs_the_one_it_stacks_on_stacks_on_nothing(tmp_path):
    units = tmp_path / "u"
    units.mkdir()
    (units / "ut-1.md").write_text('+++\nid = "p-1"\ntitle = "A"\n+++\n')
    (units / "ut-2.md").write_text(
        '+++\nid = "p-2"\ntitle = "B"\nstack_on = "p-1"\nabsorbs = ["p-1"]\n+++\n'
    )
    (only,) = plan.read_units(units)
    assert (only.id, only.stack_on, only.depends_on) == ("p-2", None, ())


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('checks = "true"', "'checks' must be a list"),
        ("checks = [1]", "'checks' must be a list"),
        ('plan_review = "false"', "plan_review must be true or false"),
        ('stack_on = ["p-1"]', "stack_on must be the id"),
    ],
)
def test_a_unit_with_a_field_of_the_wrong_type_is_refused(tmp_path, line, message):
    file = tmp_path / "ut-1.md"
    file.write_text(f'+++\nid = "p-1"\ntitle = "A"\n{line}\n+++\n')
    with pytest.raises(BifrostError, match=message):
        plan.read_unit(file)


# ── a person as the reviewer ─────────────────────────────────────────────────────────────────


def test_a_human_review_phase_is_claimed_by_the_owner_only(con, repo):
    core.upsert_phase(
        con, "a", plan="t", phase="a", slug="a", title="A", instructions="x", base_branch="integ",
        touches=("**",), review="human",
    )  # fmt: skip
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    assert core.list_pending(con, T0)[0]["reviewer"] == "human"
    with pytest.raises(BifrostError) as e:
        core.claim_review(con, "c1", r["review"], T0)
    assert e.value.code == "REVIEW_HUMAN_ONLY"
    core.claim_review(con, core.OWNER, r["review"], T0)
    core.submit_review(con, repo, core.OWNER, r["review"], "approved", now=T0)
    assert core.phase_status(con, "a", T0) == "APPROVED"
    assert core.status(con, T0)["phases"][0]["review"] == "human"


def test_claiming_as_the_owner_needs_a_terminal(con, repo, tmp_path, capsys, monkeypatch):
    phase(con, "a")
    db = tmp_path / "estado" / "state.db"
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    assert cli.main(["--repo", str(repo), "--db", str(db), "claim", "1", "--agent", "owner"]) == 1
    assert "interactive terminal" in capsys.readouterr().err


def test_an_unknown_review_mode_is_refused(con):
    with pytest.raises(BifrostError) as e:
        core.upsert_phase(
            con, "a", plan="t", phase="a", slug="a", title="A", instructions="x",
            base_branch="integ", review="none",
        )  # fmt: skip
    assert e.value.code == "PHASE_FIELD_INVALID"


# ── a question to the owner ──────────────────────────────────────────────────────────────────


def test_a_phase_waiting_for_the_owner_is_not_stalled(con, repo, tmp_path, capsys, terminal):
    import time

    phase(con, "a")
    now = time.time()
    core.start_phase(con, repo, "g1", "a", now=now)
    later = now + 3 * 60 * 60
    con.execute("UPDATE phases SET lease_until=?", (later + 60,))
    assert core.status(con, later, repo=repo)["phases"][0]["stalled"] is True
    asked = requests.ask_owner(con, "g1", "a", "posso trocar a lib?", later)
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert (row["stalled"], row["needs_answer"]) == (False, True)
    db = tmp_path / "estado" / "state.db"
    code, _ = run(repo, db, capsys, "requests", "answer", str(asked["request"]))
    assert code == 1  # a question needs the answer text
    code, out = run(
        repo, db, capsys, "requests", "answer", str(asked["request"]), "--answer", "pode"
    )
    assert code == 0 and out["status"] == "answered"
    (mine,) = requests.listing(con, agent="g1")
    assert (mine["question"], mine["answer"]) == ("posso trocar a lib?", "pode")
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert "needs_answer" not in row and row["stalled"] is True


def test_only_the_holder_asks_and_the_question_cannot_be_empty(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g2", "a", "?")
    assert e.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g1", "a", " ")
    assert e.value.code == "REQUEST_DATA_REQUIRED"


# ── where the queue is held ──────────────────────────────────────────────────────────────────


def test_blocking_lists_who_holds_the_queue_and_the_contended_paths(con, repo, tmp_path, capsys):
    phase(con, "a", touches=("src/api/**",))
    phase(con, "b", blocked_by=("a",), touches=("src/api/rotas.py",))
    phase(con, "c", blocked_by=("a",), touches=("docs/**",))
    phase(con, "d", blocked_by=("c",), touches=("web/**",))
    started(con, repo, "g1", "a")
    held = core.blocking(con, T0 + 600)
    assert held["phases"] == [
        {"phase": "a", "status": "IN_PROGRESS", "agent": "g1", "blocks": ["b", "c"], "minutes": 10},
        {"phase": "c", "status": "OPEN", "agent": None, "blocks": ["d"], "minutes": None},
    ]
    assert held["paths"] == [
        {"path": "src/api/**", "phases": ["a", "b"]},
        {"path": "src/api/rotas.py", "phases": ["a", "b"]},
    ]
    assert core.blocking(con, T0, config=Config(shared_paths=("src/api/**",)))["paths"] == []
    db = tmp_path / "estado" / "state.db"
    assert cli.main(["--repo", str(repo), "--db", str(db), "stats"]) == 0
    text = capsys.readouterr().out
    assert "holding the queue" in text and "-> b, c" in text and "src/api/**: a, b" in text


# ── the batch merge ──────────────────────────────────────────────────────────────────────────


def batch_cfg(tmp_path, body=None):
    """`[merge].checks` = a script run in the integration checkout (the repo itself)."""
    script = tmp_path / "check.py"
    script.write_text(body or "pass\n")
    return Config(merge=MergeCfg(checks=(f"{sys.executable} {script}",)))


def three_approved(con, repo, contents=("x\n", "x\n", "x\n")):
    for name, content in zip("abc", contents, strict=True):
        phase(con, name, touches=(f"{name}.txt",))
        approved(con, repo, f"g-{name}", name, f"{name}.txt", content)
    integration(repo)


def test_batch_merges_everything_with_one_run_of_the_checks(con, repo, tmp_path):
    three_approved(con, repo)
    runs = tmp_path / "runs"
    cfg = batch_cfg(tmp_path, f"open(r'{runs}', 'a').write('x')\n")
    r = merge_batch(con, repo, cfg, ["a", "b", "c"])
    assert r == {"merged": ["a", "b", "c"], "returned": [], "skipped": [], "failed": []}
    assert runs.read_text() == "x"  # once, on the combined result
    assert [core.phase_status(con, x) for x in "abc"] == ["MERGED"] * 3
    git(repo, "fetch", "-q", "origin", "integ")
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/integ")


def test_batch_finds_the_phase_that_breaks_the_result_and_merges_the_rest(con, repo, tmp_path):
    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    body = (
        "import pathlib, sys\n"
        "bad = [p.name for p in pathlib.Path('.').glob('*.txt') if 'QUEBRA' in p.read_text()]\n"
        "print('broken by', bad)\nsys.exit(1 if bad else 0)\n"
    )
    r = merge_batch(con, repo, batch_cfg(tmp_path, body), ["a", "b", "c"])
    assert r["merged"] == ["a", "c"] and r["skipped"] == []
    (back,) = r["returned"]
    assert back["phase"] == "b"
    assert [core.phase_status(con, x) for x in "abc"] == ["MERGED", "CHANGES_REQUESTED", "MERGED"]
    message = core.inbox(con, "g-b", T0)[-1]  # after the approval it had not acknowledged
    assert message["review"] == back["review"] and "broken by ['b.txt']" in message["notes"]
    assert not (repo / "b.txt").exists() and (repo / "c.txt").exists()


def test_batch_does_not_blame_a_phase_for_a_base_that_already_fails(con, repo, tmp_path):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, batch_cfg(tmp_path, "raise SystemExit(2)\n"), ["a", "b", "c"])
    assert e.value.code == "MERGE_CHECK_FAILED"
    assert [core.phase_status(con, x) for x in "abc"] == ["APPROVED"] * 3
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""


def test_batch_returns_a_conflict_and_leaves_out_what_was_stacked_on_it(con, repo, tmp_path):
    phase(con, "a", touches=("a.txt",))
    stacked(con, "b", "a", touches=("b.txt",))
    phase(con, "c", touches=("c.txt",))
    approved(con, repo, "g-a", "a", "a.txt", "da fase\n")
    wt_b, _ = started(con, repo, "g-b", "b")
    commit_file(wt_b, "b.txt")
    r = core.request_review(con, wt_b, "g-b", "resumo", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    approved(con, repo, "g-c", "c", "c.txt")
    integration(repo)
    commit_file(repo, "a.txt", "de outra pessoa\n")  # the base moved under `a`
    git(repo, "push", "-q", "origin", "integ")
    r = merge_batch(con, repo, batch_cfg(tmp_path), ["a", "b", "c"])
    assert r["merged"] == ["c"]
    assert [x["phase"] for x in r["returned"]] == ["a"]
    assert r["skipped"] == [{"phase": "b", "reason": "stacked on a, left out"}]
    assert [core.phase_status(con, x) for x in "abc"] == [
        "CHANGES_REQUESTED", "APPROVED", "MERGED",
    ]  # fmt: skip


def test_the_queue_puts_a_parent_before_the_phase_stacked_on_it(
    con, repo, tmp_path, capsys, monkeypatch
):
    phase(con, "z", touches=("z.txt",))
    core.upsert_phase(
        con, "b", plan="t", phase="b", slug="b", title="B", instructions="x", base_branch="integ",
        touches=("b.txt",), stack_on="z", priority=1,
    )  # fmt: skip
    approved(con, repo, "g-z", "z", "z.txt")
    approved(con, repo, "g-b", "b", "b.txt")
    integration(repo)
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text('[merge]\nchecks = ["true"]\n')
    git(repo, "add", ".bifrost/config.toml")
    git(repo, "commit", "-qm", "merge checks")
    git(repo, "push", "-q", "origin", "integ")
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr(cli.owner, "ask_terminal", lambda _q: True)
    db = tmp_path / "estado" / "state.db"
    code, out = run(repo, db, capsys, "merge", "--queue", "--batch")
    assert code == 0
    assert out == {"merged": ["z", "b"], "returned": [], "skipped": [], "failed": []}


# ── the terminal UI shows the same facts ─────────────────────────────────────────────────────


def test_the_phase_detail_shows_the_notes_and_the_evidence(con, repo, tmp_path):
    from bifrost import overview
    from bifrost.config import ReviewGate
    from bifrost.tui import format as fmt

    phase(con, "a")
    stacked(con, "b", "a", plan_review=True, review="human")
    approved(con, repo, "g1", "a", "a.txt")
    wt, _ = started(con, repo, "g2", "b")
    requests.ask_owner(con, "g2", "b", "qual lib?", T0)
    plans.decide(con, "c1", plans.submit(con, "g2", "b", "plano", T0)["plan"], "approved")
    commit_file(wt, "b.txt")
    ok = f'{sys.executable} -c "print(1)"'
    cfg = Config(review_gate=ReviewGate(verify=(ok,)))
    core.request_review(con, wt, "g2", "resumo", "ok", now=T0, config=cfg)
    db = tmp_path / "estado" / "state.db"
    project = overview.Project(id="p", name="p", db=db, has_db=True, repo=repo)
    detail = overview.phase_detail(project, "b", T0)
    assert detail.notes == (
        "needs answer (request 1): qual lib?", "plan: approved", "stacked on: a", "reviewer: human",
    )  # fmt: skip
    assert detail.last_review is not None
    (line,) = detail.last_review.evidence
    assert line.startswith("check exit 0 (") and line.endswith(ok)
    text = fmt.detail_text(detail, ascii_only=True)
    assert "stacked on: a\n" in text and f"  {line}" in text


def test_the_tui_reads_a_database_written_before_this_version(con, repo, tmp_path):
    from bifrost import overview

    phase(con, "a")
    phase(con, "b", blocked_by=("a",))
    wt, _ = started(con, repo, "g1", "a")
    commit_file(wt, "a.txt")
    core.request_review(con, wt, "g1", "resumo", "ok", now=T0)
    for column in ("stacked_on", "plan_review", "review_mode", "checks", "slot"):
        con.execute(f"ALTER TABLE phases DROP COLUMN {column}")
    con.execute("ALTER TABLE reviews DROP COLUMN evidence")
    con.execute("DROP TABLE plans")
    con.execute("DROP TABLE requests")
    con.commit()
    db = tmp_path / "estado" / "state.db"
    project = overview.Project(id="p", name="p", db=db, has_db=True, repo=repo)
    detail = overview.phase_detail(project, "b", T0)
    assert detail.blocked_by == ("a",) and detail.notes == ()
    (pending,) = overview.pending_reviews(project, T0)
    assert pending.phase == "a"
    assert [item.id for item in overview.queue(project, T0)] == ["a", "b"]


def test_claiming_from_the_tui_follows_the_repository_rules(con, repo, tmp_path):
    from bifrost.tui import actions

    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text("review_other_family = true\n")
    phase(con, "a")
    wt, _ = started(con, repo, "claude-1", "a")
    commit_file(wt, "a.txt")
    review = core.request_review(con, wt, "claude-1", "resumo", "ok", now=T0)["review"]
    db = tmp_path / "estado" / "state.db"
    with pytest.raises(BifrostError) as e:
        actions.claim(db, "claude-2", review, repo=repo)
    assert e.value.code == "REVIEWER_SAME_FAMILY"
    actions.claim(db, "gemini-1", review, repo=repo)


def test_answering_a_scope_request_grants_nothing(con, repo, tmp_path, capsys, terminal):
    phase(con, "a", touches=("a.txt",))
    started(con, repo, "g1", "a")
    scope = requests.request_scope(con, "g1", "a", ["src/auth/**"], "preciso")["request"]
    asked = requests.ask_owner(con, "g1", "a", "posso?", T0)["request"]
    db = tmp_path / "estado" / "state.db"
    code, _ = run(repo, db, capsys, "requests", "answer", str(scope), "--answer", "não")
    assert code == 1
    code, _ = run(repo, db, capsys, "requests", "grant", str(asked), "--answer", "sim")
    assert code == 1
    statuses = [r["status"] for r in requests.listing(con, agent="g1")]
    assert statuses == ["open", "open"]
    assert core.phase_card(con, "a")["touches"] == ["a.txt"]
    with pytest.raises(BifrostError) as e:
        requests.decide(con, scope, grant=True, answering=True)
    assert e.value.code == "REQUEST_KIND_MISMATCH"


def test_the_owner_answers_need_a_terminal(con, repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    phase(con, "a")
    started(con, repo, "g1", "a")
    sent = plans.submit(con, "g1", "a", "plano", T0)["plan"]
    scope = requests.request_scope(con, "g1", "a", ["b.txt"], "preciso")["request"]
    db = tmp_path / "estado" / "state.db"
    assert run(repo, db, capsys, "plan-review", "approve", str(sent))[0] == 1
    assert run(repo, db, capsys, "requests", "grant", str(scope))[0] == 1
    assert core.plan_state(con, "a") == "pending"
    assert requests.listing(con, agent="g1")[0]["status"] == "open"
    assert run(repo, db, capsys, "plan-review")[0] == 0  # reading needs no terminal
    assert run(repo, db, capsys, "requests")[0] == 0


def test_batch_does_not_call_a_refused_merge_a_conflict(con, repo, tmp_path):
    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")
    hook = repo / ".git" / "hooks" / "pre-merge-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho recusado >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, batch_cfg(tmp_path), ["a", "b", "c"])
    assert e.value.code == "MERGE_FAILED" and "recusado" in str(e.value)
    assert [core.phase_status(con, x) for x in "abc"] == ["APPROVED"] * 3
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""


def test_an_interrupted_batch_leaves_no_merge_behind(con, repo, tmp_path, monkeypatch):
    from bifrost import merge

    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")

    def interrupted(checkout, cfg):
        assert git(repo, "rev-parse", "HEAD") != before  # the three are piled by now
        raise KeyboardInterrupt

    monkeypatch.setattr(merge, "_combined_failure", interrupted)
    with pytest.raises(KeyboardInterrupt):
        merge_batch(con, repo, batch_cfg(tmp_path), ["a", "b", "c"])
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "status", "--porcelain") == ""
    assert [core.phase_status(con, x) for x in "abc"] == ["APPROVED"] * 3


def test_a_failing_after_hook_does_not_leave_the_rest_of_the_batch_approved(con, repo, tmp_path):
    three_approved(con, repo)
    script = tmp_path / "after.py"
    script.write_text("import os, sys\nsys.exit(1 if os.environ['BIFROST_PHASE'] == 'a' else 0)\n")
    cfg = Config(merge=MergeCfg(checks=("true",), after=(f"{sys.executable} {script}",)))
    r = merge_batch(con, repo, cfg, ["a", "b", "c"])
    assert r["merged"] == ["a", "b", "c"]
    (failure,) = r["failed"]
    assert (failure["phase"], failure["code"]) == ("a", "MERGE_HOOK_FAILED")
    assert [core.phase_status(con, x) for x in "abc"] == ["MERGED"] * 3


def test_a_wait_for_reviews_skips_what_the_agent_cannot_claim(con, repo):
    core.upsert_phase(
        con, "h", plan="t", phase="h", slug="h", title="Fase h", instructions="faça",
        base_branch="integ", touches=("h.txt",), review="human",
    )  # fmt: skip
    phase(con, "a", touches=("a.txt",))
    for agent, phase_id in (("claude-1", "h"), ("claude-2", "a")):
        wt, _ = started(con, repo, agent, phase_id)
        commit_file(wt, f"{phase_id}.txt")
        core.request_review(con, wt, agent, "resumo", "ok", now=T0)
    assert [r["phase"] for r in core.list_pending(con, T0)] == ["h", "a"]  # the list shows all
    family = Config(review_other_family=True)
    assert [r["phase"] for r in core.claimable_reviews(con, None, T0)] == ["a"]
    assert [r["phase"] for r in core.claimable_reviews(con, "gemini-1", T0, config=family)] == ["a"]
    assert core.claimable_reviews(con, "claude-2", T0) == []  # its own phase
    assert core.claimable_reviews(con, "claude-3", T0, config=family) == []  # the same family
    assert [r["phase"] for r in core.claimable_reviews(con, core.OWNER, T0)] == ["h", "a"]


def test_a_pending_plan_shows_up_in_the_queue_of_who_may_decide_it(con, repo):
    phase(con, "a")
    started(con, repo, "claude-1", "a")
    sent = plans.submit(con, "claude-1", "a", "plano", T0)["plan"]

    def to_decide(agent, cfg=PLAN):
        queue = core.ready_work(con, agent, T0, config=cfg)["queue"]
        return [(q["plan"], q["phase"]) for q in queue if q["action"] == "review_plan"]

    assert to_decide("gemini-1") == [(sent, "a")]
    assert to_decide("claude-1") == []  # the author
    assert to_decide("claude-2", Config(plan_review=True, review_other_family=True)) == []
    assert to_decide("gemini-1", Config(plan_review=True, plan_reviewer="owner")) == []
    plans.decide(con, "gemini-1", sent, "approved", config=PLAN)
    assert to_decide("gemini-1") == []


def test_the_state_mirror_carries_plans_and_requests(con, repo, tmp_path):
    from bifrost import state_mirror

    phase(con, "a")
    started(con, repo, "g1", "a")
    plans.decide(con, "c1", plans.submit(con, "g1", "a", "plano", T0)["plan"], "approved")
    requests.ask_owner(con, "g1", "a", "qual lib?", T0)
    file = tmp_path / "state.jsonl"
    state_mirror.export_jsonl(con, file)
    other = core.open_db(tmp_path / "outra" / "state.db")
    added = state_mirror.import_jsonl(other, file)
    assert (added["plan"], added["request"]) == (1, 1)
    assert core.plan_state(other, "a") == "approved"
    (asked,) = requests.listing(other, only_open=True)
    assert asked["question"] == "qual lib?"
    assert state_mirror.import_jsonl(other, file)["plan"] == 0  # nothing twice


def test_who_takes_a_phase_over_reads_its_plan_and_cannot_approve_it(con, repo):
    phase(con, "a")
    started(con, repo, "claude-1", "a")
    sent = plans.submit(con, "claude-1", "a", "plano", T0)["plan"]
    later = T0 + 30 * 86400
    started(con, repo, "gemini-2", "a", now=later)  # claude-1's claim lapsed long ago

    def to_decide(agent, cfg=PLAN):
        queue = core.ready_work(con, agent, later, config=cfg)["queue"]
        return [q["plan"] for q in queue if q["action"] == "review_plan"]

    assert to_decide("gemini-2") == []
    assert [r["plan"] for r in plans.listing(con, "gemini-2", config=PLAN)["mine"]] == [sent]
    assert plans.listing(con, "claude-1", config=PLAN)["mine"] == []
    with pytest.raises(BifrostError) as e:
        plans.decide(con, "gemini-2", sent, "approved", config=PLAN)
    assert e.value.code == "REVIEWER_IS_AUTHOR"
    family = Config(plan_review=True, review_other_family=True)
    assert to_decide("gemini-3", family) == []  # the holder's family
    with pytest.raises(BifrostError) as e:
        plans.decide(con, "gemini-3", sent, "approved", config=family)
    assert e.value.code == "REVIEWER_SAME_FAMILY"
    assert to_decide("codex-1", family) == [sent]
    plans.decide(con, "codex-1", sent, "approved", config=family)


def test_the_owner_is_told_when_a_scope_request_reaches_a_running_phase(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "b", touches=("b.txt",))
    phase(con, "c", touches=("c.txt",))
    started(con, repo, "g1", "a")
    started(con, repo, "g2", "b")
    free = requests.request_scope(con, "g1", "a", ["c.txt"], "preciso")["request"]
    held = requests.request_scope(con, "g1", "a", ["b.txt"], "preciso")["request"]
    listed = {
        r["request"]: r.get("contested_with") for r in requests.listing(con, only_open=True, now=T0)
    }
    assert listed == {free: None, held: ["b"]}  # c is not running: nothing to contest
    assert "warning" not in requests.decide(con, free, grant=True, now=T0)
    granted = requests.decide(con, held, grant=True, now=T0)
    assert granted["contested_with"] == ["b"] and "b" in granted["warning"]
    assert "b.txt" in granted["touches"]  # the owner's call stands
    shared = Config(shared_paths=("b.txt",))
    again = requests.request_scope(con, "g2", "b", ["b.txt"], "preciso")["request"]
    assert "contested_with" not in requests.decide(con, again, grant=True, config=shared, now=T0)


def test_a_batch_that_stops_after_returning_a_phase_still_says_what_it_did(
    con, repo, tmp_path, monkeypatch
):
    from bifrost import merge

    three_approved(con, repo, ("x\n", "QUEBRA\n", "x\n"))
    body = (
        "import pathlib, sys\n"
        "bad = [p.name for p in pathlib.Path('.').glob('*.txt') if 'QUEBRA' in p.read_text()]\n"
        "sys.exit(1 if bad else 0)\n"
    )

    def refused(checkout, base):
        raise BifrostError("push refused", code="MERGE_PUSH_FAILED")

    monkeypatch.setattr(merge, "_push", refused)
    r = merge_batch(con, repo, batch_cfg(tmp_path, body), ["a", "b", "c"])
    assert [x["phase"] for x in r["returned"]] == ["b"] and r["merged"] == []
    assert [(x["phase"], x["code"]) for x in r["failed"]] == [
        ("a", "MERGE_PUSH_FAILED"),
        ("c", "MERGE_PUSH_FAILED"),
    ]
    assert [core.phase_status(con, x) for x in "abc"] == [
        "APPROVED",
        "CHANGES_REQUESTED",
        "APPROVED",
    ]


def test_a_batch_that_fails_before_anything_happened_raises(con, repo, tmp_path, monkeypatch):
    from bifrost import merge

    three_approved(con, repo)

    def refused(checkout, base):
        raise BifrostError("push refused", code="MERGE_PUSH_FAILED")

    monkeypatch.setattr(merge, "_push", refused)
    with pytest.raises(BifrostError) as e:
        merge_batch(con, repo, batch_cfg(tmp_path), ["a", "b", "c"])
    assert e.value.code == "MERGE_PUSH_FAILED"


@pytest.mark.parametrize(("edited", "undone"), [("owner.txt", True), ("a.txt", False)])
def test_a_batch_never_resets_away_an_edit_made_while_it_ran(con, repo, tmp_path, edited, undone):
    """Without `[merge].worktree` the batch runs in the owner's repository: a file edited there
    during the checks stops the batch. The merges are undone around the edit when git can."""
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
        merge_batch(con, repo, batch_cfg(tmp_path, body), ["a", "b", "c"])
    assert e.value.code == "MERGE_DIRTY" and edited in str(e.value)
    assert (repo / edited).read_text() == "edited by hand\n"
    assert (git(repo, "rev-parse", "HEAD") == start) is undone
    assert ("NOT pushed" in str(e.value)) is not undone
    assert [core.phase_status(con, x) for x in "abc"] == ["APPROVED"] * 3


def test_an_approved_plan_and_an_answer_wake_the_agent_and_are_told_once(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")
    sent = plans.submit(con, "g1", "a", "plano", T0)["plan"]
    asked = requests.ask_owner(con, "g1", "a", "qual lib?", T0)["request"]

    def news(renew=False):
        queue = core.ready_work(con, "g1", T0, renew=renew, config=PLAN)["queue"]
        return [(q["action"], q.get("plan") or q.get("request")) for q in queue]

    assert news() == []  # nothing decided: a wait keeps waiting
    plans.decide(con, "c1", sent, "approved", config=PLAN, now=T0)
    requests.decide(con, asked, grant=False, answer="httpx", answering=True, now=T0)
    assert news() == [("plan_approved", sent), ("read_answer", asked)]
    assert news() == [("plan_approved", sent), ("read_answer", asked)]  # a wait consumes nothing
    queue = core.ready_work(con, "g1", T0, config=PLAN)["queue"]  # the agent reads its queue
    assert [q["answer"] for q in queue if q["action"] == "read_answer"] == ["httpx"]
    assert news() == []  # told once
    assert core.ready_work(con, "c1", T0, config=PLAN)["queue"] == []  # nobody else's news


def test_a_database_written_before_the_answers_were_told_is_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "antes.db"
    old = sqlite3.connect(path)
    old.executescript(core.SCHEMA)
    old.execute("ALTER TABLE requests DROP COLUMN acked")
    old.commit()
    old.close()
    con = core.open_db(path)
    assert "acked" in {r["name"] for r in con.execute("PRAGMA table_info(requests)")}


def test_the_pending_plan_of_a_phase_that_is_over_is_nobodys_work(con, repo):
    phase(con, "a", touches=("a.txt",))
    phase(con, "b", touches=("b.txt",))
    started(con, repo, "claude-1", "a")
    started(con, repo, "claude-2", "b")
    plans.submit(con, "claude-1", "a", "plano", T0)
    kept = plans.submit(con, "claude-2", "b", "plano", T0)["plan"]
    con.execute("UPDATE phases SET merged_sha='x' WHERE id='a'")
    queue = core.ready_work(con, "gemini-1", T0, config=PLAN)["queue"]
    assert [q["plan"] for q in queue if q["action"] == "review_plan"] == [kept]
    assert [r["plan"] for r in plans.listing(con)["to_review"]] == [kept]
    core.abandon(con, "b", "fora do plano", T0 + 30 * 86400)
    assert plans.listing(con)["to_review"] == []


@pytest.mark.parametrize("stopped_by", [KeyboardInterrupt, BifrostError])
def test_a_stopped_batch_says_when_it_could_not_undo_its_merges(
    con, repo, tmp_path, monkeypatch, capsys, stopped_by
):
    """The batch stops with its merges piled and a file of theirs edited: git will not reset
    around the edit, so the merges stay, and the owner must hear that they are still local."""
    from bifrost import merge

    three_approved(con, repo)
    before = git(repo, "rev-parse", "HEAD")

    def stop(checkout, cfg):
        (repo / "a.txt").write_text("edited by hand\n")
        raise stopped_by("o check parou")

    monkeypatch.setattr(merge, "_combined_failure", stop)
    monkeypatch.delenv("BIFROST_QUIET", raising=False)  # the log is the only voice of a Ctrl-C
    monkeypatch.delenv("BIFROST_SILENCIO", raising=False)
    capsys.readouterr()
    with pytest.raises(stopped_by) as e:
        merge_batch(con, repo, batch_cfg(tmp_path), ["a", "b", "c"])
    assert git(repo, "rev-parse", "HEAD") != before  # nothing was undone, nor thrown away
    assert (repo / "a.txt").read_text() == "edited by hand\n"
    assert "NOT pushed" in capsys.readouterr().err
    if stopped_by is BifrostError:
        assert "o check parou" in str(e.value) and "NOT pushed" in str(e.value)


def test_an_error_after_every_phase_of_the_base_was_returned_is_still_told(
    con, repo, tmp_path, monkeypatch
):
    from bifrost import merge

    three_approved(con, repo, ("QUEBRA\n", "x\n", "x\n"))
    commit_file(repo, "owner.txt", "v1\n")
    git(repo, "push", "-q", "origin", "integ")
    body = (
        "import pathlib, sys\n"
        "bad = [p.name for p in pathlib.Path('.').glob('*.txt') if 'QUEBRA' in p.read_text()]\n"
        "sys.exit(1 if bad else 0)\n"
    )
    real = merge._settle

    def settle_then_edit(*args):
        left = real(*args)
        (repo / "owner.txt").write_text("edited by hand\n")
        return left

    monkeypatch.setattr(merge, "_settle", settle_then_edit)
    r = merge_batch(con, repo, batch_cfg(tmp_path, body), ["a"])
    assert [x["phase"] for x in r["returned"]] == ["a"]
    (told,) = r["failed"]
    assert (told["phase"], told["base"], told["code"]) == ("", "integ", "MERGE_DIRTY")
    assert (repo / "owner.txt").read_text() == "edited by hand\n"
