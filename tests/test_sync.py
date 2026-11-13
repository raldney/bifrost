"""Native state sync: snapshot, `dir:` and `s3://` backends (fake aws), single writer."""

import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bifrost import cli, core, sync
from bifrost.config import SyncCfg
from bifrost.core import BifrostError
from tests.conftest import git, phase
from tests.test_config import write

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def event(con: sqlite3.Connection, n: int = 1, size: int = 10) -> None:
    for _ in range(n):
        con.execute("INSERT INTO events (ts, kind, data) VALUES (1.0, 'x', ?)", ("y" * size,))


@pytest.fixture
def db(tmp_path: Path):
    c = core.open_db(tmp_path / "local" / "state.db")
    phase(c, "a")
    event(c, 3)
    c.close()
    return tmp_path / "local" / "state.db"


@pytest.fixture
def dest(tmp_path: Path) -> sync.DirDestination:
    return sync.DirDestination(tmp_path / "remote" / "repo")


def seq_of(path: Path) -> int:
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT coalesce(max(id),0) FROM events").fetchone()[0]
    finally:
        c.close()


def latest(dest: sync.DirDestination) -> dict:
    return json.loads((dest.folder / "LATEST.json").read_text())


def change_marker(db: Path, **field_names) -> None:
    file_path = db.with_name("sync.json")
    data = json.loads(file_path.read_text())
    data.update(field_names)
    file_path.write_text(json.dumps(data))


# ── snapshot ────────────────────────────────────────────────────────────────────────────────


def test_snapshot_is_consistent_with_write_during_backup(tmp_path):
    path = tmp_path / "s.db"
    c = core.open_db(path)
    event(c, 600, size=1000)  # ~600 KB: the backup runs in several steps
    escritor = core.open_db(path)
    times = []

    def write_in_middle() -> None:
        if not times:
            event(escritor, 50, size=1000)
        times.append(1)

    file_path, meta = sync.create_snapshot(
        path, tmp_path / "tmp", now=T0, during_backup=write_in_middle
    )
    assert len(times) > 1  # more than one step: the write landed in the middle of the backup
    copy = tmp_path / "copia.db"
    copy.write_bytes(gzip.decompress(file_path.read_bytes()))
    con = sqlite3.connect(copy)
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    n, larger = con.execute("SELECT count(*), max(id) FROM events").fetchone()
    assert n == larger == meta["seq"]  # the snapshot is a single instant: no holes


def test_snapshot_has_name_with_data_and_metadata(db, tmp_path):
    file_path, meta = sync.create_snapshot(db, tmp_path / "t", now=T0)
    assert file_path.name == "state-20260101T120000Z.db.gz"
    assert meta["file"] == file_path.name and meta["version"] == 1
    assert meta["seq"] == 3 and meta["sha256"] == hashlib.sha256(file_path.read_bytes()).hexdigest()
    assert meta["machine"] and meta["writer"]
    assert meta["when"] == "2026-01-01T12:00:00Z"


def test_snapshot_of_missing_db_is_clear_error(tmp_path):
    with pytest.raises(BifrostError, match="no local state"):
        sync.create_snapshot(tmp_path / "nao.db", tmp_path / "t", now=T0)


# ── push to dir destination: ────────────────────────────────────────────────────────────────────


def test_push_writes_snapshot_and_latest_pointer(db, dest):
    order: list[str] = []

    class Gravador(sync.DirDestination):
        def send(self, source: Path, name: str) -> None:
            order.append(name)
            super().send(source, name)

    d = Gravador(dest.folder)
    r = sync.push(db, d, keep=30, now=T0)
    assert order == ["state-20260101T120000Z.db.gz", "LATEST.json"]
    assert latest(d)["file"] == "state-20260101T120000Z.db.gz" and latest(d)["seq"] == 3
    assert r["seq"] == 3 and r["file"] == "state-20260101T120000Z.db.gz"


def test_push_retains_only_n_newest(db, dest):
    for i in range(4):
        sync.push(db, dest, keep=2, now=T0 + timedelta(minutes=i), force=True)
    names = sorted(n for n in dest.list_names() if n.startswith("state-"))
    assert names == ["state-20260101T120200Z.db.gz", "state-20260101T120300Z.db.gz"]


def test_push_with_retain_equal_to_total_deletes_nothing(db, dest):
    for i in range(2):
        sync.push(db, dest, keep=2, now=T0 + timedelta(minutes=i), force=True)
    assert len([n for n in dest.list_names() if n.startswith("state-")]) == 2


# ── push lock: seq ──────────────────────────────────────────────────────────────────────


