"""`bifrost.procs`: a command with a deadline that leaves no process of its group behind."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from bifrost import procs

# Writes its pid only once it is set up, so a test never passes because it did not exist.
STUBBORN = "trap '' TERM; echo $$ > \"$1\"; exec sleep 60"
POLITE = 'echo $$ > "$1"; exec sleep 60'
# $0 = child script, $1 = child pid file, $2 = leader pid file
HANGS = 'echo $$ > "$2"; sh -c "$0" sh "$1" & wait'
LEAVES = 'sh -c "$0" sh "$1" & while [ ! -s "$1" ]; do sleep 0.02; done; echo done'


def until(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def dead(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def assert_gone(*pid_files: Path) -> None:
    for pid_file in pid_files:
        pid = int(pid_file.read_text())
        assert until(lambda pid=pid: dead(pid)), f"{pid_file.name} ({pid}) is still alive"


def test_reports_exit_code_output_and_duration(tmp_path: Path) -> None:
    result = procs.run(["sh", "-c", "echo out; echo err >&2; exit 3"], cwd=tmp_path, timeout=10)

    assert (result.ended, result.exit_code) == ("finished", 3)
    assert result.output == "out\nerr\n"
    assert 0 <= result.duration < 10


def test_uses_the_given_cwd_and_environment(tmp_path: Path) -> None:
    result = procs.run(
        ["sh", "-c", 'pwd; echo "$MARK"'],
        cwd=tmp_path,
        timeout=10,
        env={"PATH": os.environ["PATH"], "MARK": "here"},
    )

    assert result.output.splitlines() == [str(tmp_path.resolve()), "here"]


def test_standard_input_is_empty(tmp_path: Path) -> None:
    result = procs.run(["cat"], cwd=tmp_path, timeout=10)

    assert (result.ended, result.output) == ("finished", "")


def test_missing_binary_could_not_start(tmp_path: Path) -> None:
    result = procs.run(["bifrost-no-such-binary"], cwd=tmp_path, timeout=10)

    assert (result.ended, result.exit_code) == ("not_started", None)
    assert "bifrost-no-such-binary" in result.error


@pytest.mark.parametrize("args", [[], ["echo", "a\0b"]])
def test_unusable_arguments_could_not_start(tmp_path: Path, args: list[str]) -> None:
    result = procs.run(args, cwd=tmp_path, timeout=10)

    assert (result.ended, result.exit_code) == ("not_started", None)
    assert result.error


def test_missing_cwd_could_not_start(tmp_path: Path) -> None:
    result = procs.run(["true"], cwd=tmp_path / "absent", timeout=10)

    assert result.ended == "not_started"


def test_exit_127_of_a_command_that_ran_is_finished(tmp_path: Path) -> None:
    result = procs.run(["sh", "-c", "exit 127"], cwd=tmp_path, timeout=10)

    assert (result.ended, result.exit_code) == ("finished", 127)


@pytest.mark.parametrize("child", [POLITE, STUBBORN], ids=["polite", "ignores-sigterm"])
def test_timeout_leaves_neither_command_nor_child(tmp_path: Path, child: str) -> None:
    child_pid, leader_pid = tmp_path / "child", tmp_path / "leader"

    result = procs.run(
        ["sh", "-c", HANGS, child, str(child_pid), str(leader_pid)],
        cwd=tmp_path,
        timeout=2,
        grace=0.3,
    )

    assert (result.ended, result.exit_code) == ("timed_out", None)
    assert result.duration >= 2
    assert_gone(leader_pid, child_pid)


def test_command_that_ignores_sigterm_is_killed(tmp_path: Path) -> None:
    pid = tmp_path / "pid"

    result = procs.run(["sh", "-c", STUBBORN, "sh", str(pid)], cwd=tmp_path, timeout=2, grace=0.3)

    assert result.ended == "timed_out"
    assert_gone(pid)


@pytest.mark.parametrize("child", [POLITE, STUBBORN], ids=["polite", "ignores-sigterm"])
def test_child_left_behind_by_a_finished_command_is_killed(tmp_path: Path, child: str) -> None:
    child_pid = tmp_path / "child"

    result = procs.run(
        ["sh", "-c", LEAVES, child, str(child_pid)], cwd=tmp_path, timeout=20, grace=0.3
    )

    assert (result.ended, result.exit_code, result.output) == ("finished", 0, "done\n")
    assert result.duration < 15
    assert_gone(child_pid)


def test_closed_output_still_times_out(tmp_path: Path) -> None:
    result = procs.run(
        ["sh", "-c", "exec >&- 2>&-; exec sleep 60"], cwd=tmp_path, timeout=1, grace=0.3
    )

    assert result.ended == "timed_out"
    assert result.duration < 30


def test_output_keeps_only_the_tail(tmp_path: Path) -> None:
    noisy = "import sys; sys.stdout.write('x' * 5_000_000); sys.stdout.write('END')"

    result = procs.run([sys.executable, "-c", noisy], cwd=tmp_path, timeout=30, limit=1000)

    assert result.ended == "finished"
    assert result.output == "x" * 997 + "END"


def test_endless_output_still_times_out(tmp_path: Path) -> None:
    result = procs.run(["yes"], cwd=tmp_path, timeout=1, grace=0.3, limit=100)

    assert result.ended == "timed_out"
    assert len(result.output) == 100


def test_output_that_is_not_utf8_is_replaced(tmp_path: Path) -> None:
    result = procs.run(["printf", r"a\377b"], cwd=tmp_path, timeout=10)

    assert result.output == "a\ufffdb"


def test_process_outside_the_group_does_not_hold_the_call(tmp_path: Path) -> None:
    pid = tmp_path / "pid"
    escape = 'setsid sh -c "$0" sh "$1" & while [ ! -s "$1" ]; do sleep 0.02; done'
    try:
        result = procs.run(["sh", "-c", escape, POLITE, str(pid)], cwd=tmp_path, timeout=20)

        assert (result.ended, result.exit_code) == ("finished", 0)
        assert result.duration < 15
    finally:
        os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("interrupts", [1, 2], ids=["once", "again-during-the-grace"])
def test_keyboard_interrupt_kills_the_group(tmp_path: Path, interrupts: int) -> None:
    child_pid, leader_pid = tmp_path / "child", tmp_path / "leader"
    script = (
        "import signal, sys\n"
        "from pathlib import Path\n"
        "from bifrost import procs\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
        "try:\n"
        "    procs.run(sys.argv[1:], cwd=Path.cwd(), timeout=60, grace=float(5))\n"
        "except KeyboardInterrupt:\n"
        "    sys.exit(42)\n"
    )
    command = ["sh", "-c", HANGS, STUBBORN, str(child_pid), str(leader_pid)]
    runner = subprocess.Popen(
        [sys.executable, "-c", script, *command],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(procs.__file__).parents[1])},
    )
    try:
        assert until(lambda: child_pid.is_file() and child_pid.stat().st_size > 0)

        runner.send_signal(signal.SIGINT)
        if interrupts == 2:
            time.sleep(0.5)
            runner.send_signal(signal.SIGINT)

        assert runner.wait(timeout=30) == 42
        assert_gone(leader_pid, child_pid)
    finally:
        runner.kill()


def test_timeout_asks_with_sigterm_and_lets_the_command_clean_up(tmp_path: Path) -> None:
    ready, cleaned = tmp_path / "ready", tmp_path / "cleaned"
    script = 'trap \'echo bye > "$2"; exit 0\' TERM; echo > "$1"; while :; do sleep 0.05; done'
    started = time.monotonic()

    result = procs.run(
        ["sh", "-c", script, "sh", str(ready), str(cleaned)], cwd=tmp_path, timeout=2, grace=20
    )

    assert result.ended == "timed_out"
    assert ready.is_file()
    assert cleaned.read_text() == "bye\n"
    assert time.monotonic() - started < 15  # it left the grace period as soon as the group did


def test_zero_limit_keeps_no_output(tmp_path: Path) -> None:
    result = procs.run(["echo", "hello"], cwd=tmp_path, timeout=10, limit=0)

    assert (result.ended, result.output) == ("finished", "")
