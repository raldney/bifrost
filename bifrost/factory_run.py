# pyright: reportPrivateUsage=false
"""`bifrost run` (F3): starts the configured clients one at a time, watches each one and stops it.

The boundary of a run lives in `bifrost-server` (its phase and role); this module makes sure it
exists, by the run token each session records, and judges the run by what it left in the database.
How to configure, limit and stop it: `docs/factory-runner.md`."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from bifrost import core, factory_queue, procs, signals
from bifrost.config import Config
from bifrost.factory_config import Factory
from bifrost.log import log

START_DEADLINE_S = 120.0  # for a session to register the run token
GRACE_S = procs.GRACE_S
TICK_S = 0.2
LEFTOVER_S = 2.0  # for a server outside the client's process group to end by itself
_TAIL = 64 * 1024
# opens the log, points stdout and stderr at it and becomes the client: the output is on disk
# while the client runs, and is kept when the run is cut short
_WRAPPER = (
    "import os, sys\n"
    "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
    "os.dup2(fd, 1)\nos.dup2(fd, 2)\nos.execvp(sys.argv[2], sys.argv[2:])\n"
)
_TABLE = (
    "CREATE TABLE IF NOT EXISTS factory_attempts (phase TEXT PRIMARY KEY,"
    " attempts INTEGER NOT NULL, fingerprint TEXT NOT NULL, parked INTEGER NOT NULL)"
)


@dataclass(frozen=True)
class Done:
    """One finished run. `outcome`: ok, failed, client_failure or stopped."""

    phase: str
    command: str
    ended: str
    exit_code: int | None
    outcome: str
    detail: str
    log: str


@dataclass
class Report:
    runs: list[Done] = field(default_factory=list[Done])
    stopped: str = ""
    parked: list[str] = field(default_factory=list[str])
    skipped: list[factory_queue.Skipped] = field(default_factory=list[factory_queue.Skipped])


@dataclass(frozen=True)
class _Runner:
    con: sqlite3.Connection
    repo: Path
    db: Path
    home: Path  # lock, stop file and logs
    factory: Factory
    config: Config
    start_deadline_s: float
    grace_s: float


class _Abort(Exception):
    """Raised inside `procs.run` to end a run; its `finally` stops the process group."""


def _database(con: sqlite3.Connection) -> Path:
    return Path(next(r["file"] for r in con.execute("PRAGMA database_list") if r["name"] == "main"))


def state_dir(con: sqlite3.Connection) -> Path:
    return _database(con).parent / "factory"


@contextlib.contextmanager
def locked(home: Path) -> Generator[None]:
    """One runner per repository: the lock goes with the database."""
    home.mkdir(parents=True, exist_ok=True)
    with (home / "lock").open("a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise core.BifrostError(
                "a runner is already active for this repository", code="RUN_ALREADY_ACTIVE"
            ) from e
        yield


@contextlib.contextmanager
def locked_phase(home: Path, phase_id: str) -> Generator[None]:
    """Per-phase lock for manual phase launches so multiple phases can run in parallel without
    blocking on the global queue lock, while preventing duplicate runs of the same phase."""
    home.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", phase_id)
    with (home / f"lock-{safe}").open("a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise core.BifrostError(
                f"phase '{phase_id}' is already running", code="RUN_ALREADY_ACTIVE"
            ) from e
        yield


def _has_attempts(con: sqlite3.Connection) -> bool:
    found = con.execute("SELECT 1 FROM sqlite_master WHERE name='factory_attempts'")
    return found.fetchone() is not None


def parked(con: sqlite3.Connection) -> set[str]:
    if not _has_attempts(con):
        return set()
    return {r["phase"] for r in con.execute("SELECT phase FROM factory_attempts WHERE parked")}


def reset(con: sqlite3.Connection, phase_id: str) -> bool:
    """Forgets the failed attempts of the phase; False when there was none."""
    if not _has_attempts(con):
        return False
    with core.transaction(con):
        return bool(con.execute("DELETE FROM factory_attempts WHERE phase=?", (phase_id,)).rowcount)


def _record_failure(runner: _Runner, phase_id: str, fingerprint: str) -> bool:
    """Counts the attempt; True when the phase is now parked: too many attempts, or the same
    failure twice in a row."""
    con = runner.con
    con.execute(_TABLE)
    with core.transaction(con):
        row = con.execute("SELECT * FROM factory_attempts WHERE phase=?", (phase_id,)).fetchone()
        attempts = (row["attempts"] if row else 0) + 1
        repeated = row is not None and row["fingerprint"] == fingerprint
        stop = repeated or attempts >= runner.factory.max_attempts
        con.execute(
            "INSERT OR REPLACE INTO factory_attempts VALUES (?, ?, ?, ?)",
            (phase_id, attempts, fingerprint, stop),
        )
    return stop


def _fingerprint(con: sqlite3.Connection, run: factory_queue.Run, done: Done) -> str:
    """What a failed attempt left behind, without what differs on every run (times, sessions)."""
    f = core._phase(con, run.phase)
    r = core._last_review(con, run.phase)
    review = (r["id"], r["status"], r["verdict"], r["head_sha"]) if r else None
    state = (core.phase_status(con, run.phase), f["claimed_by"], review)
    digest = hashlib.sha1(repr(state).encode()).hexdigest()
    last = con.execute("SELECT MAX(id) FROM events WHERE ref=?", (run.phase,)).fetchone()[0]
    return json.dumps([run.command, done.exit_code, digest, last, done.ended])


def _succeeded(con: sqlite3.Connection, run: factory_queue.Run, before: int) -> bool:
    """An author asked for a new review; a reviewer decided its own."""
    if run.role == "rev":
        found = con.execute(
            "SELECT 1 FROM reviews WHERE id=? AND claimed_by=? AND verdict IS NOT NULL",
            (int(run.review), run.agent),
        )
    else:
        found = con.execute(
            "SELECT 1 FROM reviews WHERE phase_id=? AND implemented_by=? AND id>?",
            (run.phase, run.agent, before),
        )
    return found.fetchone() is not None


def _sessions(con: sqlite3.Connection, token: str) -> list[sqlite3.Row]:
    return con.execute("SELECT * FROM agents WHERE run_token=?", (token,)).fetchall()


def _wrong_id(sessions: list[sqlite3.Row], agent: str) -> str:
    wrong = sorted({s["agent"] for s in sessions} - {agent})
    return f"the run registered as {wrong[0]}, not as {agent}" if wrong else ""


@dataclass
class _Watch:
    """While the client runs: the stop file, the id it registers and the start deadline."""

    runner: _Runner
    agent: str
    token: str
    deadline: float
    aborted: str = ""
    _last_check: float = 0.0

    def _reason(self) -> str:
        if (self.runner.home / "stop").exists():
            return "stop file"
        # its own connection: this runs inside a signal handler or background poll
        con = sqlite3.connect(self.runner.db, timeout=0.1)
        con.row_factory = sqlite3.Row
        with contextlib.closing(con):
            sessions = _sessions(con, self.token)
        if not sessions and time.monotonic() > self.deadline:
            return f"no session registered the run within {self.runner.start_deadline_s:g} s"
        return _wrong_id(sessions, self.agent)

    def should_abort(self) -> bool:
        """Polling counterpart to `_tick`, used when running outside the main thread."""
        now = time.monotonic()
        if now - self._last_check < TICK_S:
            return False
        self._last_check = now
        try:
            reason = self._reason()
        except sqlite3.Error:
            return False
        if reason:
            self.aborted = reason
            return True
        return False

    def _tick(self, _signum: int, _frame: FrameType | None) -> None:
        try:
            reason = self._reason()
        except sqlite3.Error:  # busy: the next tick asks again
            return
        if reason:
            signal.setitimer(signal.ITIMER_REAL, 0)
            self.aborted = reason
            raise _Abort(reason)

    @contextlib.contextmanager
    def watching(self) -> Generator[None]:
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        previous = signal.signal(signal.SIGALRM, self._tick)
        signal.setitimer(signal.ITIMER_REAL, TICK_S, TICK_S)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)


def _environment(
    runner: _Runner, run: factory_queue.Run, token: str, *, ignore_agent_limit: bool = False
) -> dict[str, str]:
    role = getattr(runner.factory, run.command)
    # the admin tools write any phase: a run is limited to one
    inherited = {k: v for k, v in os.environ.items() if k != "BIFROST_ADMIN"}
    env = {
        **inherited,
        "BIFROST_AGENT": run.agent,
        "BIFROST_FAMILY": role.family,
        "BIFROST_ONLY_PHASE": run.phase,
        "BIFROST_ROLE": run.role,
        "BIFROST_RUN_TOKEN": token,
        "BIFROST_REPO": str(runner.repo),
        "BIFROST_DB": str(runner.db),
        "BIFROST_PHASE": run.phase,
        "BIFROST_REVIEW": run.review,
        "BIFROST_WORKTREE": run.worktree,
    }
    if ignore_agent_limit:
        env["BIFROST_IGNORE_AGENT_LIMIT"] = "1"
    return env


def _launch(
    runner: _Runner,
    run: factory_queue.Run,
    watch: _Watch,
    path: Path,
    *,
    ignore_agent_limit: bool = False,
) -> procs.Result:
    env = _environment(runner, run, watch.token, ignore_agent_limit=ignore_agent_limit)
    if shutil.which(run.argv[0], path=env.get("PATH")) is None:
        return procs.Result("not_started", None, 0.0, "", f"{run.argv[0]} not found")
    argv = [sys.executable, "-I", "-c", _WRAPPER, str(path), *run.argv]
    cancel = None if threading.current_thread() is threading.main_thread() else watch.should_abort
    try:
        with watch.watching():
            # from the repository root, not the worktree: a client reads hooks and server
            # registrations from where it starts, and a branch must not choose them
            return procs.run(
                argv, cwd=runner.repo, env=env,
                timeout=runner.factory.timeout_s, grace=runner.grace_s, cancel=cancel,
            )  # fmt: skip
    except _Abort:
        return procs.Result("finished", None, 0.0, "")


def _end_leftovers(sessions: list[sqlite3.Row]) -> None:
    """A client may start its server outside its process group: what still holds the token after a
    short wait is killed."""
    end = time.monotonic() + LEFTOVER_S
    while time.monotonic() < end and not all(core._dead(s) for s in sessions):
        time.sleep(0.05)
    for s in sessions:
        if not core._dead(s) and s["pid"] != os.getpid():
            with contextlib.suppress(OSError):
                os.kill(s["pid"], signal.SIGKILL)


def _clean_up(runner: _Runner, run: factory_queue.Run, token: str) -> None:
    """Whatever ended the run: no process, no claim of a dead session, and the review its own
    reviewer left undecided goes back to the queue."""
    con = runner.con
    _end_leftovers(_sessions(con, token))
    core.reap_dead(con)
    if run.role != "rev":
        return
    with core.transaction(con):
        con.execute(
            "UPDATE reviews SET status='PENDING', claimed_by=NULL, claim_until=NULL"
            " WHERE id=? AND status='CLAIMED' AND claimed_by=? AND verdict IS NULL",
            (int(run.review), run.agent),
        )


def _client_error(factory: Factory, result: procs.Result, path: Path) -> str:
    if result.ended == "not_started":
        return result.error
    if result.exit_code in factory.client_error_exit_codes:
        return f"exit code {result.exit_code}"
    tail = ""
    if path.exists():
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - _TAIL))
            tail = f.read().decode("utf-8", errors="replace")
    found = next((p for p in factory.client_error_patterns if re.search(p, tail)), None)
    return "" if found is None else f"the log matches {found!r}"


def _judge(
    runner: _Runner, run: factory_queue.Run, result: procs.Result, watch: _Watch, path: Path,
    before: int,
) -> tuple[str, str]:  # fmt: skip
    """(outcome, detail) of a run already cleaned up."""
    sessions = _sessions(runner.con, watch.token)
    if watch.aborted == "stop file":
        return "stopped", watch.aborted
    if outside := _wrong_id(sessions, run.agent) or watch.aborted:
        return "client_failure", outside
    # no token, no boundary: whatever it did, under whatever exit status
    if not sessions:
        why = _client_error(runner.factory, result, path)
        return "client_failure", why or "the run ended without registering a session"
    if _succeeded(runner.con, run, before):
        return "ok", ""
    if why := _client_error(runner.factory, result, path):
        return "client_failure", why
    return "failed", "timed out" if result.ended == "timed_out" else "no progress"


def _log_file(runner: _Runner, run: factory_queue.Run) -> Path:
    logs = runner.home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", run.phase)
    return logs / f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}-{safe}-{run.command}.log"


def _prune(runner: _Runner) -> None:
    for old in sorted((runner.home / "logs").glob("*.log"))[: -runner.factory.log_keep]:
        old.unlink(missing_ok=True)


def _one(
    runner: _Runner, run: factory_queue.Run, *, ignore_agent_limit: bool = False
) -> Done:
    token = uuid.uuid4().hex
    path = _log_file(runner, run)
    before = runner.con.execute("SELECT COALESCE(MAX(id), 0) FROM reviews").fetchone()[0]
    watch = _Watch(runner, run.agent, token, time.monotonic() + runner.start_deadline_s)
    log(f"{run.command} of {run.phase} as {run.agent}; log: {path}", who="run")
    try:
        result = _launch(runner, run, watch, path, ignore_agent_limit=ignore_agent_limit)
    finally:
        with signals.held_back():
            _clean_up(runner, run, token)
            _prune(runner)
    outcome, detail = _judge(runner, run, result, watch, path, before)
    log(f"{run.phase}: {outcome}{f' ({detail})' if detail else ''}", who="run")
    return Done(run.phase, run.command, result.ended, result.exit_code, outcome, detail, str(path))


def run_phase(
    con: sqlite3.Connection,
    repo: Path,
    factory: Factory,
    phase_id: str,
    *,
    config: Config,
    ignore_agent_limit: bool = True,
    start_deadline_s: float = START_DEADLINE_S,
    grace_s: float | None = None,
) -> Done:
    """Manually launch one ready phase directly via the configured `.impl` client, bypassing
    `max_agents` when `ignore_agent_limit=True` and using a per-phase lock."""
    _refuse_nested()
    home = state_dir(con)
    runner = _Runner(
        con, repo, _database(con), home, factory, config, start_deadline_s,
        GRACE_S if grace_s is None else grace_s,
    )  # fmt: skip
    commands = {name: getattr(factory, name).command for name in ("impl", "fix", "rev")}
    with locked_phase(home, phase_id), signals.unwinding():
        core.reap_dead(con)
        reset(con, phase_id)
        planned = factory_queue.plan_for_phase(
            con, repo, commands, phase_id, config=config, ignore_agent_limit=ignore_agent_limit
        )
        done = _one(runner, planned, ignore_agent_limit=ignore_agent_limit)
        if done.outcome == "ok":
            reset(con, phase_id)
        return done


def _plan(
    con: sqlite3.Connection, repo: Path, factory: Factory, config: Config
) -> factory_queue.Plan:
    commands = {name: getattr(factory, name).command for name in ("impl", "fix", "rev")}
    return factory_queue.plan_runs(con, repo, commands, parked=parked(con), config=config)


def _step(runner: _Runner, report: Report) -> str:
    """Runs the next one; returns why the runner stops, or ""."""
    stop = runner.home / "stop"
    if stop.exists():
        stop.unlink()
        return "stop file"
    if len(report.runs) >= runner.factory.max_runs:
        return f"max_runs ({runner.factory.max_runs}) reached"
    core.reap_dead(runner.con)
    plan = _plan(runner.con, runner.repo, runner.factory, runner.config)
    report.skipped = list(plan.skipped)
    if not plan.runs:
        return "nothing left to run"
    run = plan.runs[0]
    done = _one(runner, run)
    report.runs.append(done)
    if done.outcome == "ok":
        reset(runner.con, run.phase)
    elif done.outcome == "failed":
        if _record_failure(runner, run.phase, _fingerprint(runner.con, run, done)):
            log(f"{run.phase} parked; `bifrost run --reset {run.phase}` tries again", who="run")
    elif done.outcome == "client_failure":
        return f"client failure in {run.phase}: {done.detail} (log: {done.log})"
    return ""


def _refuse_nested() -> None:
    if os.environ.get("BIFROST_RUN_TOKEN"):
        raise core.BifrostError("a run cannot start another runner", code="RUN_NESTED")


def run(
    con: sqlite3.Connection,
    repo: Path,
    factory: Factory,
    *,
    config: Config,
    start_deadline_s: float = START_DEADLINE_S,
    grace_s: float | None = None,
) -> Report:
    """Runs what the queue offers until it is empty, `max_runs`, the stop file or a client
    failure. `KeyboardInterrupt` (also from SIGTERM and SIGHUP) goes through, with no process
    left."""
    _refuse_nested()
    home = state_dir(con)
    runner = _Runner(
        con, repo, _database(con), home, factory, config, start_deadline_s,
        GRACE_S if grace_s is None else grace_s,
    )  # fmt: skip
    report = Report()
    with locked(home), signals.unwinding():
        if (home / "stop").exists():
            raise core.BifrostError(
                f"the stop file is there: delete {home / 'stop'} to run again", code="RUN_STOPPED"
            )
        while not report.stopped:
            report.stopped = _step(runner, report)
    report.parked = sorted(parked(con))
    return report


def dry_run(
    con: sqlite3.Connection, repo: Path, factory: Factory, *, config: Config
) -> dict[str, Any]:
    """What `run` would start now and what it leaves out; writes nothing."""
    plan = _plan(con, repo, factory, config)
    return {
        "would_run": [{**r.values, "command": r.command, "argv": list(r.argv)} for r in plan.runs],
        "skipped": [{"phase": s.phase, "reason": s.reason} for s in plan.skipped],
        "parked": sorted(parked(con)),
    }
