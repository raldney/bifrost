"""`bifrost run` with a fake client: what it starts, what it stops and what it leaves alive."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from bifrost import cli, core, factory_run
from bifrost.config import Config
from bifrost.factory_config import Factory, Role
from tests.conftest import phase

ROOT = Path(__file__).resolve().parent.parent

FAKE = r"""
import asyncio, os, signal, subprocess, sys, time
from pathlib import Path
from bifrost import core

mode, out = sys.argv[1], Path(sys.argv[2])
env = os.environ
agent, only = env["BIFROST_AGENT"], env["BIFROST_ONLY_PHASE"]
with (out / "started").open("a") as f:
    f.write(f"{agent} {env['BIFROST_ROLE']} {env['BIFROST_FAMILY']} {env['BIFROST_REVIEW']!r}\n")
with (out / "cwd").open("a") as f:
    f.write(os.getcwd() + "\n")

def register(name=agent):
    con = core.open_db(env["BIFROST_DB"])
    session = core.agent_connect(
        con, name, pid=os.getpid(), family=env["BIFROST_FAMILY"],
        run_token=env["BIFROST_RUN_TOKEN"])
    return con, session

def child():
    code = ("import signal, time, os, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)")
    subprocess.Popen([sys.executable, "-c", code, str(out / "child")])
    while not (out / "child").exists():
        time.sleep(0.02)

