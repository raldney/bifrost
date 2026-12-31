"""A stop signal, or a closed terminal, leaves no command running and no merge half done."""

import os
import pty
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bifrost import core, merge, procs
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.log import log
from bifrost.merge import merge_phase
from tests import test_native_merge
from tests.conftest import commit_file, git, phase

built = test_native_merge.built  # fixture: phase cancel-1.1 APPROVED on staging, own checkout
PHASE = "cancel-1.1"
ROOT = Path(__file__).parent.parent
ENV = {**os.environ, "PYTHONPATH": str(ROOT)}


def beating(tmp_path: Path) -> tuple[Path, str]:
    """A check that writes to a file for 30 s."""
    beat, script = tmp_path / "beat", tmp_path / "beating.py"
    script.write_text(
        "import time\nfor _ in range(300):\n"
        f" open({str(beat)!r}, 'a').write('x')\n time.sleep(.1)\n"
    )
    return beat, f"{sys.executable} {script}"


def wait_for(path: Path) -> None:
    end = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.02)


def stopped(beat: Path) -> bool:
    size = beat.stat().st_size
    time.sleep(0.5)
    return beat.stat().st_size == size


def merging(repo: Path, db: Path, checkout: Path, check: str, before: str = "") -> list[str]:
    code = (
        "from pathlib import Path\nfrom bifrost import core, merge, signals\n"
        f"from bifrost.config import Config, MergeCfg\n{before}\n"
        f"cfg = Config(merge=MergeCfg(worktree=Path({str(checkout)!r}), checks=({check!r},)))\n"
        f"con = core.open_db({str(db)!r})\n"
        f"merge.merge_phase(con, Path({str(repo)!r}), cfg, {PHASE!r})\n"
    )
    return [sys.executable, "-c", code]


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT])
def test_a_signal_during_the_checks_undoes_the_merge(built, repo, tmp_path, signum):
    con, db, _, checkout, _ = built
    beat, check = beating(tmp_path)
    before = git(checkout, "rev-parse", "HEAD")
    p = subprocess.Popen(merging(repo, db, checkout, check), env=ENV, stderr=subprocess.DEVNULL)
    wait_for(beat)
    p.send_signal(signum)
    assert p.wait(20) != 0
    assert stopped(beat) and git(checkout, "rev-parse", "HEAD") == before
    assert core.phase_status(con, PHASE) == "APPROVED"
    merge_phase(con, repo, Config(merge=MergeCfg(worktree=checkout)), PHASE)
    assert core.phase_status(con, PHASE) == "MERGED"


def test_a_closed_terminal_undoes_the_merge_even_with_changes_to_report(built, repo, tmp_path):
    """The clean-up logs what it could not simply reset, and there is no terminal to log to."""
    _, db, _, checkout, _ = built
    beat, check = beating(tmp_path)
    before = git(checkout, "rev-parse", "HEAD")
    terminal, theirs = pty.openpty()
    own = "import fcntl, termios\nfcntl.ioctl(0, termios.TIOCSCTTY, 0)"
    p = subprocess.Popen(
        merging(repo, db, checkout, check, own), env={**ENV, "BIFROST_QUIET": "0"},
        stdin=theirs, stdout=theirs, stderr=theirs, start_new_session=True,
    )  # fmt: skip
    os.close(theirs)
    wait_for(beat)
    (checkout / "README.md").write_text("edited by hand\n")
    os.close(terminal)
    assert p.wait(20) != 0
    assert stopped(beat) and git(checkout, "rev-parse", "HEAD") == before
    assert (checkout / "README.md").read_text() == "edited by hand\n"


