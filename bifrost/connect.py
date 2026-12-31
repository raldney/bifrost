"""Connects bifrost to the MCP clients (Claude Code, Antigravity, Gemini CLI, Codex, opencode).

Each client has its own `mcp add`, with its own flags and scopes; the five live here (opencode has
no `mcp add`: the registration is the `mcp.bifrost` key of `opencode.json`), along with detection of
what is installed and the diagnosis. Command execution is injectable (`Runner`) so it can be
tested without touching anyone's real configuration."""

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from bifrost import core
from bifrost.log import log

NAME = "bifrost"
CLIENTS = ("claude", "agy", "gemini", "codex", "opencode")
DEFAULT_ID = {"claude": "claude-1", "agy": "gemini-1", "gemini": "gemini-1", "codex": "codex-1",
             "opencode": "opencode-1"}  # fmt: skip
CLIENT_NAME = {"claude": "claude-code", "agy": "agy", "gemini": "gemini-cli", "codex": "codex",
                    "opencode": "opencode"}  # fmt: skip
LAUNCHER = Path(__file__).resolve().parent.parent / "bin" / "bifrost-server"

Runner = Callable[[Sequence[str], Path | None], tuple[int, str]]
Lookup = Callable[[str], str | None]


def _which(lookup: Lookup | None) -> Lookup:
    return lookup or shutil.which