def _remote_with_seq(
    db: Path, dest: sync.DirDestination, tmp_path: Path, seq: int, name: str = "outro"
) -> None:
    other = tmp_path / name / "state.db"
    c = core.open_db(other)
    event(c, seq)
    c.close()
    sync.push(other, dest, keep=5, now=T0, force=True)


def test_push_refuses_when_remote_seq_is_larger(db, dest, tmp_path):
    _remote_with_seq(db, dest, tmp_path, 4)  # local = 3
    with pytest.raises(BifrostError, match="sync pull") as e:
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    assert e.value.code == "SYNC_DIVERGED"


def test_push_accepts_equal_or_smaller_seq(db, dest, tmp_path):
    _remote_with_seq(db, dest, tmp_path, 3)  # equal
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    _remote_with_seq(db, dest, tmp_path, 2, "menor")  # smaller
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=2))
    assert latest(dest)["seq"] == 3


# ── push lock: other machine after the last sync ──────────────────────────────────────


def test_push_refuses_remote_written_by_other_machine_after_last_sync(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    meta = latest(dest) | {"machine": "outra-maquina", "sha256": "0" * 64}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(BifrostError, match="another machine") as e:
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))
    assert e.value.code == "SYNC_DIVERGED"


def test_push_accepts_remote_from_other_machine_in_marker(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    meta = latest(dest) | {"machine": "outra-maquina"}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))  # sha equal to the marker's


def test_push_refuses_remote_from_other_machine_without_marker(db, dest, tmp_path):
    _remote_with_seq(db, dest, tmp_path, 3)
    meta = latest(dest) | {"machine": "outra-maquina"}
    (dest.folder / "LATEST.json").write_text(json.dumps(meta))
    with pytest.raises(BifrostError, match="another machine"):
        sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1))


def test_push_force_ignores_both_locks(db, dest, tmp_path):
    _remote_with_seq(db, dest, tmp_path, 9)
    sync.push(db, dest, keep=5, now=T0 + timedelta(minutes=1), force=True)
    assert latest(dest)["seq"] == 3


# ── pull ────────────────────────────────────────────────────────────────────────────────────


def _snapshot_of(tmp_path: Path, dest: sync.DirDestination, seq: int, name: str = "m") -> Path:
    source = tmp_path / name / "state.db"
    c = core.open_db(source)
    phase(c, "remota")
    event(c, seq)
    c.close()
    sync.push(source, dest, keep=5, now=T0, force=True)
    return source


def test_pull_restores_db_and_old_guard(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 5)
    r = sync.pull(db, dest, now=T0)
    assert seq_of(db) == 5
    c = core.open_db(db)
    assert c.execute("SELECT id FROM phases").fetchone()[0] == "remota"
    c.close()
    before = db.with_name("state.db.before-pull-20260101T120000")
    assert before.exists() and seq_of(before) == 3
    assert r["seq"] == 5 and r["backup"] == str(before)


def test_pull_refuses_when_local_seq_is_larger(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 2)  # local = 3
    with pytest.raises(BifrostError, match="has work") as e:
        sync.pull(db, dest, now=T0)
    assert e.value.code == "SYNC_DIVERGED"
    assert seq_of(db) == 3


def test_pull_accepts_equal_or_smaller_local_seq(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 3)  # equal
    sync.pull(db, dest, now=T0)
    _snapshot_of(tmp_path, dest, 8, name="m2")  # local (3) < 8
    sync.pull(db, dest, now=T0 + timedelta(seconds=1))
    assert seq_of(db) == 8


def test_pull_force_replaces_even_with_local_work(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 1)
    sync.pull(db, dest, now=T0, force=True)
    assert seq_of(db) == 1


def test_pull_on_new_machine_does_not_need_backup(tmp_path, dest):
    _snapshot_of(tmp_path, dest, 4)
    new = tmp_path / "nova" / "state.db"
    r = sync.pull(new, dest, now=T0)
    assert seq_of(new) == 4 and r["backup"] is None
    assert not list(new.parent.glob("*.before-pull-*"))


def test_pull_with_corrupt_checksum_replaces_nothing(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 5)
    file_path = dest.folder / latest(dest)["file"]
    file_path.write_bytes(file_path.read_bytes() + b"lixo")
    with pytest.raises(BifrostError, match="sha256") as e:
        sync.pull(db, dest, now=T0)
    assert e.value.code == "SYNC_CHECKSUM"
    assert seq_of(db) == 3
    assert not list(db.parent.glob("*.before-pull-*"))
    assert sorted(p.name for p in db.parent.iterdir() if p.name.startswith(".")) == []


