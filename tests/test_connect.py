"""`bifrost connect|disconnect|doctor`: each client's commands, without touching the real config."""

import json
import os
import stat
from pathlib import Path

import pytest

from bifrost import cli, connect, core
from tests.conftest import phase

REPO = Path("/projetos/alvo")
LANC = Path("/opt/bifrost/bin/bifrost-server")
TODOS = lambda c: f"/usr/bin/{c}"  # noqa: E731 - fake `which`: all installed


class Falso:
    """Fake executor: records the commands and answers by prefix."""

    def __init__(self, replies: dict[str, tuple[int, str]] | None = None):
        self.calls: list[tuple[list[str], Path | None]] = []
        self.replies = replies or {}

    def __call__(self, cmd, cwd=None):
        self.calls.append((list(cmd), cwd))
        for prefix, resp in self.replies.items():
            if " ".join(cmd).startswith(prefix):
                return resp
        return 0, ""

    def commands(self) -> list[str]:
        return [" ".join(c) for c, _ in self.calls]


def test_detects_only_clients_installed():
    assert connect.detect(lambda c: "/x" if c in ("agy", "codex") else None) == ["agy", "codex"]


def test_add_commands_for_each_client():
    env = ["BIFROST_REPO=/projetos/alvo", "BIFROST_AGENT=A"]
    add = lambda c: connect.add_command(c, REPO, "A", LANC)  # noqa: E731
    claude = add("claude")
    assert claude[:4] == ["claude", "mcp", "add", "bifrost"] and claude[-2:] == ["--", str(LANC)]
    assert all(f"-e {e}" in " ".join(claude) for e in env)
    agy = add("agy")  # flags come BEFORE the name, an agy requirement
    assert agy.index("bifrost") > max(i for i, x in enumerate(agy) if x == "-e")
    assert agy[-2:] == ["bifrost", str(LANC)]
    gem = add("gemini")
    assert gem[:5] == ["gemini", "mcp", "add", "bifrost", str(LANC)] and "user" in gem
    cod = add("codex")
    assert cod[:3] == ["codex", "mcp", "add"] and "--env" in cod and cod[-2:] == ["--", str(LANC)]
    assert "BIFROST_CLIENT=agy" in agy and "BIFROST_CLIENT=claude-code" in claude


def test_dry_run_does_not_execute_and_uses_each_client_default_agent():
    ex = Falso()
    r = connect.connect(REPO, ["claude", "agy"], runner=ex, lookup=TODOS, simulate=True,
                          launcher=LANC)  # fmt: skip
    assert ex.calls == []
    assert [(x.client, x.action, x.detail) for x in r] == [
        ("claude", "simulated", "agent claude-1"),
        ("agy", "simulated", "agent gemini-1"),
    ]


def test_connect_removes_old_registration_before_adding():
    ex = Falso({"claude mcp get": (1, "")})
    r = connect.connect(REPO, ["claude"], runner=ex, lookup=TODOS, launcher=LANC)
    assert [x.action for x in r] == ["connected"]
    cmds = ex.commands()
    assert cmds[0].startswith("claude mcp get") and cmds[1] == "claude mcp remove bifrost -s local"
    assert cmds[2].startswith("claude mcp add bifrost")
    assert ex.calls[2][1] == REPO  # Claude's local scope belongs to the project


def test_already_connected_is_not_touched_without_force():
    show = f"Command: {LANC}\n BIFROST_REPO={REPO}\n BIFROST_AGENT=claude-1"
    ex = Falso({"claude mcp get": (0, show)})
    r = connect.connect(REPO, ["claude"], runner=ex, lookup=TODOS, launcher=LANC)
    assert [x.action for x in r] == ["already_connected"] and len(ex.calls) == 1
    ex2 = Falso({"claude mcp get": (0, show)})
    r2 = connect.connect(REPO, ["claude"], runner=ex2, lookup=TODOS, launcher=LANC,
                           force=True)  # fmt: skip
    assert [x.action for x in r2] == ["connected"] and len(ex2.calls) == 2  # remove + add


def test_registration_with_other_agent_is_redone():
    show = f"Command: {LANC}\n BIFROST_REPO={REPO}\n BIFROST_AGENT=outro"
    ex = Falso({"claude mcp get": (0, show)})
    r = connect.connect(REPO, ["claude"], runner=ex, lookup=TODOS, launcher=LANC)
    assert [x.action for x in r] == ["connected"]