def detach():
    code = ("import os, sys, time; from bifrost import core;"
            "c = core.open_db(os.environ['BIFROST_DB']);"
            "core.agent_connect(c, os.environ['BIFROST_AGENT'], pid=os.getpid(),"
            " run_token=os.environ['BIFROST_RUN_TOKEN']);"
            "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)")
    subprocess.Popen([sys.executable, "-c", code, str(out / "child")], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not (out / "child").exists():
        time.sleep(0.02)

async def other_phase():
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    server = Path(core.__file__).parent.parent / "bin" / "bifrost-server"
    params = StdioServerParameters(command=str(server), args=[], env=dict(env))
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        found = await s.call_tool("start_phase", {"phase_id": "b"})
        print(found.content[0].text, flush=True)

def work(con, session):
    repo = Path(env["BIFROST_REPO"])
    if env["BIFROST_ROLE"] == "rev":
        review = int(env["BIFROST_REVIEW"])
        core.claim_review(con, agent, review, session=session)
        core.submit_review(con, repo, agent, review, "approved", fetch=False)
        return
    got = core.start_phase(con, repo, agent, only, session=session, fetch=False)
    tree = Path(got["worktree"])
    (tree / f"{only}.txt").write_text("done")
    for args in (["add", "-A"], ["commit", "-qm", only]):
        subprocess.run(["git", "-C", str(tree), *args], check=True)
    core.request_review(con, tree, agent, "s", "t", session=session)

if mode == "work":
    work(*register())
elif mode == "noisy_work":
    print("HTTP 429 rate limit")
    work(*register())
elif mode == "start_only":
    con, session = register()
    core.start_phase(con, Path(env["BIFROST_REPO"]), agent, only, session=session, fetch=False)
elif mode == "crash":
    sys.exit(2)
elif mode == "detached_server":
    detach()
elif mode == "hup_parent":
    con, session = register()
    os.kill(os.getppid(), signal.SIGHUP)
    time.sleep(0.3)
    work(con, session)
elif mode == "unregistered_other":  # an ordinary session: no token reached it, so no limit
    con = core.open_db(env["BIFROST_DB"])
    session = core.agent_connect(con, "claude-9", pid=os.getpid())
    core.start_phase(
        con, Path(env["BIFROST_REPO"]), "claude-9", "b", session=session, fetch=False)
elif mode == "claim_and_detach":
    con, session = register()
    core.claim_review(con, agent, int(env["BIFROST_REVIEW"]), session=session)
    detach()
elif mode == "noop":
    register()
elif mode == "silent_exit":
    pass
elif mode == "hang":
    register(); child(); time.sleep(60)
elif mode == "leave_child":
    register(); child()
elif mode == "unregistered_hang":
    child(); time.sleep(60)
elif mode == "wrong_id":
    register("claude-9"); child(); time.sleep(60)
elif mode == "wrong_id_quick":
    register("claude-9")
elif mode == "other_phase":
    asyncio.run(other_phase())
elif mode == "client_error":
    register(); print("HTTP 429 rate limit"); sys.exit(1)
elif mode == "exit_75":
    register(); sys.exit(75)
elif mode == "claim_and_die":
    con, session = register()
    core.claim_review(con, agent, int(env["BIFROST_REVIEW"]), session=session)
elif mode == "claim_and_hang":
    con, session = register()
    core.claim_review(con, agent, int(env["BIFROST_REVIEW"]), session=session)
    (out / "claimed").write_text("x"); child(); time.sleep(60)
"""


@pytest.fixture(autouse=True)
def fake_env(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    for name in ("BIFROST_RUN_TOKEN", "BIFROST_ONLY_PHASE", "BIFROST_ROLE", "BIFROST_AGENT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    directory = tmp_path / "out"
    directory.mkdir()
    (directory / "fake.py").write_text(FAKE)
    yield directory
    with contextlib.suppress(OSError, ValueError):  # never leave a grandchild behind a failed test
        os.kill(int((directory / "child").read_text()), signal.SIGKILL)


def factory(out: Path, impl: str = "work", rev: str = "work", **limits: Any) -> Factory:
    def role(mode: str, family: str) -> Role:
        return Role((sys.executable, str(out / "fake.py"), mode, str(out)), family)

    values: dict[str, Any] = {
        "timeout_s": 30, "max_attempts": 3, "max_runs": 6, "log_keep": 50,
        "client_error_patterns": ("429",), "client_error_exit_codes": (75,),
    } | limits  # fmt: skip
    return Factory(role(impl, "claude"), role(impl, "claude"), role(rev, "codex"), **values)


def run(con, repo, settings: Factory, **kw: Any) -> factory_run.Report:
    kw.setdefault("start_deadline_s", 20.0)
    kw.setdefault("grace_s", 0.3)
    return factory_run.run(con, repo, settings, config=Config(), **kw)


def alive(out: Path) -> bool:
    """Is the grandchild that ignores SIGTERM still running?"""
    pid = int((out / "child").read_text())
    for _ in range(50):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return False
        if state in "ZX":
            return False
        time.sleep(0.02)
    return True


def started(out: Path) -> list[str]:
    file = out / "started"
    return file.read_text().splitlines() if file.exists() else []


def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "estado" / "factory"


def test_a_phase_goes_from_open_to_approved_without_a_person(con, repo, out):
    phase(con, "a")

    report = run(con, repo, factory(out))

    assert core.phase_status(con, "a") == "APPROVED"
    assert [(d.command, d.outcome) for d in report.runs] == [("impl", "ok"), ("rev", "ok")]
    assert report.stopped == "nothing left to run"
    assert started(out) == [
        "factory-a-impl impl claude ''",
        "factory-a-rev rev codex '1'",
    ]


@pytest.mark.parametrize("mode", ["noop"])
def test_a_client_that_does_nothing_is_parked_after_the_same_failure_twice(con, repo, out, mode):
    phase(con, "a")

    report = run(con, repo, factory(out, impl=mode))

    assert [d.outcome for d in report.runs] == ["failed", "failed"]
    assert report.parked == ["a"] and core.phase_status(con, "a") == "OPEN"
    assert len(started(out)) == 2
    assert run(con, repo, factory(out, impl=mode)).runs == []


def test_reset_lets_a_parked_phase_run_again(con, repo, out):
    phase(con, "a")
    run(con, repo, factory(out, impl="noop", max_attempts=1))

    assert factory_run.reset(con, "a") is True
    assert factory_run.reset(con, "a") is False

    assert [d.outcome for d in run(con, repo, factory(out)).runs] == ["ok", "ok"]


def test_a_hung_client_is_killed_with_its_children(con, repo, out):
    phase(con, "a")

    report = run(con, repo, factory(out, impl="hang", timeout_s=8, max_runs=1))

    assert [(d.ended, d.outcome) for d in report.runs] == [("timed_out", "failed")]
    assert not alive(out) and core.phase_status(con, "a") == "OPEN"


def test_a_child_left_by_a_client_that_ended_is_killed(con, repo, out):
    phase(con, "a")

    run(con, repo, factory(out, impl="leave_child", max_runs=1))

    assert not alive(out)


@pytest.mark.parametrize(
    ("mode", "why"),
    [("unregistered_hang", "no session registered"), ("wrong_id", "claude-9")],
)
def test_a_client_outside_the_boundary_is_killed_and_stops_the_runner(con, repo, out, mode, why):
    phase(con, "a")

    begun = time.monotonic()

    report = run(con, repo, factory(out, impl=mode), start_deadline_s=8.0)

    assert time.monotonic() - begun < 25  # long before `timeout_s`
    assert [d.outcome for d in report.runs] == ["client_failure"]
    assert why in report.stopped and not alive(out)
    assert report.parked == [] and factory_run.parked(con) == set()


def test_a_wrong_id_that_ends_at_once_still_stops_the_runner(con, repo, out, monkeypatch):
    monkeypatch.setattr(factory_run, "TICK_S", 60.0)  # only the judgement can see it
    phase(con, "a")

    report = run(con, repo, factory(out, impl="wrong_id_quick"))

    assert [d.outcome for d in report.runs] == ["client_failure"] and "claude-9" in report.stopped


@pytest.mark.parametrize("mode", ["client_error", "exit_75", "silent_exit", "crash"])
def test_a_client_failure_stops_the_runner_and_is_not_counted(con, repo, out, mode):
    phase(con, "a")

    report = run(con, repo, factory(out, impl=mode))

    assert [d.outcome for d in report.runs] == ["client_failure"]
    assert factory_run.parked(con) == set() and len(started(out)) == 1
    assert factory_run.reset(con, "a") is False  # nothing was counted


def test_a_pattern_in_the_log_of_a_run_that_worked_is_not_a_failure(con, repo, out):
    phase(con, "a")

    report = run(con, repo, factory(out, impl="noisy_work"))

    assert report.runs[0].outcome == "ok" and core.phase_status(con, "a") == "APPROVED"


def test_a_missing_program_is_a_client_failure(con, repo, out):
    phase(con, "a")
    broken = replace(factory(out), impl=Role(("bifrost-no-such-client",), "x"))

    report = run(con, repo, broken)

    assert [d.outcome for d in report.runs] == ["client_failure"] and "not found" in report.stopped


def test_another_phase_is_refused_by_the_server(con, repo, out):
    phase(con, "a")
    phase(con, "b", priority=3)

    report = run(con, repo, factory(out, impl="other_phase", max_runs=1))

    assert "RUN_PHASE_MISMATCH" in Path(report.runs[0].log).read_text()
    assert core.phase_status(con, "b") == "OPEN" and report.runs[0].outcome == "failed"


def test_a_reviewer_that_dies_has_only_its_own_review_put_back(con, repo, out):
    phase(con, "a")
    run(con, repo, factory(out, max_runs=1))
    phase(con, "z")
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, status, claimed_by, claim_until, created_at)"
        " VALUES ('z', 'claude-1', 'x', 's', 't', '[]', 1, 'CLAIMED', 'codex-1', ?, 0)",
        (time.time() + 3600,),
    )

    run(con, repo, factory(out, rev="claim_and_die", max_runs=1))

    rows = con.execute("SELECT status, claimed_by FROM reviews ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("PENDING", None), ("CLAIMED", "codex-1")]


def test_the_stop_file_kills_the_run_and_is_not_counted(con, repo, out, tmp_path):
    phase(con, "a")
    stop = state_dir(tmp_path) / "stop"

    def ask_to_stop() -> None:
        while not (out / "child").exists():
            time.sleep(0.05)
        stop.write_text("")

    threading.Thread(target=ask_to_stop, daemon=True).start()

    report = run(con, repo, factory(out, impl="hang"))

    assert report.stopped == "stop file" and [d.outcome for d in report.runs] == ["stopped"]
    assert not alive(out) and not stop.exists() and factory_run.parked(con) == set()


def test_a_stop_file_left_behind_refuses_to_start(con, repo, out, tmp_path):
    phase(con, "a")
    state_dir(tmp_path).mkdir(parents=True)
    (state_dir(tmp_path) / "stop").write_text("")

    with pytest.raises(core.BifrostError, match="stop") as e:
        run(con, repo, factory(out))

    assert e.value.code == "RUN_STOPPED" and started(out) == []


def test_only_one_runner_per_repository(con, repo, out):
    phase(con, "a")
    held = factory_run.locked(factory_run.state_dir(con))
    with held, pytest.raises(core.BifrostError) as e:
        run(con, repo, factory(out))

    assert e.value.code == "RUN_ALREADY_ACTIVE" and started(out) == []


def test_a_runner_cannot_be_started_from_inside_a_run(con, repo, out, monkeypatch):
    phase(con, "a")
    monkeypatch.setenv("BIFROST_RUN_TOKEN", "x")

    with pytest.raises(core.BifrostError) as e:
        run(con, repo, factory(out))

    assert e.value.code == "RUN_NESTED" and started(out) == []


def test_logs_are_private_and_pruned_and_never_name_the_token(con, repo, out, tmp_path):
    phase(con, "a")

    run(con, repo, factory(out, impl="noop", log_keep=1))

    (log,) = (state_dir(tmp_path) / "logs").iterdir()
    token = con.execute("SELECT run_token FROM agents WHERE run_token IS NOT NULL").fetchone()[0]
    assert log.stat().st_mode & 0o077 == 0 and token not in log.name + log.read_text()


def test_dry_run_starts_and_writes_nothing(con, repo, out, tmp_path):
    phase(con, "a")
    before = list(con.iterdump())

    found = factory_run.dry_run(con, repo, factory(out), config=Config())

    assert [r["phase"] for r in found["would_run"]] == ["a"] and found["parked"] == []
    assert started(out) == [] and list(con.iterdump()) == before
    assert not state_dir(tmp_path).exists()


def at_a_terminal(command: list[str], env: dict[str, str], cwd: Path) -> subprocess.Popen[str]:
    main, side = os.openpty()
    try:
        return subprocess.Popen(
            command, env=env, cwd=cwd, stdin=side, stdout=side, stderr=subprocess.PIPE, text=True
        )
    finally:
        os.close(side)
        TERMINALS.append(main)  # closed after the test: closing it now would hang up the runner


TERMINALS: list[int] = []


@pytest.fixture(autouse=True)
def terminals():
    yield
    while TERMINALS:
        os.close(TERMINALS.pop())


@pytest.fixture
def owner_at_terminal(monkeypatch):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)


def user_config(out: Path, repo: Path, mode: str) -> Path:
    command = json.dumps([sys.executable, str(out / "fake.py"), mode, str(out)])
    roles = "".join(
        f'[factory."{repo}".{r}]\ncommand = {command}\nfamily = "{r}"\n'
        for r in ("impl", "fix", "rev")
    )
    path = out / "user.toml"
    path.write_text(f'[factory."{repo}"]\ntimeout_s = 30\nclient_error_patterns = ["429"]\n{roles}')
    return path


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT])
def test_a_signal_to_the_runner_leaves_no_process(con, repo, out, tmp_path, signum):
    phase(con, "a")
    run(con, repo, factory(out, max_runs=1))  # a review is waiting
    env = os.environ | {"BIFROST_USER_CONFIG": str(user_config(out, repo, "claim_and_hang"))}
    command = [sys.executable, "-m", "bifrost.cli", "--repo", str(repo)]
    command += ["--db", str(tmp_path / "estado" / "state.db"), "run"]
    runner = at_a_terminal(command, env, repo)
    end = time.monotonic() + 30
    while not (out / "child").exists() and time.monotonic() < end:
        time.sleep(0.05)

    runner.send_signal(signum)
    _, errors = runner.communicate(timeout=30)

    assert runner.returncode == 1 and "interrupted" in errors
    assert not alive(out)
    assert con.execute("SELECT status FROM reviews").fetchone()[0] == "PENDING"


def test_the_command_says_when_the_runner_is_off(repo, tmp_path, capsys, owner_at_terminal):
    args = ["--repo", str(repo), "--db", str(tmp_path / "s.db"), "run"]

    assert cli.main(args) == 1

    assert "[factory." in capsys.readouterr().err


def test_the_command_dry_runs_and_resets(
    con, repo, out, tmp_path, monkeypatch, capsys, owner_at_terminal
):
    phase(con, "a")
    monkeypatch.setenv("BIFROST_USER_CONFIG", str(user_config(out, repo, "noop")))
    args = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db"), "run"]

    assert cli.main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["would_run"][0]["phase"] == "a"
    assert cli.main([*args, "--reset", "a"]) == 0
    assert json.loads(capsys.readouterr().out) == {"phase": "a", "reset": False}
    assert started(out) == []


def test_the_command_exits_with_an_error_on_a_client_failure(
    con, repo, out, tmp_path, monkeypatch, capsys, owner_at_terminal
):
    phase(con, "a")
    monkeypatch.setenv("BIFROST_USER_CONFIG", str(user_config(out, repo, "client_error")))
    monkeypatch.setattr(factory_run, "GRACE_S", 0.3)
    args = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db"), "run"]

    assert cli.main(args) == 1

    assert "client failure" in capsys.readouterr().err


def test_failures_that_differ_are_parked_at_max_attempts(con, repo, out):
    phase(con, "a")

    report = run(con, repo, factory(out, impl="start_only"))

    assert [d.outcome for d in report.runs] == ["failed"] * 3 and report.parked == ["a"]


def test_a_run_that_works_forgets_the_earlier_failures(con, repo, out):
    phase(con, "a")
    run(con, repo, factory(out, impl="noop", max_runs=1))

    run(con, repo, factory(out, max_runs=1))

    assert factory_run.reset(con, "a") is False


def test_a_client_that_dies_before_registering_is_a_client_failure(con, repo, out):
    phase(con, "a")

    report = run(con, repo, factory(out, impl="crash"))

    assert [d.outcome for d in report.runs] == ["client_failure"]
    assert "without registering" in report.stopped


def test_a_server_started_outside_the_group_does_not_outlive_the_run(con, repo, out, monkeypatch):
    phase(con, "a")
    monkeypatch.setattr(factory_run, "LEFTOVER_S", 0.3)

    run(con, repo, factory(out, impl="detached_server", max_runs=1))

    assert not alive(out)


def test_every_client_starts_in_the_repository_root(con, repo, out):
    phase(con, "a")

    run(con, repo, factory(out))  # the reviewer is offered the phase's worktree

    assert set((out / "cwd").read_text().splitlines()) == {str(repo)}


def test_a_signal_during_the_clean_up_waits_for_it(con, repo, out, tmp_path):
    phase(con, "a")
    run(con, repo, factory(out, max_runs=1))  # a review is waiting
    env = os.environ | {"BIFROST_USER_CONFIG": str(user_config(out, repo, "claim_and_detach"))}
    command = [sys.executable, "-m", "bifrost.cli", "--repo", str(repo)]
    command += ["--db", str(tmp_path / "estado" / "state.db"), "run"]
    runner = at_a_terminal(command, env, repo)
    end = time.monotonic() + 30
    while not (out / "child").exists() and time.monotonic() < end:
        time.sleep(0.05)
    time.sleep(0.8)  # the client is gone; the runner waits for the server outside its group

    runner.send_signal(signal.SIGTERM)
    _, errors = runner.communicate(timeout=30)

    assert runner.returncode == 1 and "interrupted" in errors
    assert not alive(out)
    assert con.execute("SELECT status FROM reviews").fetchone()[0] == "PENDING"


def test_a_signal_already_ignored_stays_ignored(con, repo, out):
    """As under `nohup`."""
    phase(con, "a")
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        report = run(con, repo, factory(out, impl="hup_parent", max_runs=1))
    except KeyboardInterrupt:
        pytest.fail("the ignored SIGHUP interrupted the runner")
    finally:
        signal.signal(signal.SIGHUP, previous)

    assert [d.outcome for d in report.runs] == ["ok"]


def test_an_unregistered_client_stops_the_runner_at_once(con, repo, out):
    """Without the token there was no phase limit: it acted on another phase and exited 0."""
    for name in ("a", "b", "c"):
        phase(con, name)

    report = run(con, repo, factory(out, impl="unregistered_other"))

    assert [d.outcome for d in report.runs] == ["client_failure"] and len(started(out)) == 1
    assert factory_run.parked(con) == set()


@pytest.mark.parametrize("extra", [[], ["--reset", "a"]], ids=["run", "reset"])
def test_only_the_owner_at_a_terminal_starts_or_resets(
    con, repo, out, tmp_path, monkeypatch, capsys, extra
):
    phase(con, "a")
    run(con, repo, factory(out, impl="noop", max_attempts=1))
    begun = len(started(out))
    monkeypatch.setenv("BIFROST_USER_CONFIG", str(user_config(out, repo, "work")))
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    args = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db"), "run", *extra]

    assert cli.main(args) == 1

    assert "[RUN_NEEDS_OWNER]" in capsys.readouterr().err
    assert len(started(out)) == begun and factory_run.parked(con) == {"a"}


def test_dry_run_needs_no_terminal(con, repo, out, tmp_path, monkeypatch, capsys):
    phase(con, "a")
    monkeypatch.setenv("BIFROST_USER_CONFIG", str(user_config(out, repo, "noop")))
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: False)
    args = ["--repo", str(repo), "--db", str(tmp_path / "estado" / "state.db")]

    assert cli.main([*args, "run", "--dry-run"]) == 0