def test_pull_removes_old_wal_and_shm_only_after_swap(dest, tmp_path):
    _snapshot_of(tmp_path, dest, 5)
    db = tmp_path / "nova" / "state.db"  # no db: nothing opens or cleans the old WAL first
    db.parent.mkdir()
    wal, shm = db.with_name("state.db-wal"), db.with_name("state.db-shm")
    wal.write_bytes(b"velho")
    shm.write_bytes(b"velho")
    sync.pull(db, dest, now=T0)
    assert not wal.exists() and not shm.exists()
    assert seq_of(db) == 5


def test_pull_without_remote_snapshot_says_so(db, dest):
    with pytest.raises(BifrostError, match="nothing to pull"):
        sync.pull(db, dest, now=T0)


def test_pull_refuses_file_name_outside_default(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 5)
    (dest.folder / "LATEST.json").write_text(json.dumps(latest(dest) | {"file": "../x.db.gz"}))
    with pytest.raises(BifrostError, match="unexpected"):
        sync.pull(db, dest, now=T0)


def test_push_and_pull_update_marker(db, dest, tmp_path):
    sync.push(db, dest, keep=5, now=T0)
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["remote"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 3
    _snapshot_of(tmp_path, dest, 7)
    sync.pull(db, dest, now=T0 + timedelta(seconds=1))
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["remote"]["sha256"] == latest(dest)["sha256"] and m["seq"] == 7


# ── stable repo key ────────────────────────────────────────────────────────────


def test_key_uses_configured_name_first(repo):
    assert sync.repo_key(repo, SyncCfg("dir:/x", name="fixo")) == "fixo"


def test_key_derived_from_remote_origin(repo):
    git(repo, "remote", "set-url", "origin", "git@github.com:org/Meu_Repo.git")
    assert sync.repo_key(repo, SyncCfg("dir:/x")) == "meu_repo"


def test_key_without_origin_falls_back_to_folder_name(tmp_path):
    folder = tmp_path / "meu-projeto"
    folder.mkdir()
    git(folder, "init", "-q")
    assert sync.repo_key(folder, SyncCfg("dir:/x")) == "meu-projeto"


# ── s3:// backend with a fake `aws` ────────────────────────────────────────────────────────

AWS_FALSO = """#!{python}
import json, os, shutil, sys
raiz = os.environ["FAKE_S3_ROOT"]
with open(os.environ["FAKE_AWS_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("FAKE_AWS_FALHAR"):
    sys.stderr.write("An error occurred (ConnectTimeout): sem rede\\n")
    sys.exit(255)
args = [a for a in sys.argv[1:] if not a.startswith("--")]
def p(uri):
    return os.path.join(raiz, uri[len("s3://"):])
if args[:2] == ["s3", "cp"]:
    src, dst = args[2], args[3]
    if src.startswith("s3://"):
        if not os.path.exists(p(src)):
            sys.stderr.write("fatal error: An error occurred (404) when calling HeadObject\\n")
            sys.exit(1)
        shutil.copyfile(p(src), dst)
    else:
        os.makedirs(os.path.dirname(p(dst)), exist_ok=True)
        shutil.copyfile(src, p(dst))
elif args[:2] == ["s3", "ls"]:
    pasta = p(args[2])
    if not os.path.isdir(pasta):
        sys.exit(1)
    for n in sorted(os.listdir(pasta)):
        print(f"2026-01-01 12:00:00        10 {{n}}")
elif args[:2] == ["s3", "rm"]:
    os.remove(p(args[2]))
else:
    sys.exit(2)
"""


@pytest.fixture
def aws(tmp_path, monkeypatch):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "aws"
    exe.write_text(AWS_FALSO.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_S3_ROOT", str(tmp_path / "s3"))
    log = tmp_path / "aws.log"
    monkeypatch.setenv("FAKE_AWS_LOG", str(log))

    def calls() -> list[list[str]]:
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    return calls


def test_s3_push_and_pull_round_trip_with_fake_aws(db, aws, tmp_path):
    d = sync.S3Destination("s3://bkt/pre fixo;rm -rf/repo")  # prefix is data, not shell
    sync.push(db, d, keep=5, now=T0)
    new = tmp_path / "nova" / "state.db"
    sync.pull(new, d, now=T0)
    assert seq_of(new) == 3
    calls = aws()
    assert all(c[0] == "s3" for c in calls)
    sends = [c[-1] for c in calls if c[1] == "cp" and not c[-2].startswith("s3://")]
    assert sends[-1] == "s3://bkt/pre fixo;rm -rf/repo/LATEST.json"  # LATEST last
    assert sends[0].endswith(".db.gz")


def test_s3_retention_deletes_older_snapshots_with_aws_rm(db, aws, tmp_path):
    d = sync.S3Destination("s3://bkt/repo")
    for i in range(3):
        sync.push(db, d, keep=1, now=T0 + timedelta(minutes=i), force=True)
    rms = [c for c in aws() if c[1] == "rm"]
    assert [c[-1] for c in rms] == [
        "s3://bkt/repo/state-20260101T120000Z.db.gz",
        "s3://bkt/repo/state-20260101T120100Z.db.gz",
    ]
    restantes = sorted(p.name for p in (tmp_path / "s3" / "bkt" / "repo").iterdir())
    assert restantes == ["LATEST.json", "state-20260101T120200Z.db.gz"]


def test_s3_empty_prefix_downloads_nothing(db, aws):
    assert sync.S3Destination("s3://bkt/vazio").read_latest() is None


def test_missing_aws_gives_clear_message(db, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "sem-nada"))
    with pytest.raises(BifrostError, match="aws") as e:
        sync.push(db, sync.S3Destination("s3://bkt/repo"), keep=5, now=T0)
    assert e.value.code == "SYNC_FAILED"


def test_aws_network_error_becomes_message_with_aws_text(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    with pytest.raises(BifrostError, match="ConnectTimeout") as e:
        sync.push(db, sync.S3Destination("s3://bkt/repo"), keep=5, now=T0)
    assert e.value.code == "SYNC_FAILED"


# ── status ──────────────────────────────────────────────────────────────────────────────────


def test_status_without_remote(db, dest):
    s = sync.status(db, dest)
    assert s["divergence"] == "no_remote" and s["local"]["seq"] == 3 and s["remote"] is None


def test_status_is_equal_after_push(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    s = sync.status(db, dest)
    assert s["divergence"] == "equal" and s["remote"]["seq"] == 3


def test_status_remote_newer_local_newer_and_other_machine(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 9)
    assert sync.status(db, dest)["divergence"] == "remote_newer"
    sync.pull(db, dest, now=T0)
    c = core.open_db(db)
    event(c)
    c.close()
    assert sync.status(db, dest)["divergence"] == "local_newer"
    (dest.folder / "LATEST.json").write_text(
        json.dumps(latest(dest) | {"machine": "outra", "sha256": "1" * 64, "seq": 10})
    )
    c = core.open_db(db)
    event(c, 5)
    c.close()
    assert sync.status(db, dest)["divergence"] == "other_machine"


def test_status_with_unreachable_remote_reports_without_raising(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    s = sync.status(db, sync.S3Destination("s3://bkt/repo"))
    assert s["divergence"] == "remote_unreachable" and "ConnectTimeout" in s["error"]


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def _cfg(interval: int = 60) -> SyncCfg:
    return SyncCfg("dir:/x", interval=interval)


def test_doctor_ok_when_local_and_remote_match(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.name == "sync" and v.ok and not v.warning


def test_doctor_warns_empty_db_with_remote_snapshot(tmp_path, dest):
    _snapshot_of(tmp_path, dest, 4)
    empty = tmp_path / "v" / "state.db"
    core.open_db(empty).close()
    v = sync.verify(empty, dest, _cfg(), now=T0)
    assert v.warning and "bifrost sync pull" in v.hint


def test_doctor_warns_remote_is_newer(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 9)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.warning and "newer" in v.detail


def test_doctor_warns_last_automatic_send_failed(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    sync.record_attempt(db, ok=False, error="sem rede", now=T0)
    v = sync.verify(db, dest, _cfg(), now=T0)
    assert v.warning and "sem rede" in v.detail


def test_doctor_warns_pending_send_beyond_three_intervals(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    c = core.open_db(db)
    event(c)
    c.close()
    sync.record_attempt(db, ok=True, error="", now=T0)
    limit = T0 + timedelta(seconds=180)  # exactly 3 intervals: not yet passed
    assert "3 intervals" not in sync.verify(db, dest, _cfg(60), now=limit).detail
    v = sync.verify(db, dest, _cfg(60), now=T0 + timedelta(seconds=181))
    assert v.warning and "3 intervals" in v.detail


def test_doctor_does_not_warn_pending_within_three_intervals(db, dest):
    sync.push(db, dest, keep=5, now=T0)
    c = core.open_db(db)
    event(c)
    c.close()
    sync.record_attempt(db, ok=True, error="", now=T0)
    v = sync.verify(db, dest, _cfg(60), now=T0 + timedelta(seconds=180))
    assert "3 intervals" not in v.detail


# ── automatic send ────────────────────────────────────────────────────────────────────────


def test_tick_only_sends_when_seq_changed(db, dest):
    auto = sync.AutoPusher(db, dest, keep=5, interval=60)
    assert auto.tick() is True  # never sent: sends
    assert auto.tick() is False  # nothing changed
    c = core.open_db(db)
    event(c)
    c.close()
    assert auto.tick() is True
    assert latest(dest)["seq"] == 4


def test_tick_never_raises_and_registers_failure(db, aws, monkeypatch):
    monkeypatch.setenv("FAKE_AWS_FALHAR", "1")
    auto = sync.AutoPusher(db, sync.S3Destination("s3://bkt/repo"), keep=5, interval=60)
    assert auto.tick() is False
    m = json.loads(db.with_name("sync.json").read_text())
    assert m["attempt"]["ok"] is False and "ConnectTimeout" in m["attempt"]["error"]


def test_tick_with_divergence_skips_push_and_records_it(db, dest, tmp_path):
    _snapshot_of(tmp_path, dest, 9)
    auto = sync.AutoPusher(db, dest, keep=5, interval=60)
    assert auto.tick() is False
    assert latest(dest)["seq"] == 9


def test_thread_sends_on_start_and_on_stop_if_pending(db, dest):
    auto = sync.AutoPusher(db, dest, keep=5, interval=3600)
    auto.start()
    auto.stop()
    assert latest(dest)["seq"] == 3
    c = core.open_db(db)
    event(c)
    c.close()
    auto2 = sync.AutoPusher(db, dest, keep=5, interval=3600)
    auto2.start()
    auto2.stop()
    assert latest(dest)["seq"] == 4


def test_interval_thread_sends_change_without_waiting_for_shutdown(db, dest):
    import time

    auto = sync.AutoPusher(db, dest, keep=5, interval=0.05)
    auto.start()
    try:
        c = core.open_db(db)
        event(c, 2)
        c.close()
        for _ in range(100):
            if (dest.folder / "LATEST.json").exists() and latest(dest)["seq"] == 5:
                break
            time.sleep(0.05)
        assert latest(dest)["seq"] == 5
    finally:
        auto.stop()


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def repo_sync(repo, tmp_path, db):
    write(repo, f'[sync]\ndestination = "dir:{tmp_path / "remote"}"\nname = "r"\n')
    return repo


def run(capsys, repo, db, *args):
    rc = cli.main(["--repo", str(repo), "--db", str(db), *args])
    output = capsys.readouterr()
    return rc, output.out, output.err


def test_cli_sync_push_status_pull(repo_sync, db, capsys, tmp_path):
    rc, out, _ = run(capsys, repo_sync, db, "sync", "push")
    assert rc == 0 and json.loads(out)["seq"] == 3
    rc, out, _ = run(capsys, repo_sync, db, "sync", "status")
    assert rc == 0 and json.loads(out)["divergence"] == "equal"
    rc, out, _ = run(capsys, repo_sync, db, "sync", "pull")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_refuses_divergence_and_force_unlocks(repo_sync, db, capsys, tmp_path):
    run(capsys, repo_sync, db, "sync", "push")
    c = core.open_db(db)
    event(c)
    c.close()
    rc, _, err = run(capsys, repo_sync, db, "sync", "pull")
    assert rc == 1 and "has work" in err
    rc, out, _ = run(capsys, repo_sync, db, "sync", "pull", "--force")
    assert rc == 0 and json.loads(out)["seq"] == 3


def test_cli_sync_without_config_table_says_to_enable(repo, db, capsys):
    rc, _, err = run(capsys, repo, db, "sync", "status")
    assert rc == 1 and "[sync]" in err


def test_sync_error_does_not_break_bifrost_status(repo, db, capsys, monkeypatch, tmp_path):
    write(repo, '[sync]\ndestination = "s3://bkt/repo"\n')
    only_git = tmp_path / "so-git"
    only_git.mkdir()
    (only_git / "git").symlink_to(shutil.which("git") or "git")
    monkeypatch.setenv("PATH", str(only_git))  # without `aws`
    rc, _out, _ = run(capsys, repo, db, "status")
    assert rc == 0
    rc, _, err = run(capsys, repo, db, "sync", "push")
    assert rc == 1 and "aws" in err


def test_doctor_prints_sync_check_only_when_configured(repo_sync, db, capsys):
    run(capsys, repo_sync, db, "sync", "push")
    _, out, _ = run(capsys, repo_sync, db, "doctor")
    assert "sync" in [line.split()[1] for line in out.splitlines() if line.split()[:1]]