@pytest.mark.parametrize("moment", ["pushing", "recording"])
def test_a_push_that_landed_is_recorded_whenever_the_signal_comes(built, repo, moment):
    con, db, _, checkout, _ = built
    kill = "os.kill(os.getpid(), signal.SIGHUP)"
    before = {
        "pushing": "import os, signal\nreal = merge._push\ndef push(*a):\n real(*a)\n "
        f"{kill}\n return ''\nmerge._push = push",
        "recording": "import os, signal\nreal = merge._mark_merged\ndef mark(*a):\n "
        f"{kill}\n return real(*a)\nmerge._mark_merged = mark",
    }[moment]
    p = subprocess.run(merging(repo, db, checkout, "true", before), env=ENV, capture_output=True)
    assert p.returncode != 0 and b"SIGHUP" in p.stderr
    assert core.phase_status(con, PHASE) == "MERGED"
    git(repo, "fetch", "-q", "origin", "staging")
    assert git(checkout, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/staging")


def test_a_network_that_stalls_after_the_push_does_not_hold_the_merge(built, repo, tmp_path):
    con, db, _, checkout, _ = built
    stall = tmp_path / "stall"
    stall.write_text("#!/bin/sh\nsleep 60\n")
    stall.chmod(0o755)
    before = (
        "import subprocess\nmerge.FETCH_TIMEOUT_S = 1\nreal = merge._push\ndef push(c, b):\n"
        " out = real(c, b)\n"
        f" subprocess.run(['git', '-C', str(c), 'config', 'remote.origin.uploadpack', '{stall}'])\n"
        " return out\nmerge._push = push"
    )
    p = subprocess.run(merging(repo, db, checkout, "true", before), env=ENV, timeout=25)
    assert p.returncode == 0 and core.phase_status(con, PHASE) == "MERGED"
    data = con.execute("SELECT data FROM events WHERE kind='review_decided' ORDER BY id DESC")
    assert "could not update origin/staging" in data.fetchone()[0]


def test_a_merge_made_by_hand_during_the_checks_is_never_reset_away(built, repo, tmp_path):
    con, _, _, checkout, _ = built
    git(repo, "checkout", "-q", "-b", "mine", "origin/staging")
    commit_file(repo, "mine.txt")
    git(repo, "checkout", "-q", "main")
    script = tmp_path / "hand.py"
    script.write_text(
        "import os, signal, subprocess\n"
        "subprocess.run(['git', 'merge', '-q', '--no-ff', '-m', 'by hand', 'mine'], check=True)\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"  # the check gives no verdict
    )
    cfg = Config(merge=MergeCfg(worktree=checkout, checks=(f"{sys.executable} {script}",)))
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg, PHASE)
    assert "commits this run did not make" in str(e.value)
    assert (checkout / "mine.txt").exists() and core.phase_status(con, PHASE) == "APPROVED"


# ── commands started from another thread: the MCP server and the panel ───────────────────────


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_server_that_is_ended_takes_its_gate_with_it(con, repo, tmp_path, signum):
    beat, check = beating(tmp_path)
    phase(con, "a", touches=["a.txt"])
    con.execute("UPDATE phases SET checks=?", (f'["{check}"]',))
    wt = core.start_phase(con, repo, "g1", "a")["worktree"]
    commit_file(Path(wt), "a.txt")
    client = tmp_path / "client.py"
    client.write_text(
        "import asyncio, os, sys\n"
        "from mcp import ClientSession, StdioServerParameters\n"
        "from mcp.client.stdio import stdio_client\n"
        "async def main():\n"
        " server = StdioServerParameters(command=sys.executable, args=['-m', 'bifrost.server'],"
        " env=dict(os.environ))\n"
        " async with stdio_client(server) as (r, w), ClientSession(r, w) as s:\n"
        "  await s.initialize()\n"
        f"  await s.call_tool('request_review', dict(summary='s', tests='t', cwd={wt!r}))\n"
        "asyncio.run(main())\n"
    )
    env = {**ENV, "BIFROST_REPO": str(repo), "BIFROST_AGENT": "g1",
           "BIFROST_DB": str(tmp_path / "estado" / "state.db")}  # fmt: skip
    p = subprocess.Popen([sys.executable, str(client)], env=env, stderr=subprocess.DEVNULL)
    try:
        wait_for(beat)
        # the server is the session with a pid; the row of `g1` above has none
        pid = con.execute("SELECT pid FROM agents WHERE ended_at IS NULL").fetchone()["pid"]
        os.kill(pid, signum)
        end = time.monotonic() + 10
        while Path(f"/proc/{pid}/stat").exists() and time.monotonic() < end:
            if core._proc_stat(pid) is None or core._proc_stat(pid)[0] == "Z":  # type: ignore[index]
                break
            time.sleep(0.05)
        assert stopped(beat)
    finally:
        p.kill()
        p.wait()