def test_client_failure_is_reported_and_warns_old_registration_remains():
    ex = Falso({"gemini mcp add": (1, "erro de rede")})
    r = connect.connect(REPO, ["gemini"], runner=ex, lookup=TODOS, launcher=LANC)
    assert r[0].action == "failed" and "erro de rede" in r[0].detail
    assert "previous registration was removed" in r[0].detail


def test_missing_client_is_skipped_without_executing_anything():
    ex = Falso()
    r = connect.connect(REPO, ["codex"], runner=ex, lookup=lambda _c: None)
    assert [x.action for x in r] == ["missing"] and ex.calls == []


def test_agent_option_applies_only_with_one_client():
    with pytest.raises(ValueError, match="single --client"):
        connect.connect(REPO, ["claude", "agy"], agent="x", runner=Falso(), lookup=TODOS)


def test_disconnect():
    ex = Falso({"agy mcp remove": (1, "não existe")})
    r = connect.disconnect(REPO, ["claude", "agy"], runner=ex, lookup=TODOS)
    assert [(x.client, x.action) for x in r] == [("claude", "removed"), ("agy", "not_registered")]


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def installed(*names: str):
    return lambda c: f"/bin/{c}" if c in names else None


def launcher_executable(tmp_path: Path) -> Path:
    file_path = tmp_path / "bifrost-server"
    file_path.write_text("#!/bin/sh\n")
    file_path.chmod(file_path.stat().st_mode | stat.S_IXUSR)
    return file_path


def test_doctor_all_ok(con, tmp_path):
    phase(con, "a")
    ex = Falso(
        {
            "git -C": (0, "git@x:y/z.git"),
            "claude mcp get": (0, "ok"),
            "agy mcp list": (0, "bifrost stdio enabled"),
        }
    )
    v = connect.diagnose(REPO, db_path=tmp_path / "estado" / "state.db",
                              launcher=launcher_executable(tmp_path), runner=ex,
                              lookup=installed("uv", "claude", "agy"))  # fmt: skip
    assert [x.name for x in v] == ["launcher", "uv", "target repository", "phase database",
                                   "open reviews",
                                   "claude: registration", "agy: registration"]  # fmt: skip
    assert all(x.ok for x in v), [x for x in v if not x.ok]


def test_doctor_points_each_failure_with_hint(tmp_path):
    ex = Falso({"git -C": (128, ""), "agy mcp list": (0, "No MCP servers configured.")})
    v = {x.name: x for x in connect.diagnose(
        REPO, db_path=tmp_path / "nao-existe.db", launcher=tmp_path / "faltando", runner=ex,
        lookup=lambda c: "/bin/agy" if c == "agy" else None)}  # fmt: skip
    assert not any(x.ok for x in v.values())
    assert "chmod +x" in v["launcher"].hint and "uv" in v["uv"].hint
    assert "origin" in v["target repository"].hint and "bifrost seed" in v["phase database"].hint
    assert v["agy: registration"].hint == "bifrost connect --client agy"


def test_doctor_detects_registration_disabled_by_untrusted_folder(tmp_path):
    ex = Falso({"git -C": (0, "x"), "gemini mcp list": (0, "○ bifrost: /x (stdio) - Disabled")})
    v = connect.diagnose(
        REPO, db_path=tmp_path / "s.db", launcher=launcher_executable(tmp_path),
        runner=ex, lookup=installed("gemini"),
    )  # fmt: skip
    gem = next(x for x in v if x.name == "gemini: registration")
    assert not gem.ok and "DISABLED" in gem.detail and "trust the folder" in gem.hint


def test_probe_starts_the_real_server(repo, tmp_path):
    db = tmp_path / "s.db"
    core.open_db(db).close()
    v = connect.probe_server(repo, db=db)
    assert v.ok and "14 tools" in v.detail


def test_probe_reports_server_failure(repo, tmp_path):
    bad = tmp_path / "quebrado"
    bad.write_text("#!/bin/sh\nexit 3\n")
    bad.chmod(0o755)
    v = connect.probe_server(repo, db=tmp_path / "s.db", launcher=bad)
    assert not v.ok and "uv sync --extra server" in v.hint


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


