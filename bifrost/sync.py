"""Native sync of the state database (`[sync]` in `.bifrost/config.toml`).

The database lives outside git, per machine. `push` uploads a consistent snapshot
(`sqlite3.Connection.backup`, gzip) to a destination (`s3://bucket/prefix` through the `aws` CLI, or
`dir:/path`); `pull` restores it. One writer at a time: both directions refuse when they would throw
work away, unless `force`. The sync is best-effort: the automatic sender never raises.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bifrost import core
from bifrost.config import SyncCfg
from bifrost.connect import Check
from bifrost.errors import BifrostError
from bifrost.log import log

LATEST = "LATEST.json"
VERSION = 1
SNAPSHOT_PATTERN = re.compile(r"state-\d{8}T\d{6}Z\.db\.gz")
# Old (Portuguese) key -> English key of LATEST.json and of the sync marker. Snapshots already at
# a destination carry the old ones, so every reader goes through `_english`.
_OLD_KEYS = {
    "versao": "version", "quando": "when", "maquina": "machine", "escritor": "writer",
    "arquivo": "file", "erro": "error", "ultimo_ok": "last_ok", "tentativa": "attempt",
    "remoto": "remote",
}  # fmt: skip
PAGES_PER_STAGE = 16
TIMEOUT_AWS_S = 300


def _json_object(text: str) -> dict[str, Any]:
    """Parses a JSON object (ValueError for anything else)."""
    parsed: dict[str, Any] = json.loads(text)
    if type(parsed) is not dict:
        raise ValueError("not a JSON object")
    return parsed


def _english(parsed: dict[str, Any]) -> dict[str, Any]:
    """The same object with the old keys renamed (a key already in English is kept)."""
    output = {_OLD_KEYS.get(k, k): v for k, v in parsed.items() if _OLD_KEYS.get(k) not in parsed}
    for key in ("attempt", "remote"):
        if isinstance(output.get(key), dict):
            output[key] = _english(output[key])
    return output


class SyncError(BifrostError):
    def __init__(self, message: str, *, code: str = "SYNC_FAILED") -> None:
        super().__init__(message, code=code)


# ── destinations ────────────────────────────────────────────────────────────────────────────


class Destination(ABC):
    @abstractmethod
    def send(self, source: Path, name: str) -> None: ...

    @abstractmethod
    def download(self, name: str, destination: Path) -> None: ...

    @abstractmethod
    def list_names(self) -> list[str]: ...

    @abstractmethod
    def delete(self, name: str) -> None: ...

    def read_latest(self) -> dict[str, Any] | None:
        if LATEST not in self.list_names():
            return None
        with tempfile.TemporaryDirectory() as t:
            file_path = Path(t) / LATEST
            self.download(LATEST, file_path)
            try:
                meta = _json_object(file_path.read_text(encoding="utf-8"))
            except ValueError as e:
                raise SyncError(
                    f"{LATEST} at the destination is not a valid JSON object ({e})"
                ) from e
        meta = _english(meta)
        if not {"seq", "sha256", "file"} <= set(meta):
            raise SyncError(f"{LATEST} at the destination is missing fields (seq, sha256, file)")
        return meta


class DirDestination(Destination):
    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def send(self, source: Path, name: str) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp = self.folder / f".{name}.partial"
            shutil.copyfile(source, tmp)
            os.replace(tmp, self.folder / name)  # the file appears whole or not at all
        except OSError as e:
            raise SyncError(f"could not write {name} to {self.folder}: {e}") from e

    def download(self, name: str, destination: Path) -> None:
        try:
            shutil.copyfile(self.folder / name, destination)
        except OSError as e:
            raise SyncError(f"could not read {name} from {self.folder}: {e}") from e

    def list_names(self) -> list[str]:
        if not self.folder.is_dir():
            return []
        return sorted(p.name for p in self.folder.iterdir() if p.is_file() and p.name[0] != ".")

    def delete(self, name: str) -> None:
        try:
            (self.folder / name).unlink(missing_ok=True)
        except OSError as e:
            raise SyncError(f"could not delete {name} from {self.folder}: {e}") from e


class S3Destination(Destination):
    """`aws s3` as a subprocess: argument list, never a shell; the prefix is passed as data."""

    def __init__(self, uri: str) -> None:
        self.base = uri.rstrip("/")

    def _aws(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["aws", "s3", *args], capture_output=True, text=True, check=False,
                timeout=TIMEOUT_AWS_S,
            )  # fmt: skip
        except FileNotFoundError as e:
            raise SyncError(
                "the `aws` CLI was not found in PATH: install it (or use a `dir:` destination)"
            ) from e
        except subprocess.TimeoutExpired as e:
            raise SyncError(f"`aws s3 {args[0]}` timed out after {TIMEOUT_AWS_S}s") from e

    def _require(self, *args: str) -> subprocess.CompletedProcess[str]:
        r = self._aws(*args)
        if r.returncode != 0:
            detail = (r.stderr.strip() or r.stdout.strip() or f"exit code {r.returncode}")[-300:]
            raise SyncError(f"`aws s3 {args[0]}` failed: {detail}")
        return r

    def send(self, source: Path, name: str) -> None:
        self._require("cp", "--only-show-errors", str(source), f"{self.base}/{name}")

    def download(self, name: str, destination: Path) -> None:
        self._require("cp", "--only-show-errors", f"{self.base}/{name}", str(destination))

    def list_names(self) -> list[str]:
        r = self._aws("ls", f"{self.base}/")
        if r.returncode == 1 and not r.stdout.strip() and not r.stderr.strip():
            return []  # `aws s3 ls` on an empty prefix: exit 1 with no output
        if r.returncode != 0:
            raise SyncError(f"`aws s3 ls` failed: {(r.stderr.strip() or r.stdout.strip())[-300:]}")
        return sorted(
            parts[-1] for x in r.stdout.splitlines() if len(parts := x.split(maxsplit=3)) == 4
        )

    def delete(self, name: str) -> None:
        self._require("rm", "--only-show-errors", f"{self.base}/{name}")


def repo_key(repo: Path, cfg: SyncCfg) -> str:
    """Stable repository key at the destination: `name`, else the slug of the `origin` URL, else
    the folder name. Not the state path's hash: it must be the same on every machine."""
    if cfg.name:
        return cfg.name
    r = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    url = r.stdout.strip().rstrip("/").removesuffix(".git") if r.returncode == 0 else ""
    last = re.split(r"[/:]", url)[-1] if url else ""
    slug = re.sub(r"[^a-z0-9._-]+", "-", last.lower()).strip("-.")
    return slug or core.repo_name(repo)


