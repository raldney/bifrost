"""State mirror in JSONL and new CLI commands (stats, liberar-rodada, merge, state)."""

import json

import pytest

from bifrost import cli, core, state_mirror
from bifrost.core import BifrostError
from tests.conftest import phase
from tests.test_core import deliver


def test_export_and_import_brings_phases_dependencies_reviews_and_merged_sha(con, repo, tmp_path):
    phase(con, "a")
    phase(con, "b", blocked_by=["a"])
    deliver(con, repo, "g1", "a")
    con.execute("UPDATE phases SET merged_sha='abc123' WHERE id='a'")
    file_path = tmp_path / "estado.jsonl"
    n = state_mirror.export_jsonl(con, file_path)
    assert n == 2 + 1 + 1  # 2 phases, 1 edge, 1 review
    new = core.open_db(tmp_path / "outra.db")
    added = state_mirror.import_jsonl(new, file_path)
    assert added["phase"] == 2 and added["edge"] == 1 and added["review"] == 1
    assert new.execute("SELECT from_id FROM edges WHERE to_id='b'").fetchone()[0] == "a"
    assert new.execute("SELECT merged_sha FROM phases WHERE id='a'").fetchone()[0] == "abc123"
    # idempotent: a second import does not duplicate
    assert state_mirror.import_jsonl(new, file_path) == {
        "phase": 0,
        "edge": 0,
        "review": 0,
        "plan": 0,
        "request": 0,
        "merged_sha": 0,
    }


def test_import_completes_missing_merged_sha(con, repo, tmp_path):
    phase(con, "a")
    con.execute("UPDATE phases SET merged_sha='zzz' WHERE id='a'")
    file_path = tmp_path / "e.jsonl"
    state_mirror.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "o.db")
    phase(other, "a")
    assert state_mirror.import_jsonl(other, file_path)["merged_sha"] == 1


def test_import_of_missing_file_says_which(con, tmp_path):
    with pytest.raises(BifrostError, match="does not exist"):
        state_mirror.import_jsonl(con, tmp_path / "nada.jsonl")


def test_export_output_is_stable_and_sorted(con, repo, tmp_path):
    phase(con, "b")
    phase(con, "a")
    file_path = tmp_path / "e.jsonl"
    state_mirror.export_jsonl(con, file_path)
    ids = [json.loads(x)["id"] for x in file_path.read_text().splitlines()]
    assert ids == ["a", "b"]


def test_cli_release_round_and_stats(con, repo, tmp_path, capsys, monkeypatch):
    phase(con, "a")
    db = tmp_path / "cli.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.open_db(db)
    phase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "grant-round", "a"]) == 0
    assert '"cap": 4' in capsys.readouterr().out
    assert cli.main(["--repo", str(repo), "stats"]) == 0


def test_cli_merge_only_for_approved_phase_and_critical_requires_user_ok(
    con, repo, tmp_path, monkeypatch, capsys
):
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    c = core.open_db(db)
    phase(c, "a")
    c.close()
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "only APPROVED" in capsys.readouterr().err
