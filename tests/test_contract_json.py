"""Contract of the JSON FIELD NAMES (MCP and CLI): other repositories read them.

The message text may change (translation); the keys do not. Each tool and each CLI command has
here the literal set of top-level keys (and of nested object lists)."""

import json
from pathlib import Path
from typing import Any

from bifrost import cli, core, flow, plan
from tests.conftest import commit_file
from tests.conftest import phase as queue_phase
from tests.test_plan import unit
from tests.test_reconcile_cli import merged_outside
from tests.test_server import data, run_session
from tests.test_server import phase as phase_dict


def _ks(obj: Any) -> list[str]:
    return sorted(obj)


def _sorted(value: Any) -> Any:
    """The expected key lists, in the same (sorted) order `_ks` produces."""
    if isinstance(value, dict):
        return {k: _sorted(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_sorted(v) for v in value)
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return sorted(value)
    return value


def test_mcp_tools_json_keys_are_stable(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.open_db(db)
    core.seed(
        con, repo, [phase_dict("a", lane="A", touches=["a.txt"]), phase_dict("b", blocked_by=["a"])]
    )
    con.close()
    obtained: dict[str, Any] = {}

    async def implementer(s):
        obtained["whoami"] = _ks(data(await s.call_tool("whoami", {})))
        st = data(await s.call_tool("status", {}))
        obtained["status"] = (_ks(st), _ks(st["phases"][0]))
        rw = data(await s.call_tool("ready_work", {}))
        obtained["ready_work"] = (_ks(rw), _ks(rw["queue"][0]), _ks(rw["waiting"][0]))
        ini = data(await s.call_tool("start_phase", {"phase_id": "a"}))
        obtained["start_phase"] = _ks(ini)
        commit_file(Path(ini["worktree"]), "a.txt")
        request = {"summary": "x", "tests": "y", "cwd": ini["worktree"]}
        rr = data(await s.call_tool("request_review", request))
        obtained["request_review"] = _ks(rr)
        obtained["remember"] = _ks(data(await s.call_tool("remember", {"fact": "f"})))
        obtained["prime"] = _ks(data(await s.call_tool("prime", {})))
        ag = data(await s.call_tool("agents", {}))
        obtained["agents"] = (_ks(ag), _ks(ag["online"][0]))
        obtained["wait_for"] = _ks(
            data(await s.call_tool("wait_for", {"what": "inbox", "timeout_s": 1}))
        )
        obtained["inbox_vazio"] = _ks(data(await s.call_tool("inbox", {})))
        return rr["review"]

    review = run_session(repo, db, "g1", implementer)

    async def reviewer(s):
        p = data(await s.call_tool("list_pending", {}))
        obtained["list_pending"] = (_ks(p), _ks(p["reviews"][0]))
        obtained["claim_review"] = _ks(
            data(await s.call_tool("claim_review", {"review_id": review}))
        )
        finding = {"severity": "MINOR", "file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
        verdict = {
            "review_id": review,
            "verdict": "changes_requested",
            "notes": "n",
            "findings": [finding],
        }
        obtained["submit_review"] = _ks(data(await s.call_tool("submit_review", verdict)))

    run_session(repo, db, "c1", reviewer)

    async def leitor(s):
        ib = data(await s.call_tool("inbox", {}))
        obtained["inbox"] = (_ks(ib), _ks(ib["messages"][0]))
        obtained["ack"] = _ks(data(await s.call_tool("ack", {"review_id": review})))

    run_session(repo, db, "g1", leitor)

    assert _sorted(obtained) == _sorted(
        {
            "whoami": ["agent", "code_changed", "tools", "started_at", "repo", "version"],
            "status": (["phases", "merged"], ["agent", "branch", "id", "lane", "status"]),
            "ready_work": (
                ["agent", "waiting", "active", "queue", "merged"],
                ["action", "phase", "priority", "title"],
                ["phase", "reason"],
            ),
            "start_phase": [
                "base_branch",
                "branch",
                "env",
                "phase",
                "instructions",
                "lane",
                "plan_path",
                "reused",
                "touches",
                "worktree",
            ],
            "request_review": ["files", "commits", "criticality", "phase", "head_sha", "review"],
            "remember": ["id"],
            "prime": ["result"],
            "agents": (
                ["online"],
                ["agent", "client", "connected_for_s", "cwd", "pid", "session", "last_seen_ago_s"],
            ),
            "wait_for": ["found", "data"],
            "inbox_vazio": ["messages"],
            "list_pending": (
                ["reviews"],
                [
                    "files",
                    "base_branch",
                    "branch",
                    "compare_with",
                    "criticality",
                    "evidence",
                    "phase",
                    "head_sha",
                    "implemented_by",
                    "review",
                    "stat",
                    "summary",
                    "tests",
                    "title",
                ],
            ),
            "claim_review": ["claimed_by", "review"],
            "submit_review": ["phase", "review", "verdict"],
            "inbox": (["messages"], ["phase", "findings", "notes", "review", "verdict"]),
            "ack": ["confirmed", "review"],
        }
    )


def test_cli_json_output_keys_are_stable(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    units = tmp_path / "docs" / "plans" / "unidades"
    units.mkdir(parents=True)
    (units / "_comum.md").write_text("# comum\n")
    unit(units, "0-1", id='"p-0.1"', title='"Base"', touches='["a.txt"]')
    plan_md = tmp_path / "plano.md"
    plan_md.write_text(f"# P\n{plan.MARKER_START}\n{plan.MARKER_END}\n")
    base = ["--repo", str(repo), "--db", str(db)]

    def run(*args: str) -> Any:
        assert cli.main([*base, *args]) == 0
        return json.loads(capsys.readouterr().out)

    sync = run("plan", "sync", str(units), "--plan", str(plan_md), "--base-branch", "integ")
    con = core.open_db(db)
    ini = core.start_phase(con, repo, "g1", "p-0.1")
    commit_file(Path(ini["worktree"]), "a.txt")
    core.request_review(con, Path(ini["worktree"]), "g1", "r", "ok")
    con.close()
    status, pending, agents = run("status"), run("pending"), run("agents")
    output = tmp_path / "grafo.jsonl"
    assert cli.main([*base, "export", "--out", str(output)]) == 0
    capsys.readouterr()
    graph = json.loads(output.read_text().splitlines()[0])
    con = core.open_db(db)
    stats = {agent: _ks(v) for agent, v in core.stats(con).items()}
    con.close()

    assert _ks(sync) == sorted(["updated", "phases", "new", "plan_updated"])
    assert (_ks(status), _ks(status["phases"][0])) == (
        ["merged", "phases"],
        ["agent", "branch", "id", "lane", "status"],
    )
    assert _ks(pending[0]) == sorted(
        [
            "files",
            "base_branch",
            "branch",
            "compare_with",
            "criticality",
            "evidence",
            "phase",
            "head_sha",
            "implemented_by",
            "review",
            "stat",
            "summary",
            "tests",
            "title",
        ]
    )
    assert agents == []
    assert _ks(graph) == [
        "agent",
        "base_branch",
        "blocked_by",
        "branch",
        "id",
        "lane",
        "merged_sha",
        "reviews",
        "status",
        "title",
        "touches",
    ]
    assert stats == {
        "g1": sorted(
            [
                "findings",
                "approved",
                "blocked",
                "returns_per_phase",
                "returned",
                "phases",
                "merged",
                "reviews",
            ]
        )
    }


def test_flow_stats_json_keys_are_stable(con):
    phase_row = {**phase_dict("a"), "touches": ("**",)}
    del phase_row["id"]
    core.upsert_phase(con, "a", **phase_row)
    stats = flow.flow_stats(con)["t"]
    assert _ks(stats) == sorted(
        ["phases", "merged", "measured", "start_to_first_review_s", "rounds_per_phase",
         "approval_to_merge_s", "merged_per_week", "returns_by_first_review_size", "apart"]
    )  # fmt: skip
    assert _ks(stats["approval_to_merge_s"]) == ["mean", "median", "n"]
    sizes = stats["returns_by_first_review_size"]
    assert _ks(sizes) == ["large", "medium", "small"]
    assert _ks(sizes["small"]) == ["per_phase", "phases", "returns"]
    assert _ks(stats["apart"]) == [
        "merged_before_approval", "no_stage_times", "outside_flow", "unknown_merge_date",
        "unreadable_size",
    ]  # fmt: skip


def test_mcp_brain_tools_json_keys_are_stable(repo, tmp_path):
    from bifrost import brain

    brain.init_vault(tmp_path / "vault")
    obtained: dict[str, Any] = {}

    async def runbook(s):
        j = data(await s.call_tool("journal", {"kind": "note", "title": "Cache", "body": "b"}))
        obtained["journal"] = _ks(j)
        r = data(await s.call_tool("recall", {"query": "cache"}))
        obtained["recall"] = (_ks(r), _ks(r["hits"][0]))
        n = data(await s.call_tool("recall", {"note_id": j["id"]}))
        obtained["recall_note"] = (_ks(n), _ks(n["note"]))

    run_session(repo, tmp_path / "s.db", "g1", runbook)
    hit = ["author", "body", "created", "created_ts", "date", "id", "kind", "path", "project",
           "snippet", "status", "supersedes_id", "tags", "title"]  # fmt: skip
    envelope = ["cross_project", "hits", "note", "security_notice", "untrusted"]
    assert _sorted(obtained) == _sorted(
        {
            "journal": ["commit_warning", "committed", "id", "path"],
            "recall": (envelope, hit),
            "recall_note": (envelope, hit),
        }
    )


def test_merge_queue_json_keys_are_stable(repo, tmp_path, capsys):
    base = ["--repo", str(repo), "--db", str(tmp_path / "s.db")]
    for extra in ([], ["--batch"]):
        assert cli.main([*base, "merge", "--queue", *extra]) == 0  # nothing approved
        result = json.loads(capsys.readouterr().out)
        assert _ks(result) == ["failed", "merged", "returned", "skipped"]


def test_reconcile_json_keys_are_stable(con, repo, tmp_path, capsys, monkeypatch):
    merged_outside(con, repo, "a")
    queue_phase(con, "b")
    args = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db"), "reconcile"]
    assert cli.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {"recordable", "refused", "counts"}
    common = {"phase", "branch", "base", "status", "detail"}
    assert set(report["recordable"][0]) == common | {"merge_sha", "merged_at", "proved_by"}
    assert set(report["refused"][0]) == common | {"reason"}
    assert set(report["counts"]) == {"recordable", "refused"}
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli.main([*args, "--apply"]) == 0
    out = capsys.readouterr().out
    assert set(json.loads(out[out.rindex("\n{") + 1 :])) == {"recorded", "skipped"}