def open_destination(cfg: SyncCfg, key: str) -> Destination:
    if cfg.destination.startswith("s3://"):
        return S3Destination(f"{cfg.destination.rstrip('/')}/{key}")
    return DirDestination(Path(cfg.destination[len("dir:") :]) / key)


# ── local state ─────────────────────────────────────────────────────────────────────────────


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_db(db: Path) -> None:
    if not db.is_file():
        raise SyncError(f"no local state at {db}", code="SYNC_NO_STATE")


def read_local_seq(db: Path) -> int:
    """Highest id of the `events` table: the write position of this database."""
    _require_db(db)
    con = sqlite3.connect(db, timeout=10)
    try:
        return int(con.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0])
    finally:
        con.close()


def _phases(db: Path) -> int:
    con = sqlite3.connect(db, timeout=10)
    try:
        return int(con.execute("SELECT count(*) FROM phases").fetchone()[0])
    finally:
        con.close()


def _marker_file(db: Path) -> Path:
    return db.with_name("sync.json")


def _read_marker(db: Path) -> dict[str, Any]:
    try:
        return _english(_json_object(_marker_file(db).read_text(encoding="utf-8")))
    except OSError, ValueError:
        return {}


def _sub(parsed: dict[str, Any], key: str) -> dict[str, Any]:
    sub: dict[str, Any] = parsed.get(key) or {}
    return sub


