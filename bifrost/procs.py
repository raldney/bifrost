"""Run one command with a deadline and leave no process of its group behind.

The command gets its own session, so its children share a process group that can be signalled as
a whole. A process that leaves that group on purpose (`setsid`) is out of reach, but never holds
the call. POSIX only.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

GRACE_S = 5.0
OUTPUT_LIMIT = 64 * 1024
_CHUNK = 64 * 1024
_TICK_S = 0.05
_FLUSH_S = 0.5


@dataclass(frozen=True)
class Result:
    """How a command ended. `exit_code` is set only when it `finished` (negative: a signal)."""

    ended: Literal["finished", "timed_out", "not_started"]
    exit_code: int | None
    duration: float
    output: str  # tail of stdout and stderr, interleaved
    error: str = ""  # why it could not start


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
        return self._data.decode("utf-8", errors="replace")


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


def run(
    args: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    env: Mapping[str, str] | None = None,
    grace: float = GRACE_S,
    limit: int = OUTPUT_LIMIT,
) -> Result:
    """Runs `args` (never through a shell) for at most `timeout` seconds.

    `env` replaces the environment; `None` inherits it. `limit` bounds the bytes of output kept.
    Whatever ends the call, including `KeyboardInterrupt`, the whole group is stopped first.
    """
    started = time.monotonic()
    if not args:
        return Result("not_started", None, 0.0, "", "empty command")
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
    assert process.stdout is not None
    with process.stdout:
        tail = _Tail(process.stdout.fileno(), limit)
        try:
            while process.poll() is None and (left := started + timeout - time.monotonic()) > 0:
                tail.read(min(left, _TICK_S))
            exit_code = process.poll()
            duration = time.monotonic() - started
        finally:
            _stop_group(process, tail, grace)
        tail.flush()
    ended = "timed_out" if exit_code is None else "finished"
    return Result(ended, exit_code, duration, tail.text())