def real_runner(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
    log(f"running: {' '.join(cmd)}{f'  (in {cwd})' if cwd else ''}", who="connect")
    r = subprocess.run(list(cmd), cwd=cwd, capture_output=True, text=True, check=False, timeout=90)
    log(
        f"  exited with code {r.returncode}: {(r.stdout + r.stderr).strip()[:160]!r}",
        who="connect",
    )
    return r.returncode, (r.stdout + r.stderr).strip()


@dataclass(frozen=True, slots=True)
class Result:
    client: str
    action: str  # conectado | ja_conectado | simulado | removido | sem_registro | ausente | falhou
    detail: str = ""
    commands: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str
    hint: str = ""
    warning: bool = False  # passes (`ok`), but worth a look: printed as `!!`, exit code unaffected


def repo_root(start_from: Path) -> Path | None:
    """Root of the git repository (the main checkout, even if the directory is a worktree)."""
    r = subprocess.run(
        ["git", "-C", str(start_from), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode != 0 or not r.stdout.strip():
        return None
    common_dir = Path(r.stdout.strip())
    return common_dir.parent if common_dir.name == ".git" else common_dir


def detect(lookup: Lookup | None = None) -> list[str]:
    """MCP clients installed on the machine."""
    find = _which(lookup)
    return [c for c in CLIENTS if find(c)]


def _environment(client: str, repo: Path, agent: str) -> list[str]:
    return [
        f"BIFROST_REPO={repo}",
        f"BIFROST_AGENT={agent}",
        f"BIFROST_CLIENT={CLIENT_NAME[client]}",
    ]


def _flags(flag: str, values: Sequence[str]) -> list[str]:
    return [x for v in values for x in (flag, v)]


def opencode_file() -> Path:
    """opencode's GLOBAL configuration (`BIFROST_OPENCODE_CONFIG` overrides it, for tests)."""
    if env := os.environ.get("BIFROST_OPENCODE_CONFIG"):
        return Path(env)
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "opencode" / "opencode.json"


def read_opencode(file: Path) -> dict[str, Any]:
    if not file.exists():
        return {"$schema": "https://opencode.ai/config.json"}
    try:
        parsed = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as e:  # JSONC with comments: rewriting would erase the comments
        raise ValueError(f"{file} is not plain JSON ({e}); register it by hand") from e
    if not isinstance(parsed, dict):
        raise ValueError(f"{file} is not a JSON object")
    return cast(dict[str, Any], parsed)  # JSON object: keys are always strings


def _opencode_entry(repo: Path, agent: str, launcher: Path) -> dict[str, Any]:
    return {
        "type": "local",
        "command": [str(launcher)],
        "environment": dict(e.split("=", 1) for e in _environment("opencode", repo, agent)),
        "enabled": True,
        "timeout": 30000,
    }


def _write_opencode(file: Path, parsed: dict[str, Any]) -> None:
    """Writes with a `.bifrost.bak` copy of the previous file (once), without touching the rest."""
    file.parent.mkdir(parents=True, exist_ok=True)
    bak = file.with_name(file.name + ".bifrost.bak")
    if file.exists() and not bak.exists():
        bak.write_text(file.read_text(encoding="utf-8"), encoding="utf-8")
    file.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _connect_opencode(repo: Path, agent: str, launcher: Path, force: bool) -> Result:
    file = opencode_file()
    log(f"reading {file} (opencode has no `mcp add`)", who="connect")
    try:
        parsed = read_opencode(file)
    except ValueError as e:
        return Result("opencode", "failed", str(e))
    new = _opencode_entry(repo, agent, launcher)
    if not force and parsed.get("mcp", {}).get(NAME) == new:
        return Result("opencode", "already_connected", f"agent {agent}")
    parsed.setdefault("mcp", {})[NAME] = new
    _write_opencode(file, parsed)
    log(f"wrote mcp.{NAME} to {file} (copy in {file.name}.bifrost.bak)", who="connect")
    return Result("opencode", "connected", f"agent {agent} ({file})")


def _disconnect_opencode(name: str = NAME) -> Result:
    file = opencode_file()
    try:
        parsed = read_opencode(file)
    except ValueError as e:
        return Result("opencode", "not_registered", str(e))
    if name not in parsed.get("mcp", {}):
        return Result("opencode", "not_registered", f"{name} is not in mcp")
    del parsed["mcp"][name]
    _write_opencode(file, parsed)
    return Result("opencode", "removed")


def add_command(client: str, repo: Path, agent: str, launcher: Path) -> list[str]:
    """Each client's `mcp add` (the order of flags and name varies from one to another)."""
    env, bin_ = _environment(client, repo, agent), str(launcher)
    match client:
        case (
            "claude"
        ):  # project-local scope: it holds only for you and does not go into the repository
            return ["claude", "mcp", "add", NAME, *_flags("-e", env), "--", bin_]
        case "agy":  # "add or update": already idempotent
            return ["agy", "mcp", "add", *_flags("-e", env), NAME, bin_]
        case "gemini":
            return ["gemini", "mcp", "add", NAME, bin_, "-s", "user", *_flags("-e", env),
                    "--timeout", "30000"]  # fmt: skip
        case (
            "opencode"
        ):  # no `mcp add`: a description of what `_connect_opencode` writes to the JSON
            return ["opencode.json", f"mcp.{NAME}", "<-", bin_, *env]
        case _:  # codex
            return ["codex", "mcp", "add", *_flags("--env", env), NAME, "--", bin_]


def remove_command(client: str, name: str = NAME) -> list[str]:
    match client:
        case "claude":
            return ["claude", "mcp", "remove", name, "-s", "local"]
        case "gemini":
            return ["gemini", "mcp", "remove", name, "-s", "user"]
        case "agy":
            return ["agy", "mcp", "remove", name]
        case _:  # codex
            return ["codex", "mcp", "remove", name]


def client_cwd(client: str, repo: Path) -> Path | None:
    # Claude Code's local scope belongs to the project the command runs in
    return repo if client == "claude" else None


def _already_connected(client: str, repo: Path, agent: str, launcher: Path, runner: Runner) -> bool:
    """Only Claude Code and Codex show the saved config; for the others, updating is idempotent."""
    if client not in ("claude", "codex"):
        return False
    rc, output = runner([client, "mcp", "get", NAME], client_cwd(client, repo))
    return (
        rc == 0
        and str(launcher) in output
        and f"BIFROST_REPO={repo}" in output
        and f"BIFROST_AGENT={agent}" in output
    )


def _connect_one(
    client: str, repo: Path, agent: str, launcher: Path, runner: Runner, force: bool
) -> Result:
    if client == "opencode":
        return _connect_opencode(repo, agent, launcher, force)
    if not force and _already_connected(client, repo, agent, launcher, runner):
        return Result(client, "already_connected", f"agent {agent}")
    cwd = client_cwd(client, repo)
    removed = runner(remove_command(client), cwd)[0] == 0
    rc, output = runner(add_command(client, repo, agent, launcher), cwd)
    if rc != 0:
        warning = " The previous registration was removed." if removed else ""
        return Result(client, "failed", f"{output[:300]}{warning}".strip())
    return Result(client, "connected", f"agent {agent}")


def connect(
    repo: Path,
    clients: Sequence[str],
    *,
    agent: str | None = None,
    launcher: Path = LAUNCHER,
    runner: Runner = real_runner,
    lookup: Lookup | None = None,
    simulate: bool = False,
    force: bool = False,
) -> list[Result]:
    """Registers bifrost in each requested (and installed) client.

    `agent` needs a single client."""
    if agent and len(clients) != 1:
        raise ValueError("--agent only works with a single --client")
    find = _which(lookup)
    output: list[Result] = []
    for c in clients:
        who = agent or DEFAULT_ID[c]
        if not find(c):
            output.append(Result(c, "missing", "client not installed"))
        elif simulate:
            cmd = add_command(c, repo, who, launcher)
            output.append(Result(c, "simulated", f"agent {who}", (" ".join(cmd),)))
        else:
            output.append(_connect_one(c, repo, who, launcher, runner, force))
    return output


def disconnect(
    repo: Path,
    clients: Sequence[str],
    *,
    runner: Runner = real_runner,
    lookup: Lookup | None = None,
    name: str = NAME,
) -> list[Result]:
    """Removes the registration called `name` (the old name too, for `bifrost migrate`)."""
    find = _which(lookup)
    output: list[Result] = []
    for c in clients:
        if not find(c):
            output.append(Result(c, "missing", "client not installed"))
            continue
        if c == "opencode":
            output.append(_disconnect_opencode(name))
            continue
        rc, text = runner(remove_command(c, name), client_cwd(c, repo))
        output.append(Result(c, "removed") if rc == 0 else Result(c, "not_registered", text[:200]))
    return output


# ── diagnosis ──────────────────────────────────────────────────────────────────────────────


def registered(client: str, repo: Path, runner: Runner) -> Check:
    """Whether bifrost is registered in `client` (for `repo`, where the client can tell)."""
    if client == "opencode":
        try:
            entry: dict[str, Any] = read_opencode(opencode_file()).get("mcp", {}).get(NAME) or {}
        except ValueError as e:
            return Check("opencode: registration", False, str(e)[:120])
        env: dict[str, Any] = entry.get("environment", {})
        ok = bool(entry) and env.get("BIFROST_REPO") == str(repo)
        hint = "" if ok else "bifrost connect --client opencode"
        if entry and not ok:
            return Check(
                "opencode: registration", False, f"points to {env.get('BIFROST_REPO')}", hint
            )
        return Check("opencode: registration", ok, "registered" if ok else "not registered", hint)
    show = client in ("claude", "codex")  # the others only list all the servers
    cmd = [client, "mcp", "get", NAME] if show else [client, "mcp", "list"]
    rc, output = runner(cmd, client_cwd(client, repo))
    found = rc == 0 and (show or NAME in output)
    name = f"{client}: registration"
    if found and "disabled" in output.lower():
        hint = "the client disables MCP servers in an untrusted folder; trust the folder in it"
        return Check(name, False, "registered, but DISABLED", hint)
    hint = "" if found else f"bifrost connect --client {client}"
    return Check(name, found, "registered" if found else "not registered", hint)


def diagnose(
    repo: Path,
    *,
    db_path: Path,
    launcher: Path = LAUNCHER,
    runner: Runner = real_runner,
    lookup: Lookup | None = None,
) -> list[Check]:
    """What must be up for bifrost to work, with a fix hint for each failure."""
    v: list[Check] = []
    v.append(
        Check("launcher", launcher.is_file() and os.access(launcher, os.X_OK), str(launcher),
                    f"chmod +x {launcher}")
    )  # fmt: skip
    find = _which(lookup)
    uv = find("uv")
    v.append(Check("uv", bool(uv), uv or "not found", "install uv (docs.astral.sh/uv)"))
    git = runner(["git", "-C", str(repo), "remote", "get-url", "origin"], None)
    v.append(Check("target repository", git[0] == 0,
                         f"{repo} (origin: {git[1] or 'missing'})",
                         "the repository must be git and have an `origin`"))  # fmt: skip
    v.append(_db(db_path))
    if db_path.exists():  # without a database, `phase database` already fails
        v.append(_open_reviews(db_path))
    v.extend(registered(c, repo, runner) for c in detect(find))
    return v


def _db(db_path: Path) -> Check:
    if not db_path.exists():
        return Check("phase database", False, f"{db_path} does not exist",
                           "bifrost seed <file.json>")  # fmt: skip
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        n = con.execute("SELECT count(*) FROM phases").fetchone()[0]
    finally:
        con.close()
    return Check("phase database", n > 0, f"{n} phases", "bifrost seed <file.json>")


def _open_reviews(db_path: Path) -> Check:
    """Invariant: a phase never has more than 1 open review (PENDING or CLAIMED)."""
    name = "open reviews"
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        dup = core.phases_with_duplicate_review(con)
    finally:
        con.close()
    if not dup:
        return Check(name, True, "at most 1 per phase", "")
    text = "; ".join(f"{k}: reviews {v}" for k, v in dup.items())
    return Check(
        name, False, text[:200], "bifrost doctor --reparar (marks the older ones SUPERSEDED)"
    )


async def _converse(repo: Path, agent: str, db: Path, launcher: Path) -> list[str]:
    from mcp import ClientSession  # the core does not depend on the SDK
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {"BIFROST_REPO": str(repo), "BIFROST_AGENT": agent, "BIFROST_DB": str(db),
           "BIFROST_CLIENT": "doctor", "PATH": os.environ.get("PATH", ""),
           "HOME": os.environ.get("HOME", "")}  # fmt: skip
    params = StdioServerParameters(command=str(launcher), args=[], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        return [t.name for t in (await s.list_tools()).tools]


def probe_server(
    repo: Path, *, agent: str = "doctor", db: Path, launcher: Path = LAUNCHER
) -> Check:
    """Starts the real server, does the MCP handshake and lists the tools."""
    try:
        names = asyncio.run(asyncio.wait_for(_converse(repo, agent, db, launcher), 60))
    except Exception as e:  # any failure here is the diagnosis
        return Check("MCP server", False, f"{type(e).__name__}: {e}"[:200],
                           "run `uv sync --extra server` in the bifrost project")  # fmt: skip
    detail = f"starts and responds ({len(names)} tools)"
    return Check("MCP server", len(names) >= 9, detail, "unexpected server version")
