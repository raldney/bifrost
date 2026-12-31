"""Run one command with a deadline and leave no process of its group behind.

The command gets its own session, so its children share a process group that can be signalled as
a whole. A process that leaves that group on purpose (`setsid`) is out of reach, but never holds
the call. POSIX only.
"""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

GRACE_S = 5.0
OUTPUT_LIMIT = 64 * 1024
_CHUNK = 64 * 1024
_TICK_S = 0.05
_FLUSH_S = 0.5
_STOP_ALL_GRACE_S = 0.3  # who asked this process to end may kill it soon after
# sent from outside (out of memory, somebody's `kill`), directly or as a shell reports it
_KILLED = frozenset({-signal.SIGKILL, -signal.SIGTERM, 128 + signal.SIGKILL, 128 + signal.SIGTERM})
# a terminal obeys these, and the output belongs to whoever wrote the command: colours, titles,
# clipboard writes, then any control character left
_SEQUENCE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]PX^_].*?(?:\x07|\x1b\\)|[ -/]*[0-~])", re.S)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

_running: set[int] = set()  # process groups of the commands running now, in any thread
_stopping = False


@dataclass(frozen=True)
class Result:
    """How a command ended. `exit_code` is set only when it `finished` (negative: a signal)."""

    ended: Literal["finished", "timed_out", "not_started"]
    exit_code: int | None
    duration: float
    output: str  # tail of stdout and stderr, interleaved
    error: str = ""  # why it could not start

    @property
    def broken(self) -> bool:
        """It did not start, did not end in time or was killed from outside: that says nothing
        about what it was testing. A crash of its own (SIGSEGV, SIGABRT) does."""
        return self.ended != "finished" or self.exit_code in _KILLED


class _Tail:
    """Reads a pipe without blocking past a deadline and keeps only its last `limit` bytes."""

    def __init__(self, fd: int, limit: int) -> None:
        self._fd = fd
        self._limit = limit
        self._data = bytearray()
        self._selector = selectors.DefaultSelector()
        self._selector.register(fd, selectors.EVENT_READ)
        self.closed = False

    def read(self, wait: float) -> None:
        if self.closed:
            time.sleep(wait)
        elif self._selector.select(wait):
            chunk = os.read(self._fd, _CHUNK)
            if not chunk:
                self.closed = True
            self._data += chunk
            del self._data[: max(0, len(self._data) - self._limit)]

    def flush(self) -> None:
        """What is left in the pipe. Bounded: a process outside the group may keep it open."""
        end = time.monotonic() + _FLUSH_S
        while not self.closed and time.monotonic() < end:
            self.read(_TICK_S)
        self._selector.close()

    def text(self) -> str:
        return _plain(self._data.decode("utf-8", errors="replace"))


def _plain(text: str) -> str:
    """`text` with nothing a terminal would obey; a carriage return becomes a new line."""
    text = _SEQUENCE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", text)


def _signal_group(pgid: int, signum: int) -> bool:
    """False when the group has no process left."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signum)
        return True
    return False


def _stop_group(process: subprocess.Popen[bytes], tail: _Tail, grace: float) -> None:
    """SIGTERM, a grace period, then SIGKILL; the latter even if interrupted during the grace."""
    try:
        if _signal_group(process.pid, signal.SIGTERM):
            end = time.monotonic() + grace
            while time.monotonic() < end:
                tail.read(_TICK_S)
                process.poll()  # reap the leader: a zombie still counts as a group member
                if not _signal_group(process.pid, 0):
                    break
    finally:
        _signal_group(process.pid, signal.SIGKILL)
        process.wait()


def stop_all() -> None:
    """Ends every command now running, for a process that is about to end: SIGTERM, a short wait,
    SIGKILL. No other command starts afterwards. Callable from a signal handler."""
    global _stopping
    _stopping = True
    for pgid in tuple(_running):
        _signal_group(pgid, signal.SIGTERM)
    end = time.monotonic() + _STOP_ALL_GRACE_S
    while time.monotonic() < end and any(_signal_group(p, 0) for p in tuple(_running)):
        time.sleep(_TICK_S)
    for pgid in tuple(_running):  # read again: one may have started just before
        _signal_group(pgid, signal.SIGKILL)


def run(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str] | None = None,
    grace: float = GRACE_S,
    limit: int = OUTPUT_LIMIT,
    cancel: Callable[[], bool] | None = None,
) -> Result:
    """Runs `args` (never through a shell) for at most `timeout` seconds.

    `env` replaces the environment; `None` inherits it. `limit` bounds the bytes of output kept.
    Whatever ends the call, including `KeyboardInterrupt`, the whole group is stopped first.
    """
    started = time.monotonic()
    if not args:
        return Result("not_started", None, 0.0, "", "empty command")
    if _stopping:
        return Result("not_started", None, 0.0, "", "bifrost is stopping")
    try:
        process = subprocess.Popen(
            list(args),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except (OSError, ValueError) as e:
        error = f"{type(e).__name__}: {e}"
        return Result("not_started", None, time.monotonic() - started, "", error)
    _running.add(process.pid)
    assert process.stdout is not None
    cancelled = False
    with process.stdout:
        tail = _Tail(process.stdout.fileno(), limit)
        try:
            while process.poll() is None and (left := started + timeout - time.monotonic()) > 0:
                if cancel is not None and cancel():
                    cancelled = True
                    break
                tail.read(min(left, _TICK_S))
            exit_code = process.poll()
            duration = time.monotonic() - started
        finally:
            try:
                _stop_group(process, tail, grace)
            finally:
                _running.discard(process.pid)
        tail.flush()
    ended = "finished" if (exit_code is not None or cancelled) else "timed_out"
    return Result(ended, exit_code, duration, tail.text())
