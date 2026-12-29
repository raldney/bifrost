"""`bifrost migrate`: moves a repository from the old name (`ponte`) to the new, keeping data."""

import json
from pathlib import Path

import pytest

from bifrost import cli, connect, core, guard, migrate
from tests.conftest import commit_file, git, phase


@pytest.fixture(autouse=True)
def _own_codex_home(monkeypatch):
    """conftest moves HOME; a `CODEX_HOME` from the shell would still point at the real one."""
    monkeypatch.delenv("CODEX_HOME", raising=False)


class Falso:
    """Fake executor: records the commands and answers by prefix."""

    def __init__(self, replies: dict[str, tuple[int, str]] | None = None):
        self.calls: list[str] = []
        self.replies = replies or {}

    def __call__(self, cmd, cwd=None):
        self.calls.append(" ".join(cmd))
        for prefix, resp in self.replies.items():
            if " ".join(cmd).startswith(prefix):
                return resp
        return 1, ""


NENHUM = lambda c: None  # noqa: E731 - fake `which`: no client installed


def _steps(repo: Path, **kw) -> dict[str, migrate.Step]:
    kw.setdefault("lookup", NENHUM)
    return {p.name: p for p in migrate.migrate(repo, **kw)}


def _state_old(repo: Path, *phases: str) -> Path:
    old = migrate.legacy_state(repo)
    con = core.open_db(old / "state.db")
    for f in phases:
        phase(con, f)
    con.close()
    (old / "sync.json").write_text("{}")
    return old


def test_old_state_file_stays_next_to_new_one(repo):
    new = core.state_path(repo).parent
    assert migrate.legacy_state(repo) == new.parent.parent / "ponte" / new.name


def test_move_state_with_phases_and_neighbor_files(repo):
    old = _state_old(repo, "a", "b")
    p = _steps(repo)["state"]
    assert p.action == "migrated" and not old.exists() and not old.parent.exists()
    new = core.state_path(repo)
    assert (new.parent / "sync.json").is_file()
    con = core.open_db(new)
    assert con.execute("SELECT count(*) FROM phases").fetchone()[0] == 2
    con.close()


def test_empty_new_db_is_kept_and_not_deleted(repo):
    _state_old(repo, "a")
    new = core.state_path(repo)
    core.open_db(new).close()  # a command run before the migration created the empty db
    p = _steps(repo)["state"]
    assert p.action == "migrated" and "kept as" in p.detail
    assert len(list(new.parent.parent.glob(f"{new.parent.name}.empty-*"))) == 1
    con = core.open_db(new)
    assert con.execute("SELECT count(*) FROM phases").fetchone()[0] == 1
    con.close()


def test_two_dbs_with_phases_are_not_touched(repo):
    old = _state_old(repo, "a")
    con = core.open_db(core.state_path(repo))
    phase(con, "z")
    con.close()
    p = _steps(repo)["state"]
    assert p.action == "warning" and old.is_dir()


def test_config_directory_versioned_moves_with_git_mv(repo):
    commit_file(repo, ".ponte/config.toml", "max_agents = 5\n")
    (repo / ".ponte" / "solto.txt").write_text("não versionado\n")
    p = _steps(repo)["config directory"]
    assert p.action == "migrated" and "staged" in p.detail
    assert not (repo / ".ponte").exists() and (repo / ".bifrost" / "solto.txt").is_file()
    assert "R  .ponte/config.toml -> .bifrost/config.toml" in git(repo, "status", "--short")


def test_unversioned_config_directory_is_moved(repo):
    (repo / ".ponte").mkdir()
    (repo / ".ponte" / "config.toml").write_text("max_agents = 5\n")
    assert _steps(repo)["config directory"].action == "migrated"
    assert (repo / ".bifrost" / "config.toml").read_text() == "max_agents = 5\n"


def test_config_in_two_names_is_not_touched(repo):
    for d in (".ponte", ".bifrost"):
        (repo / d).mkdir()
        (repo / d / "config.toml").write_text(f"# {d}\n")
    assert _steps(repo)["config directory"].action == "warning"
    assert (repo / ".ponte" / "config.toml").read_text() == "# .ponte\n"


def test_swaps_plan_table_markers(repo):
    text = "# Plano\n<!-- ponte:fila:inicio -->\n| a |\n<!-- ponte:fila:fim -->\nfim\n"
    commit_file(repo, "docs/plano.md", text)
    p = _steps(repo)["plan markers"]
    assert p.action == "migrated" and "docs/plano.md" in p.detail
    new = (repo / "docs" / "plano.md").read_text()
    assert new == (
        "# Plano\n<!-- bifrost:queue:start -->\n| a |\n<!-- bifrost:queue:end -->\nfim\n"
    )


def test_rewrites_old_hook_and_respects_foreign_hook(repo):
    hook = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    hook = hook / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text('#!/bin/sh\n# ponte-hook: managed by `ponte install-hook`\nexec "/x/ponte"\n')
    assert _steps(repo)["pre-commit hook"].action == "migrated"
    assert guard.SIGNATURE in hook.read_text() and "/x/ponte" not in hook.read_text()
    hook.write_text("#!/bin/sh\nmake lint\n")
    assert _steps(repo)["pre-commit hook"].action == "nothing"
    assert hook.read_text() == "#!/bin/sh\nmake lint\n"


def test_simulation_changes_nothing(repo):
    old = _state_old(repo, "a")
    commit_file(repo, ".ponte/config.toml", "max_agents = 5\n")
    commit_file(repo, "plano.md", "<!-- ponte:fila:inicio -->\n<!-- ponte:fila:fim -->\n")
    p = _steps(repo, simulate=True)
    assert {p[n].action for n in ("state", "config directory", "plan markers")} == {"simulated"}
    assert old.is_dir() and (repo / ".ponte").is_dir() and not (repo / ".bifrost").exists()
    assert "ponte:fila" in (repo / "plano.md").read_text()
    assert git(repo, "status", "--short") == ""


