"""Real git repository (bare as `origin` + clone) and temporary db for each test."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from bifrost import core


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def commit_file(cwd: Path, name: str, content: str = "x\n", msg: str = "mudança") -> None:
    file = cwd / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)


@pytest.fixture(autouse=True)
def _isolated_client_config(tmp_path_factory, monkeypatch):
    """No test writes to the real client configuration (~/.gemini, ~/.codex, ~/.config).

    It happened once: `bifrost connect` run by a test wrote a /tmp path into the
    real registry."""
    real = Path.home()
    matches = tmp_path_factory.mktemp("casa")
    # `uv` needs to find the cache and the real Pythons to start the MCP server
    monkeypatch.setenv("UV_CACHE_DIR", os.environ.get("UV_CACHE_DIR", str(real / ".cache" / "uv")))
    monkeypatch.setenv(
        "UV_PYTHON_INSTALL_DIR",
        os.environ.get("UV_PYTHON_INSTALL_DIR", str(real / ".local" / "share" / "uv" / "python")),
    )
    monkeypatch.setenv("HOME", str(matches))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(matches / ".config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(matches / ".local" / "state"))
    monkeypatch.delenv("BIFROST_USER_CONFIG", raising=False)
    monkeypatch.setenv("BIFROST_QUIET", "1")
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(matches / "opencode.json"))
    # The TUI asks each installed MCP client about its registration: to a test, none is installed,
    # so no real `claude`, `codex` or `gemini` ever runs (a test that wants one passes a fake).
    monkeypatch.setattr("bifrost.tui.clients.which", lambda _name: None)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    source = tmp_path / "origem.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(source)], check=True)
    clone = tmp_path / "projeto"
    subprocess.run(["git", "clone", "-q", str(source), str(clone)], check=True)
    git(clone, "config", "user.email", "t@t")
    git(clone, "config", "user.name", "t")
    git(clone, "checkout", "-q", "-b", "main")
    commit_file(clone, "README.md", "base\n", "base")
    git(clone, "push", "-q", "origin", "main")
    git(clone, "branch", "integ")
    git(clone, "push", "-q", "origin", "integ")
    return clone


@pytest.fixture
def con(tmp_path: Path):
    c = core.open_db(tmp_path / "estado" / "state.db")
    yield c
    c.close()


def phase(
    con, phase_id: str, *, blocked_by=(), lane=None, touches=None, critical=False, priority=2
):
    # without `touches` the review is refused (safe default): tests use an open scope, unless `()`
    touches = ("**",) if touches is None else touches
    core.upsert_phase(
        con, phase_id, plan="t", phase=phase_id, slug=phase_id, title=f"Fase {phase_id}",
        instructions="faça", base_branch="integ", lane=lane, touches=touches,
        blocked_by=blocked_by, critical=critical, priority=priority,
    )  # fmt: skip


def merge_(repo: Path, branch: str) -> None:
    """Simulates the project owner's merge into the integration branch (--no-ff) and the push."""
    git(repo, "checkout", "-q", "integ")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge", branch)
    git(repo, "push", "-q", "origin", "integ")
    git(repo, "checkout", "-q", "main")


async def settle_workers(app: Any, pilot: Any) -> None:
    """Waits until the app has no worker left and its messages are handled. One result often starts
    the next worker (the document list, then the body): a single wait returned before the second
    one, and the test read a half-drawn screen when the machine was busy."""
    for _ in range(20):
        await app.workers.wait_for_complete()
        await pilot.pause()
        if all(worker.is_finished for worker in app.workers):
            return
    raise AssertionError("workers did not settle after 20 rounds")


# ── TUI fixtures: a seeded project and the notices (their modules skip without Textual)

ALPHA = "alpha-1a2b3c4d"
BETA = "beta-5e6f7a8b"
DELTA = "delta-0f1e2d3c"


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every notification as (severity, message), recorded before it is shown."""
    seen: list[tuple[str, str]] = []
    from bifrost.tui.app import BifrostApp  # lazy: the core runs without the tui extra

    real = BifrostApp.notify

    def record(self: Any, message: object, **options: Any) -> None:
        seen.append((str(options.get("severity", "information")), str(message)))
        real(self, message, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(BifrostApp, "notify", record)
    return seen


@pytest.fixture
def world(tmp_path: Path, repo: Path) -> dict[str, Path]:
    """alpha: p-1 with a review waiting (author gemini-1), p-2 with a verdict for its author
    gemini-2 (changes_requested by claude-rev), p-3 ready. Its worktrees name the repository, so
    the app knows it. beta: one phase and no worktree, so its repository is unknown. delta: only
    a registry entry, no database."""
    state = tmp_path / "state"
    alpha = state / ALPHA / "state.db"
    con = core.open_db(alpha)
    try:
        phase(con, "p-1", touches=("a.txt",))
        phase(con, "p-2", touches=("b.txt",))
        phase(con, "p-3", touches=("c.txt",))
        first = core.start_phase(con, repo, "gemini-1", "p-1", fetch=False)
        commit_file(Path(first["worktree"]), "a.txt")
        core.request_review(con, Path(first["worktree"]), "gemini-1", "resumo", "ok")
        second = core.start_phase(con, repo, "gemini-2", "p-2", fetch=False)
        commit_file(Path(second["worktree"]), "b.txt")
        review = int(
            core.request_review(con, Path(second["worktree"]), "gemini-2", "r", "ok")["review"]
        )
        core.claim_review(con, "claude-rev", review)
        core.submit_review(
            con, repo, "claude-rev", review, "changes_requested", fetch=False,
            findings=[{"file": "b.txt", "line": 1, "problem": "falta", "expected": "teste"}],
        )  # fmt: skip
    finally:
        con.close()
    beta = state / BETA / "state.db"
    con = core.open_db(beta)
    try:
        phase(con, "b-1")
    finally:
        con.close()
    (tmp_path / "projects.toml").write_text(f'[projects.{DELTA}]\npath = "{repo}"\n')
    return {"alpha": alpha, "beta": beta, "repo": repo}