def test_a_merge_in_a_thread_is_undone_before_the_process_ends(built, repo, tmp_path):
    con, db, _, checkout, _ = built
    beat, check = beating(tmp_path)
    before = git(checkout, "rev-parse", "HEAD")
    slow = (
        "import time\nreal = merge._undo\ndef undo(*a):\n"
        " time.sleep(1)\n real(*a)\nmerge._undo = undo"
    )
    _, _, code = merging(repo, db, checkout, check, slow)
    threaded = (
        "import threading\nfrom bifrost import merge, signals\n"
        "signals.stop_commands_first(merge.wait_idle)\n"
        f"t = threading.Thread(target=exec, args=({code!r}, {{}}))\nt.start()\nt.join()\n"
    )
    p = subprocess.Popen([sys.executable, "-c", threaded], env=ENV, stderr=subprocess.DEVNULL)
    wait_for(beat)
    p.send_signal(signal.SIGHUP)
    assert p.wait(20) == -signal.SIGHUP
    assert stopped(beat) and git(checkout, "rev-parse", "HEAD") == before
    assert core.phase_status(con, PHASE) == "APPROVED"


# ── what a check's end says, and what its output may do ──────────────────────────────────────


@pytest.mark.parametrize(
    ("signame", "code"), [("KILL", "MERGE_CHECK_ERROR"), ("SEGV", "MERGE_CHECK_FAILED")]
)
def test_only_a_check_killed_from_outside_blames_nobody(built, repo, signame, code):
    con, _, _, checkout, _ = built
    check = f"sh -c '[ ! -e a.txt ] || kill -{signame} $$'"
    cfg = Config(merge=MergeCfg(worktree=checkout, checks=(check,)))
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg, PHASE)
    assert e.value.code == code
    blamed = core.phase_status(con, PHASE) == "CHANGES_REQUESTED"
    assert blamed == (signame == "SEGV")


def test_a_gate_killed_from_outside_is_an_error_of_the_gate(con, repo):
    phase(con, "a", touches=["a.txt"])
    con.execute("UPDATE phases SET checks=?", ("""["sh -c 'kill -9 $$'"]""",))
    wt = Path(core.start_phase(con, repo, "g1", "a")["worktree"])
    commit_file(wt, "a.txt")
    with pytest.raises(BifrostError) as e:
        core.request_review(con, wt, "g1", "s", "t")
    assert e.value.code == "REVIEW_GATE_ERROR"


def test_the_output_of_a_command_holds_nothing_a_terminal_obeys(tmp_path):
    printed = "\\033[31mred\\033[0m \\033]52;c;aGk=\\007clip\\a\\ttab\\r\\nacentuação\\rnext\\n"
    r = procs.run(["printf", printed], cwd=tmp_path, timeout=10)
    assert r.output == "red clip\ttab\nacentuação\nnext\n"


def test_a_closed_terminal_does_not_stop_the_log(monkeypatch, tmp_path):
    class Gone:
        def write(self, _text: str) -> None:
            raise OSError(5, "Input/output error")

    monkeypatch.setenv("BIFROST_QUIET", "0")
    monkeypatch.setenv("BIFROST_LOG_FILE", str(tmp_path / "log"))
    monkeypatch.setattr(sys, "stderr", Gone())
    log("still written")
    assert "still written" in (tmp_path / "log").read_text()


def test_wait_idle_returns_at_once_without_a_merge():
    started = time.monotonic()
    merge.wait_idle()
    assert time.monotonic() - started < 1
