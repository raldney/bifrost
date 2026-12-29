"""English sync snapshot/marker keys and the extra `bifrost migrate` steps (English rename)."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from bifrost import cli, connect, core, migrate, sync
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git, phase

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
OLD_LATEST = {
    "versao": 1, "quando": "2026-01-01T12:00:00Z", "maquina": "other-host", "escritor": "claude-1",
    "seq": 3, "sha256": "ab" * 32, "arquivo": "state-20260101T120000Z.db.gz",
}  # fmt: skip


@pytest.fixture(autouse=True)
def _own_codex_home(monkeypatch):
    """conftest moves HOME; a `CODEX_HOME` from the shell would still point at the real one."""
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.fixture
def db(tmp_path: Path):
    c = core.open_db(tmp_path / "local" / "state.db")
    phase(c, "a")
    for _ in range(3):
        c.execute("INSERT INTO events (ts, kind, data) VALUES (1.0, 'x', 'y')")
    c.close()
    return tmp_path / "local" / "state.db"


@pytest.fixture
def dest(tmp_path: Path) -> sync.DirDestination:
    return sync.DirDestination(tmp_path / "remote" / "repo")


# ── sync: LATEST.json, marker and results ───────────────────────────────────────────────────


def test_snapshot_describes_itself_with_english_keys(db, tmp_path):
    file, meta = sync.create_snapshot(db, tmp_path / "t", now=T0)
    assert set(meta) == {"version", "when", "machine", "writer", "seq", "sha256", "file"}
    assert meta["file"] == file.name and meta["when"] == "2026-01-01T12:00:00Z"


def test_latest_json_written_by_push_has_only_english_keys(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    latest = json.loads((dest.folder / "LATEST.json").read_text())
    assert set(latest) == {"version", "when", "machine", "writer", "seq", "sha256", "file"}


def test_a_latest_json_with_old_keys_is_read_as_the_new_ones(dest):
    dest.folder.mkdir(parents=True)
    (dest.folder / "LATEST.json").write_text(json.dumps(OLD_LATEST))
    remote = dest.read_latest()
    assert remote is not None
    assert remote["machine"] == "other-host" and remote["writer"] == "claude-1"
    assert remote["file"] == OLD_LATEST["arquivo"] and remote["when"] == OLD_LATEST["quando"]
    assert remote["version"] == 1 and "arquivo" not in remote and "maquina" not in remote


def test_latest_json_missing_fields_names_the_english_ones(dest):
    dest.folder.mkdir(parents=True)
    (dest.folder / "LATEST.json").write_text('{"seq": 1}')
    with pytest.raises(BifrostError, match=r"seq, sha256, file"):
        dest.read_latest()


def test_push_result_and_pull_result_have_english_keys(db, dest, tmp_path):
    pushed = sync.push(db, dest, keep=5, now=T0)
    assert set(pushed) == {"file", "seq", "sha256", "when", "deleted", "warning"}
    other = tmp_path / "o" / "state.db"
    pulled = sync.pull(other, dest)
    assert set(pulled) == {"file", "seq", "sha256", "backup"}


def test_pull_keeps_the_replaced_database_as_before_pull(db, dest, tmp_path):
    sync.push(db, dest, keep=5, now=T0)
    pulled = sync.pull(db, dest, force=True, now=T0)
    assert Path(pulled["backup"]).name == "state.db.before-pull-20260101T120000"


def test_status_uses_english_keys_and_values(db, dest):
    status = sync.status(db, dest)
    assert status["local"] == {"exists": True, "seq": 3, "phases": 1}
    assert status["remote"] is None and status["divergence"] == "no_remote"
    assert status["last_automatic_push"] is None
    sync.push(db, dest, keep=5, now=T0)
    status = sync.status(db, dest)
    assert status["divergence"] == "equal"
    assert set(status["remote"]) == {"seq", "when", "machine", "writer", "file"}


def test_status_reports_an_unreachable_remote_in_english(db, tmp_path):
    class Broken(sync.DirDestination):
        def list_names(self) -> list[str]:
            raise sync.SyncError("boom")

    status = sync.status(db, Broken(tmp_path / "x"))
    assert status["divergence"] == "remote_unreachable" and status["error"] == "boom"


def test_the_marker_is_written_with_english_keys(db):
    sync.record_attempt(db, ok=False, error="boom", now=T0)
    marker = json.loads(db.with_name("sync.json").read_text())
    assert marker == {"attempt": {"when": "2026-01-01T12:00:00Z", "ok": False, "error": "boom"}}
    sync.record_attempt(db, ok=True, error="", now=T0)
    marker = json.loads(db.with_name("sync.json").read_text())
    assert marker["last_ok"] == "2026-01-01T12:00:00Z" and "ultimo_ok" not in marker


def test_a_marker_with_old_keys_is_read_and_rewritten_with_new_ones(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    marker_file = db.with_name("sync.json")
    marker = json.loads(marker_file.read_text())
    old = {
        "seq": marker["seq"], "ultimo_ok": marker["last_ok"],
        "remoto": {"versao": 1, "quando": marker["remote"]["when"],
                   "maquina": marker["remote"]["machine"], "escritor": marker["remote"]["writer"],
                   "seq": marker["remote"]["seq"], "sha256": marker["remote"]["sha256"],
                   "arquivo": marker["remote"]["file"]},
        "tentativa": {"quando": "2026-01-01T12:00:00Z", "ok": False, "erro": "old failure"},
    }  # fmt: skip
    marker_file.write_text(json.dumps(old))
    status = sync.status(db, dest)
    assert status["divergence"] == "equal"  # the old `remoto` was understood
    assert status["last_automatic_push"] == {
        "when": "2026-01-01T12:00:00Z",
        "ok": False,
        "error": "old failure",
    }
    sync.record_attempt(db, ok=True, error="", now=T0)
    rewritten = json.loads(marker_file.read_text())
    assert not {"remoto", "tentativa", "ultimo_ok"} & set(rewritten)
    assert rewritten["attempt"]["ok"] is True and rewritten["remote"]["machine"]


def test_push_refusal_names_the_english_flag(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    latest = json.loads((dest.folder / "LATEST.json").read_text())
    latest["seq"] = 99
    (dest.folder / "LATEST.json").write_text(json.dumps(latest))
    with pytest.raises(BifrostError, match="--force") as e:
        sync.push(db, dest, keep=5)
    assert "--forcar" not in str(e.value)


def test_pull_refusal_names_the_english_flag_and_backup(db, dest, tmp_path):
    sync.push(db, dest, keep=5, now=T0)
    c = sqlite3.connect(db)
    c.execute("INSERT INTO events (ts, kind, data) VALUES (1.0, 'x', 'y')")
    c.commit()
    c.close()
    with pytest.raises(BifrostError, match="--force") as e:
        sync.pull(db, dest)
    assert "state.db.before-pull-" in str(e.value) and "--forcar" not in str(e.value)


def test_cli_sync_status_prints_english(repo, tmp_path, capsys):
    folder = tmp_path / "bk"
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text(f'[sync]\ndestino = "dir:{folder}"\n')
    db = tmp_path / "s.db"
    core.open_db(db).close()
    assert cli.main(["--repo", str(repo), "--db", str(db), "sync", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["divergence"] == "no_remote"
    assert cli.main(["--repo", str(repo), "--db", str(db), "sync", "push", "--forcar"]) == 0
    assert set(json.loads(capsys.readouterr().out)) >= {"file", "seq", "deleted"}


# ── migrate: the extra steps of the English rename ──────────────────────────────────────────


def steps(repo: Path, **kw) -> dict[str, migrate.Step]:
    kw.setdefault("lookup", lambda c: None)
    return {p.name: p for p in migrate.migrate(repo, **kw)}


@pytest.mark.parametrize(
    ("old", "new", "step"),
    [
        ("estado.jsonl", "state.jsonl", "state.jsonl"),
        ("memoria.jsonl", "memory.jsonl", "memory.jsonl"),
    ],
)
def test_mirror_files_are_renamed(repo, old, new, step):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / old).write_text("data\n")
    assert steps(repo)[step].action == "migrated"
    assert not (repo / ".bifrost" / old).exists()
    assert (repo / ".bifrost" / new).read_text() == "data\n"
    assert steps(repo)[step].action == "nothing"  # idempotent


def test_a_tracked_mirror_file_moves_with_git_mv(repo):
    commit_file(repo, ".bifrost/estado.jsonl", "data\n")
    p = steps(repo)["state.jsonl"]
    assert p.action == "migrated" and "staged" in p.detail
    assert git(repo, "status", "--short") == "R  .bifrost/estado.jsonl -> .bifrost/state.jsonl"


def test_mirror_file_with_both_names_is_a_warning_and_nothing_moves(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "memoria.jsonl").write_text("old\n")
    (repo / ".bifrost" / "memory.jsonl").write_text("new\n")
    assert steps(repo)["memory.jsonl"].action == "warning"
    assert (repo / ".bifrost" / "memoria.jsonl").read_text() == "old\n"
    assert (repo / ".bifrost" / "memory.jsonl").read_text() == "new\n"


@pytest.mark.parametrize("prefix", ["bifrost:fila", "ponte:fila"])
def test_plan_markers_become_queue_start_and_end(repo, prefix):
    text = f"# P\n<!-- {prefix}:inicio -->\n| a |\n<!-- {prefix}:fim -->\nend\n"
    commit_file(repo, "docs/p.md", text)
    assert steps(repo, simulate=True)["plan markers"].action == "simulated"
    assert (repo / "docs/p.md").read_text() == text
    assert steps(repo)["plan markers"].action == "migrated"
    assert (repo / "docs/p.md").read_text() == (
        "# P\n<!-- bifrost:queue:start -->\n| a |\n<!-- bifrost:queue:end -->\nend\n"
    )
    assert steps(repo)["plan markers"].action == "nothing"


def test_server_log_is_renamed_in_the_state_directory(repo):
    folder = core.state_path(repo).parent
    folder.mkdir(parents=True)
    (folder / "servidor.log").write_text("line\n")
    assert steps(repo, simulate=True)["server log"].action == "simulated"
    assert (folder / "servidor.log").exists()
    assert steps(repo)["server log"].action == "migrated"
    assert (folder / "server.log").read_text() == "line\n" and not (
        folder / "servidor.log"
    ).exists()
    assert steps(repo)["server log"].action == "nothing"


def test_server_log_with_both_names_is_left_alone(repo):
    folder = core.state_path(repo).parent
    folder.mkdir(parents=True)
    (folder / "servidor.log").write_text("old\n")
    (folder / "server.log").write_text("new\n")
    assert steps(repo)["server log"].action == "warning"
    assert (folder / "server.log").read_text() == "new\n"


def test_dry_run_changes_none_of_the_new_steps(repo):
    folder = core.state_path(repo).parent
    folder.mkdir(parents=True)
    (folder / "servidor.log").write_text("x\n")
    commit_file(repo, ".bifrost/estado.jsonl", "x\n")
    commit_file(repo, ".bifrost/memoria.jsonl", "x\n")
    result = steps(repo, simulate=True)
    assert {result[n].action for n in ("state.jsonl", "memory.jsonl", "server log")} == {
        "simulated"
    }
    assert git(repo, "status", "--short") == ""
    assert (folder / "servidor.log").exists()


def test_pending_lists_what_the_new_steps_would_do_and_clears_after(repo):
    assert migrate.pending(repo) == []
    folder = core.state_path(repo).parent
    folder.mkdir(parents=True)
    (folder / "servidor.log").write_text("x\n")
    commit_file(repo, ".bifrost/estado.jsonl", "x\n")
    commit_file(repo, ".bifrost/memoria.jsonl", "x\n")
    commit_file(repo, "p.md", "<!-- bifrost:fila:inicio -->\n<!-- bifrost:fila:fim -->\n")
    found = migrate.pending(repo)
    assert {
        ".bifrost/estado.jsonl",
        ".bifrost/memoria.jsonl",
        "servidor.log",
        "plan markers",
    } <= set(found)
    migrate.migrate(repo, lookup=lambda c: None)
    assert migrate.pending(repo) == []


def test_migrate_does_not_rewrite_config_keys(repo):
    commit_file(repo, ".bifrost/config.toml", "criticos = []\n")
    steps(repo)
    assert (repo / ".bifrost/config.toml").read_text() == "criticos = []\n"


def test_cli_migrate_prints_the_new_steps(repo, capsys, monkeypatch):
    monkeypatch.setattr(connect, "detect", lambda lookup=None: [])
    commit_file(repo, ".bifrost/estado.jsonl", "x\n")
    assert cli.main(["--repo", str(repo), "migrate"]) == 0
    out = capsys.readouterr().out
    assert "state.jsonl" in out and "migrated" in out