def test_repeated_migration_does_nothing(repo):
    _state_old(repo, "a")
    commit_file(repo, ".ponte/config.toml", "max_agents = 5\n")
    _steps(repo)
    second = _steps(repo)
    assert {second[n].action for n in ("state", "config directory", "plan markers")} == {"nothing"}


def test_claude_swaps_registration_keeping_agent(repo):
    ex = Falso(
        {
            "claude mcp get ponte": (0, f"Environment:\n  PONTE_REPO={repo}\n  PONTE_AGENT=rev-2"),
            "claude mcp add bifrost": (0, ""),
            "claude mcp remove ponte": (0, ""),
        }
    )
    p = _steps(repo, runner=ex, lookup=lambda c: "/bin/claude" if c == "claude" else None)
    assert p["claude: registration"].action == "migrated"
    addition = next(c for c in ex.calls if c.startswith("claude mcp add bifrost"))
    assert "BIFROST_AGENT=rev-2" in addition and f"BIFROST_REPO={repo}" in addition
    remocao = "claude mcp remove ponte -s local"
    assert ex.calls.index(remocao) > ex.calls.index(addition)  # only removes after registering


def test_old_registration_is_kept_when_new_one_fails(repo):
    ex = Falso({"codex mcp get ponte": (0, "PONTE_AGENT=codex-1"), "codex mcp add": (1, "boom")})
    p = _steps(repo, runner=ex, lookup=lambda c: "/bin/codex" if c == "codex" else None)
    assert p["codex: registration"].action == "failed"
    assert not any(c.startswith("codex mcp remove ponte") for c in ex.calls)


def test_registration_pointing_to_other_repo_is_not_touched(repo):
    ex = Falso({"codex mcp get ponte": (0, "PONTE_REPO=/outro/repo\nPONTE_AGENT=codex-1")})
    p = _steps(repo, runner=ex, lookup=lambda c: "/bin/codex" if c == "codex" else None)
    assert (
        p["codex: registration"].action == "warning"
        and "/outro/repo" in p["codex: registration"].detail
    )
    assert ex.calls == ["codex mcp get ponte"]


def test_client_that_only_lists_uses_default_agent(repo):
    ex = Falso(
        {
            "gemini mcp list": (0, "✓ ponte: /x/bin/ponte-server (stdio) - Connected"),
            "gemini mcp add": (0, ""),
            "gemini mcp remove": (0, ""),
        }
    )
    p = _steps(repo, runner=ex, lookup=lambda c: "/bin/gemini" if c == "gemini" else None)
    assert (
        p["gemini: registration"].action == "migrated"
        and "gemini-1" in p["gemini: registration"].detail
    )
    assert "gemini mcp remove ponte -s user" in ex.calls


def test_client_without_old_registration_is_not_touched(repo):
    ex = Falso({"gemini mcp list": (0, "✓ bifrost: /x (stdio)\n✓ ponteiro: /y (stdio)")})
    p = _steps(repo, runner=ex, lookup=lambda c: "/bin/gemini" if c == "gemini" else None)
    assert p["gemini: registration"].action == "nothing" and ex.calls == ["gemini mcp list"]


def test_opencode_swaps_key_and_keeps_rest(repo):
    file = connect.opencode_file()
    old = {"type": "local", "environment": {"PONTE_REPO": str(repo), "PONTE_AGENT": "oc-9"}}
    file.write_text(json.dumps({"theme": "x", "mcp": {"ponte": old, "outro": {"a": 1}}}))
    p = _steps(repo, lookup=lambda c: "/bin/opencode" if c == "opencode" else None)
    assert p["opencode: registration"].action == "migrated"
    parsed = json.loads(file.read_text())
    assert set(parsed["mcp"]) == {"servers", "outro"} and parsed["theme"] == "x"
    assert set(parsed["mcp"]["servers"]) == {"bifrost"}
    assert parsed["mcp"]["servers"]["bifrost"]["environment"]["BIFROST_AGENT"] == "oc-9"


def test_mentions_leftovers_without_rewriting(repo, monkeypatch):
    commit_file(repo, "CLAUDE.md", "use mcp__ponte__ready_work\n")
    commit_file(repo, "notas.md", "o ponteiro apontei\n")
    monkeypatch.setenv("PONTE_REPO", "/x")
    p = _steps(repo)
    assert "1 tracked file(s)" in p["mentions"].detail and "CLAUDE.md" in p["mentions"].detail
    assert "PONTE_REPO" in p["environment"].detail
    assert (repo / "CLAUDE.md").read_text() == "use mcp__ponte__ready_work\n"


def test_cli_migrate_does_not_create_new_db_and_prints_steps(repo, capsys, monkeypatch):
    monkeypatch.setattr(connect, "detect", lambda lookup=None: [])
    assert cli.main(["--repo", str(repo), "migrate", "--dry-run"]) == 0
    assert not core.state_path(repo).exists()
    assert "nothing to do" in capsys.readouterr().out
    _state_old(repo, "a")
    assert cli.main(["--repo", str(repo), "migrate"]) == 0
    assert "migrated" in capsys.readouterr().out and core.state_path(repo).is_file()


def test_doctor_points_to_missing_migrate(repo):
    assert cli._check_legacy(repo) == []  # pyright: ignore[reportPrivateUsage]
    _state_old(repo, "a")
    (repo / ".ponte").mkdir()
    (v,) = cli._check_legacy(repo)  # pyright: ignore[reportPrivateUsage]
    assert not v.ok and ".ponte/" in v.detail and v.hint == "bifrost migrate"