def _write_marker(db: Path, fields: dict[str, Any]) -> None:
    parsed = _read_marker(db) | fields
    tmp = _marker_file(db).with_suffix(".tmp")
    tmp.write_text(json.dumps(parsed, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _marker_file(db))


def record_attempt(db: Path, *, ok: bool, error: str, now: datetime | None = None) -> None:
    """Outcome of the last automatic send, read by `bifrost doctor`."""
    t = _iso(_now(now))
    extra = {"last_ok": t} if ok else {}
    _write_marker(db, {"attempt": {"when": t, "ok": ok, "error": error}, **extra})


def _machine() -> str:
    return socket.gethostname()


# ── snapshot ────────────────────────────────────────────────────────────────────────────────


def create_snapshot(
    db: Path,
    folder: Path,
    *,
    now: datetime | None = None,
    during_backup: Callable[[], None] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Consistent copy (backup API: safe with WAL and with writers running), gzipped. Returns the
    file and the `LATEST.json` content that describes it. `during_backup` runs between backup
    steps (tests write to the database there)."""
    _require_db(db)
    t = _now(now)
    folder.mkdir(parents=True, exist_ok=True)
    raw_db = folder / "snapshot.db"
    source = sqlite3.connect(db, timeout=10)
    copy = sqlite3.connect(raw_db)

    def step(_state: int, _remaining: int, _total: int) -> None:
        if during_backup:
            during_backup()

    try:
        source.backup(copy, pages=PAGES_PER_STAGE, progress=step if during_backup else None)
        seq = int(copy.execute("SELECT coalesce(max(id), 0) FROM events").fetchone()[0])
    finally:
        copy.close()
        source.close()
    name = f"state-{t.strftime('%Y%m%dT%H%M%SZ')}.db.gz"
    file = folder / name
    with raw_db.open("rb") as f, gzip.open(file, "wb") as g:
        shutil.copyfileobj(f, g)
    raw_db.unlink()
    meta = {
        "version": VERSION, "when": _iso(t), "machine": _machine(),
        "writer": os.environ.get("BIFROST_AGENT") or f"pid:{os.getpid()}",
        "seq": seq, "sha256": hashlib.sha256(file.read_bytes()).hexdigest(), "file": name,
    }  # fmt: skip
    return file, meta


# ── divergence rules ────────────────────────────────────────────────────────────────────────


def _from_other_machine_after_sync(remote: dict[str, Any], marker: dict[str, Any]) -> bool:
    seen = _sub(marker, "remote").get("sha256")
    return remote.get("sha256") != seen and remote.get("machine") != _machine()


def _classify(local_seq: int, remote: dict[str, Any] | None, marker: dict[str, Any]) -> str:
    if remote is None:
        return "no_remote"
    if remote["seq"] > local_seq:
        return "remote_newer"
    if _from_other_machine_after_sync(remote, marker):
        return "other_machine"
    return "local_newer" if remote["seq"] < local_seq else "equal"


# ── push / pull / status ────────────────────────────────────────────────────────────────────


def push(
    db: Path,
    destination: Destination,
    *,
    keep: int,
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    local_seq = read_local_seq(db)
    remote = destination.read_latest()
    marker = _read_marker(db)
    if remote is not None and not force:
        state = _classify(local_seq, remote, marker)
        if state == "remote_newer":
            raise SyncError(
                f"push refused: the remote snapshot is newer (seq {remote['seq']} > local "
                f"{local_seq}). Run `bifrost sync pull` first, or `bifrost sync push --force` to "
                "overwrite it",
                code="SYNC_DIVERGED",
            )
        if state == "other_machine":
            raise SyncError(
                f"push refused: the remote was written by another machine "
                f"({remote.get('machine')}) after this one's last pull/push. "
                "Run `bifrost sync pull` (or `bifrost sync push --force` to overwrite it)",
                code="SYNC_DIVERGED",
            )
    with tempfile.TemporaryDirectory() as t:
        file, meta = create_snapshot(db, Path(t), now=now)
        destination.send(file, file.name)  # the snapshot first, LATEST.json last
        latest = Path(t) / LATEST
        latest.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        destination.send(latest, LATEST)
    ts = meta["when"]
    _write_marker(db, {"seq": meta["seq"], "remote": meta, "last_ok": ts})
    result = {k: meta[k] for k in ("file", "seq", "sha256", "when")}
    result["deleted"], result["warning"] = _retain(destination, keep)
    return result


def _retain(destination: Destination, keep: int) -> tuple[list[str], str | None]:
    """Deletes the oldest snapshots beyond `keep`. A failure here does not undo the push."""
    try:
        names = sorted(n for n in destination.list_names() if SNAPSHOT_PATTERN.fullmatch(n))
        old = names[: max(0, len(names) - keep)]
        for n in old:
            destination.delete(n)
    except BifrostError as e:
        return [], f"retention failed: {e}"
    return old, None


def pull(
    db: Path, destination: Destination, *, force: bool = False, now: datetime | None = None
) -> dict[str, Any]:
    remote = destination.read_latest()
    if remote is None:
        raise SyncError("nothing to pull: the destination has no snapshot yet")
    name = str(remote["file"])
    if not SNAPSHOT_PATTERN.fullmatch(name):
        raise SyncError(f"{LATEST} names an unexpected file ({name!r}); refusing to download it")
    local_seq = read_local_seq(db) if db.is_file() else 0
    if not force and local_seq > remote["seq"]:
        raise SyncError(
            f"pull refused: the local database has work the snapshot does not (seq {local_seq} > "
            f"{remote['seq']}). Run `bifrost sync push` first, or `bifrost sync pull --force` to "
            "replace it (the current one is kept as state.db.before-pull-*)",
            code="SYNC_DIVERGED",
        )
    db.parent.mkdir(parents=True, exist_ok=True)
    new = db.with_name(f".{db.name}.new-{os.getpid()}")
    try:
        with tempfile.TemporaryDirectory() as t:
            downloaded = Path(t) / name
            destination.download(name, downloaded)
            if hashlib.sha256(downloaded.read_bytes()).hexdigest() != remote["sha256"]:
                raise SyncError(
                    f"{name}: sha256 does not match {LATEST}; nothing was replaced",
                    code="SYNC_CHECKSUM",
                )
            _decompress(downloaded, new)
        backup = _store_current(db, _now(now))
        os.replace(new, db)
        for suffix in ("-wal", "-shm"):  # stale WAL of the old database must not meet the new one
            db.with_name(db.name + suffix).unlink(missing_ok=True)
    finally:
        new.unlink(missing_ok=True)
    _write_marker(db, {"seq": remote["seq"], "remote": remote})
    return {"file": name, "seq": remote["seq"], "sha256": remote["sha256"],
            "backup": str(backup) if backup else None}  # fmt: skip


def _decompress(source: Path, destination: Path) -> None:
    try:
        with gzip.open(source, "rb") as g, destination.open("wb") as f:
            shutil.copyfileobj(g, f)
        con = sqlite3.connect(destination)
        try:
            ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            con.close()
    except (OSError, EOFError, sqlite3.Error) as e:
        raise SyncError(f"the snapshot could not be restored: {e}", code="SYNC_CHECKSUM") from e
    if not ok:
        raise SyncError("the snapshot failed the integrity check", code="SYNC_CHECKSUM")


def _store_current(db: Path, t: datetime) -> Path | None:
    if not db.is_file():
        return None
    copy = db.with_name(f"{db.name}.before-pull-{t.strftime('%Y%m%dT%H%M%S')}")
    source = sqlite3.connect(db, timeout=10)
    destination = sqlite3.connect(copy)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return copy


def status(db: Path, destination: Destination) -> dict[str, Any]:
    """Local x remote. Never raises on a remote failure: it reports it."""
    exists = db.is_file()
    local = {"exists": exists, "seq": read_local_seq(db) if exists else 0,
             "phases": _phases(db) if exists else 0}  # fmt: skip
    try:
        remote = destination.read_latest()
    except BifrostError as e:
        return {"local": local, "remote": None, "divergence": "remote_unreachable",
                "error": str(e)}  # fmt: skip
    marker = _read_marker(db)
    return {
        "local": local,
        "remote": {k: remote.get(k) for k in ("seq", "when", "machine", "writer", "file")}
        if remote else None,
        "divergence": _classify(local["seq"], remote, marker),
        "last_automatic_push": marker.get("attempt"),
    }  # fmt: skip


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def verify(
    db: Path, destination: Destination, cfg: SyncCfg, *, now: datetime | None = None
) -> Check:
    name = "sync"
    s = status(db, destination)
    local, divergence = _sub(s, "local"), str(s["divergence"])
    remote = _sub(s, "remote")  # empty = no snapshot at the destination
    marker = _read_marker(db)
    attempt = _sub(marker, "attempt")

    def warning(detail: str, hint: str) -> Check:
        return Check(name, True, detail, hint, warning=True)

    if divergence == "remote_unreachable":
        return warning(f"remote unreachable: {s['error']}"[:200], "check the destination and `aws`")
    if attempt and not attempt.get("ok"):
        return warning(
            f"last automatic push failed: {attempt.get('error')}"[:200], "bifrost sync push"
        )
    if local["phases"] == 0 and remote:
        return warning(
            "the local database is empty but a remote snapshot exists", "bifrost sync pull"
        )
    if divergence == "remote_newer":
        return warning(f"remote is newer (seq {remote['seq']} > local {local['seq']})",
                     "bifrost sync pull")  # fmt: skip
    if divergence == "other_machine":
        return warning(f"remote was written by another machine ({remote['machine']}) since "
                     "the last sync", "bifrost sync pull")  # fmt: skip
    if divergence == "no_remote":
        return warning("no snapshot at the destination yet", "bifrost sync push")
    if divergence == "local_newer" and cfg.interval > 0 and marker.get("last_ok"):
        last = datetime.strptime(marker["last_ok"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        if (_now(now) - last).total_seconds() > 3 * cfg.interval:
            return warning("unsent changes for more than 3 intervals", "bifrost sync push")
    detail = (
        f"local and remote match (seq {local['seq']})"
        if divergence == "equal"
        else (f"local is ahead (seq {local['seq']} > {remote['seq']}): next push is due")
    )
    return Check(name, True, detail)


# ── automatic sender ────────────────────────────────────────────────────────────────────────


class AutoPusher:
    """Daemon thread: every `interval` seconds, pushes if the write position changed. One more
    push when it stops. It never raises: a failure is logged and recorded for `bifrost doctor`."""

    def __init__(self, db: Path, destination: Destination, *, keep: int, interval: float) -> None:
        self.db, self.destination, self.keep, self.interval = db, destination, keep, interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def tick(self) -> bool:
        """True when a push happened."""
        with self._lock:
            try:
                seq = read_local_seq(self.db)
                if seq == 0 or seq == _read_marker(self.db).get("seq"):
                    return False  # nothing to back up / nothing changed since the last sync
                push(self.db, self.destination, keep=self.keep)
                record_attempt(self.db, ok=True, error="")
                return True
            except Exception as e:  # best effort: the sync must never take bifrost down
                log(f"sync: automatic push failed: {e}")
                with contextlib.suppress(OSError):
                    record_attempt(self.db, ok=False, error=str(e)[:300])
                return False

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="bifrost-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        self.tick()