def test_cli_connect_dry_run_uses_repo_of_current_directory(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    monkeypatch.setattr(connect.shutil, "which", lambda c: f"/bin/{c}" if c == "agy" else None)
    assert cli.main(["connect", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "agy" in output and f"BIFROST_REPO={repo}" in output and "gemini-1" in output


def test_cli_connect_without_clients_fails_with_message(repo, monkeypatch, capsys):
    monkeypatch.setattr(connect.shutil, "which", lambda _c: None)
    assert cli.main(["--repo", str(repo), "connect"]) == 1
    assert "no MCP client" in capsys.readouterr().err


def test_cli_connect_agent_with_several_clients_is_refused(repo, monkeypatch, capsys):
    monkeypatch.setattr(connect.shutil, "which", lambda c: f"/bin/{c}")
    assert cli.main(["--repo", str(repo), "connect", "--agent", "x"]) == 1
    assert "single --client" in capsys.readouterr().err


def test_cli_outside_git_repo_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    assert cli.main(["doctor"]) == 1
    assert "could not find the repository" in capsys.readouterr().err
    assert cli.main(["status"]) == 1  # the other commands follow the same pattern
    assert "could not find the repository" in capsys.readouterr().err


def test_commands_find_repo_from_current_directory_and_worktree(
    con, repo, tmp_path, monkeypatch, capsys
):
    """The agent runs `bifrost wait` from the phase's worktree, without --repo or BIFROST_REPO."""
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=1_000_000.0)
    monkeypatch.chdir(repo / ".claude/worktrees/feat-t-a")
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    assert cli.main(["wait", "--reviews", "--timeout", "0.2", "--interval", "0.05"]) == 2
    assert "timed out" in capsys.readouterr().err  # reached the right repository's db


def test_repo_root_resolves_main_checkout_from_worktree(con, repo):
    phase(con, "a")
    core.start_phase(con, repo, "g1", "a", now=1_000_000.0)
    wt = repo / ".claude/worktrees/feat-t-a"
    assert connect.repo_root(wt) == repo.resolve() and os.access(repo, os.R_OK)


# ── opencode: no `mcp add`; the registration is the mcp.bifrost key ─────────────────


def test_opencode_writes_entry_and_keeps_the_rest(tmp_path, monkeypatch):
    file_path = tmp_path / "oc.json"
    file_path.write_text(
        '{"autoupdate": false, "mcp": {"outro": {"type": "local", "command": ["x"]}}}'
    )
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(file_path))
    r = connect.connect(tmp_path, ["opencode"], lookup=lambda c: f"/bin/{c}")
    assert r[0].action == "connected"
    parsed = json.loads(file_path.read_text())
    assert parsed["autoupdate"] is False and "outro" in parsed["mcp"]
    e = parsed["mcp"]["bifrost"]
    assert e["type"] == "local" and e["command"] == [str(connect.LAUNCHER)]
    assert e["environment"]["BIFROST_REPO"] == str(tmp_path)
    assert e["environment"]["BIFROST_AGENT"] == "opencode-1"
    assert (tmp_path / "oc.json.bifrost.bak").exists()


def test_opencode_is_idempotent_and_force_rewrites(tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(tmp_path / "oc.json"))
    find = lambda c: f"/bin/{c}"  # noqa: E731
    assert connect.connect(tmp_path, ["opencode"], lookup=find)[0].action == "connected"
    assert connect.connect(tmp_path, ["opencode"], lookup=find)[0].action == "already_connected"
    assert connect.connect(tmp_path, ["opencode"], lookup=find, force=True)[0].action == "connected"


def test_opencode_with_comments_is_not_rewritten(tmp_path, monkeypatch):
    file_path = tmp_path / "oc.json"
    file_path.write_text('{\n  // meu comentário\n  "mcp": {}\n}\n')
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(file_path))
    r = connect.connect(tmp_path, ["opencode"], lookup=lambda c: f"/bin/{c}")
    assert r[0].action == "failed" and "register it by hand" in r[0].detail
    assert "// meu comentário" in file_path.read_text()


def test_opencode_simulated_does_not_write(tmp_path, monkeypatch):
    file_path = tmp_path / "oc.json"
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(file_path))
    r = connect.connect(tmp_path, ["opencode"], lookup=lambda c: f"/bin/{c}", simulate=True)
    assert r[0].action == "simulated" and not file_path.exists()


def test_opencode_disconnect_and_diagnostic(tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(tmp_path / "oc.json"))
    find = lambda c: f"/bin/{c}"  # noqa: E731
    connect.connect(tmp_path, ["opencode"], lookup=find)
    assert connect._registered("opencode", tmp_path, None).ok  # type: ignore[arg-type]
    other = tmp_path / "outro"
    assert "points to" in connect._registered("opencode", other, None).detail  # type: ignore[arg-type]
    assert connect.disconnect(tmp_path, ["opencode"], lookup=find)[0].action == "removed"
    assert not connect._registered("opencode", tmp_path, None).ok  # type: ignore[arg-type]
