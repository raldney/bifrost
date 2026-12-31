"""What a stop signal does while bifrost has work to put away.

SIGTERM, SIGHUP and SIGQUIT kill a Python process on the spot, `finally` included: commands it
started keep running and a merge stays half done. Work in the main thread uses `unwinding` and
`held_back`. A program whose work runs in other threads, where no exception can be raised from a
handler, calls `stop_commands_first`."""

from __future__ import annotations

import contextlib
import os
import signal
import threading
from collections.abc import Callable, Generator
from types import FrameType

from bifrost import procs

STOPS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def _interrupt(signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt(signal.Signals(signum).name)


@contextlib.contextmanager
def unwinding() -> Generator[None]:
    """Every stop signal raises `KeyboardInterrupt`, so the clean-up runs. One already ignored
    (`nohup`) stays ignored. Outside the main thread nothing changes: Python allows no handler."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    handled = [s for s in STOPS if signal.getsignal(s) != signal.SIG_IGN]
    previous = {s: signal.signal(s, _interrupt) for s in handled}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@contextlib.contextmanager
def held_back() -> Generator[None]:
    """A signal that arrives meanwhile is delivered afterwards, so it cannot leave the clean-up
    half done."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def stop_commands_first(settle: Callable[[], None] = lambda: None) -> None:
    """From now on SIGTERM and SIGHUP stop the commands `procs.run` has running, call `settle` and
    only then end this process, with the status it would have had. Call it in the main thread."""

    def handler(signum: int, _frame: FrameType | None) -> None:
        with contextlib.suppress(Exception):
            procs.stop_all()
            settle()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for signum in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(signum) != signal.SIG_IGN:
            signal.signal(signum, handler)
