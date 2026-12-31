"""Connects bifrost to the MCP clients (Claude Code, Antigravity, Gemini CLI, Codex, opencode).

Each client has its own `mcp add`, with its own flags and scopes; the five live here (opencode has
no `mcp add`: the registration is the `mcp.servers.bifrost` key of `opencode.json`), along with
detection of what is installed and the diagnosis. Command execution is injectable (`Runner`) so it
can be tested without touching anyone's real configuration."""

import asyncio
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from bifrost import config, core, policy, reconcile
from bifrost.errors import BifrostError
from bifrost.log import log

NAME = "bifrost"
CLIENTS = ("claude", "agy", "gemini", "codex", "opencode")
DEFAULT_ID = {"claude": "claude-1", "agy": "gemini-1", "gemini": "gemini-1", "codex": "codex-1",
             "opencode": "opencode-1"}  # fmt: skip
CLIENT_NAME = {"claude": "claude-code", "agy": "agy", "gemini": "gemini-cli", "codex": "codex",
                    "opencode": "opencode"}  # fmt: skip
LAUNCHER = Path(__file__).resolve().parent.parent / "bin" / "bifrost-server"

# tool-call timeouts, from docs/runbooks/mcp-client-limits.md
PROVED_S = 1800  # the highest value the runbook set and saw a long call return under
MARGIN_S = 60  # what `request_review` does besides the gate
# the default of a client whose registration sets none; claude and opencode survived 660 s
DEFAULT_TIMEOUT_S = {"claude": 660, "codex": 300, "agy": 180, "gemini": 600, "opencode": 660}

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


def _opencode_entry(repo: Path, agent: str, launcher: Path, seconds: int) -> dict[str, Any]:
    return {
        "type": "local",
        "command": [str(launcher)],
        "environment": dict(e.split("=", 1) for e in _environment("opencode", repo, agent)),
        "enabled": True,
        "timeout": {"execution": seconds * 1000},
    }


def _opencode_registration(parsed: dict[str, Any], name: str = NAME) -> dict[str, Any]:
    """The entry, in `mcp.servers` (the shape whose timeout opencode honours) or in the flat
    `mcp.<name>` bifrost wrote before."""
    mcp: dict[str, Any] = parsed.get("mcp", {})
    return mcp.get("servers", {}).get(name) or mcp.get(name) or {}


def _write_opencode(file: Path, parsed: dict[str, Any]) -> None:
    """Writes with a `.bifrost.bak` copy of the previous file (once), without touching the rest."""
    file.parent.mkdir(parents=True, exist_ok=True)
    _backup(file)
    file.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _connect_opencode(
    repo: Path, agent: str, launcher: Path, force: bool, seconds: int
) -> Result:
    file = opencode_file()
    log(f"reading {file} (opencode has no `mcp add`)", who="connect")
    try:
        parsed = read_opencode(file)
    except ValueError as e:
        return Result("opencode", "failed", str(e))
    new = _opencode_entry(repo, agent, launcher, seconds)
    mcp = parsed.setdefault("mcp", {})
    if not force and mcp.get("servers", {}).get(NAME) == new and NAME not in mcp:
        return Result("opencode", "already_connected", f"agent {agent}")
    mcp.pop(NAME, None)
    mcp.setdefault("servers", {})[NAME] = new
    _write_opencode(file, parsed)
    log(f"wrote mcp.{NAME} to {file} (copy in {file.name}.bifrost.bak)", who="connect")
    return Result("opencode", "connected", f"agent {agent} ({file})")


def _disconnect_opencode(name: str = NAME) -> Result:
    file = opencode_file()
    try:
        parsed = read_opencode(file)
    except ValueError as e:
        return Result("opencode", "not_registered", str(e))
    if not _opencode_registration(parsed, name):
        return Result("opencode", "not_registered", f"{name} is not in mcp")
    parsed["mcp"].pop(name, None)
    parsed["mcp"].get("servers", {}).pop(name, None)
    _write_opencode(file, parsed)
    return Result("opencode", "removed")


def _bases(repo: Path, db_path: Path) -> list[str]:
    """The bases whose gate a client here may run: those of the unmerged phases, else the one
    checked out."""
    if db_path.exists():
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                rows = con.execute(
                    "SELECT DISTINCT base_branch FROM phases"
                    " WHERE merged_sha IS NULL AND dropped_at IS NULL"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:  # `phase database` reports the database itself
            log(f"cannot read the bases from {db_path}: {e}", who="connect")
            rows = []
        if rows:
            return sorted(r[0] for r in rows)
    r = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "-q", "HEAD"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return [r.stdout.strip()] if r.returncode == 0 else []


@dataclass(frozen=True, slots=True)
class _Gate:
    deadline_s: int | None = None  # the longest `total_timeout_s` of the bases
    problems: tuple[str, ...] = ()  # bases without a config, or differing from the checkout
    error: str = ""


def _gate(repo: Path, db_path: Path) -> _Gate:
    """What the gate of this repository asks of a client, read as `request_review` reads it."""
    if not (repo / ".git").exists():
        return _Gate()
    deadlines: list[int] = []
    problems: list[str] = []
    try:
        here = config.load(repo)
        for base in _bases(repo, db_path):
            found = policy.read(repo, base)
            if found.source == "checkout":
                problems.append(f"{base} has no config: the main checkout's is used")
            elif found.config != here:
                problems.append(f"the config of {base} differs from the main checkout's")
            gate = found.config.review_gate
            if gate is not None and gate.total_timeout_s is not None:
                deadlines.append(gate.total_timeout_s)
    except (BifrostError, OSError) as e:
        return _Gate(error=str(e)[:200])
    return _Gate(max(deadlines, default=None), tuple(problems))


def tool_timeout_s(client: str, deadline_s: int | None) -> int | None:
    """The timeout `connect` writes for `client`, or None when it writes none."""
    if client == "claude":  # no per-server setting
        return None
    if client == "gemini":  # nothing was measured: only what a deadline asks for, never
        if deadline_s is None:  # less than its own default
            return None
        return max(DEFAULT_TIMEOUT_S[client], deadline_s + MARGIN_S)
    return max(PROVED_S, (deadline_s or 0) + MARGIN_S)


def _timeout_note(client: str, deadline_s: int | None) -> str:
    seconds = tool_timeout_s(client, deadline_s)
    if client == "claude":
        return "bifrost sets no timeout for claude; it reads MCP_TOOL_TIMEOUT from its environment"
    if client == "gemini":
        if seconds is None:
            return "no gate deadline: gemini keeps its own timeout (not measured)"
        return f"tool timeout {seconds} s (gemini's setting was not measured)"
    return f"tool timeout {seconds} s"


def codex_file() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def agy_file() -> Path:
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def gemini_file() -> Path:
    return Path.home() / ".gemini" / "settings.json"


def _backup(file: Path) -> None:
    """A `.bifrost.bak` copy of the file as it was (once), with its permissions."""
    bak = file.with_name(file.name + ".bifrost.bak")
    if file.exists() and not bak.exists():
        shutil.copy2(file, bak)


def _with_codex_timeout(text: str, seconds: int) -> str | None:
    """`text` with `tool_timeout_sec` in `[mcp_servers.bifrost]`, every other line as it was;
    None when the table is not there under that header."""
    lines = text.splitlines(keepends=True)
    header = f"[mcp_servers.{NAME}]"
    start = next((i for i, x in enumerate(lines) if x.strip() == header), None)
    if start is None:
        return None
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines)
    )
    setting = f"tool_timeout_sec = {seconds}\n"
    for i in range(start + 1, end):
        if lines[i].split("=")[0].strip() == "tool_timeout_sec":
            lines[i] = setting
            break
    else:
        if not lines[start].endswith("\n"):
            lines[start] += "\n"
        lines.insert(start + 1, setting)
    return "".join(lines)


def _set_codex_timeout(seconds: int) -> str:
    """Writes the timeout; returns why not, or nothing."""
    file = codex_file()
    try:
        text = file.read_text(encoding="utf-8")
        new = _with_codex_timeout(text, seconds)
        if new is None:
            return f"no [mcp_servers.{NAME}] table in {file}"
        tomllib.loads(new)  # never leave a file codex cannot read
    except (OSError, ValueError) as e:
        return f"{file}: {e}"
    if new != text:
        _backup(file)
        file.write_text(new, encoding="utf-8")
    return ""


def _set_agy_timeout(seconds: int) -> str:
    file = agy_file()
    try:
        parsed = json.loads(file.read_text(encoding="utf-8"))
        entry = parsed["mcpServers"][NAME]
        entry["timeoutSeconds"] = seconds
    except (OSError, ValueError, KeyError, TypeError) as e:
        return f"cannot edit {file}: {type(e).__name__}"
    _backup(file)
    file.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return ""


def add_command(
    client: str, repo: Path, agent: str, launcher: Path, deadline_s: int | None = None
) -> list[str]:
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
            seconds = tool_timeout_s("gemini", deadline_s)
            limit = [] if seconds is None else ["--timeout", str(seconds * 1000)]
            return ["gemini", "mcp", "add", NAME, bin_, "-s", "user", *_flags("-e", env), *limit]
        case (
            "opencode"
        ):  # no `mcp add`: a description of what `_connect_opencode` writes to the JSON
            return ["opencode.json", f"mcp.servers.{NAME}", "<-", bin_, *env]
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


def _unconfirmed_codex_timeout(seconds: int, runner: Runner) -> str:
    """Codex may run from another home than the one edited (an account wrapper sets `CODEX_HOME`
    for it): what it shows is what counts."""
    rc, output = runner(["codex", "mcp", "get", NAME], None)
    if rc == 0 and f"tool_timeout_sec: {seconds}" in output:
        return ""
    return f"`codex mcp get` does not show it after writing {codex_file()}"


def _with_timeout(result: Result, deadline_s: int | None, runner: Runner) -> Result:
    """Writes the timeout where `mcp add` has no flag for it, and says what was done."""
    client, seconds = result.client, tool_timeout_s(result.client, deadline_s)
    why = ""
    if client == "codex" and seconds is not None:
        why = _set_codex_timeout(seconds) or _unconfirmed_codex_timeout(seconds, runner)
    elif client == "agy" and seconds is not None:
        why = _set_agy_timeout(seconds)
    note = _timeout_note(client, deadline_s)
    if why:
        note = f"{note} not set ({why}); set it by hand"
    return Result(client, result.action, f"{result.detail}; {note}", result.commands)


def _connect_one(
    client: str,
    repo: Path,
    agent: str,
    launcher: Path,
    runner: Runner,
    force: bool,
    deadline_s: int | None,
) -> Result:
    if client == "opencode":
        seconds = tool_timeout_s(client, deadline_s) or PROVED_S
        result = _connect_opencode(repo, agent, launcher, force, seconds)
    elif not force and _already_connected(client, repo, agent, launcher, runner):
        result = Result(client, "already_connected", f"agent {agent}")
    else:
        cwd = client_cwd(client, repo)
        rewritten = {"codex": codex_file, "agy": agy_file, "gemini": gemini_file}
        if edited := rewritten.get(client):
            _backup(edited())  # before the client's own `remove` and `add` rewrite it
        removed = runner(remove_command(client), cwd)[0] == 0
        rc, output = runner(add_command(client, repo, agent, launcher, deadline_s), cwd)
        if rc != 0:
            warning = " The previous registration was removed." if removed else ""
            return Result(client, "failed", f"{output[:300]}{warning}".strip())
        result = Result(client, "connected", f"agent {agent}")
    return result if result.action == "failed" else _with_timeout(result, deadline_s, runner)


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
    db_path = Path(os.environ.get("BIFROST_DB") or core.state_path(repo))
    gate = _gate(repo, db_path)
    if gate.error:
        log(f"gate deadline unknown: {gate.error}", who="connect")
    deadline = gate.deadline_s
    output: list[Result] = []
    for c in clients:
        who = agent or DEFAULT_ID[c]
        if not find(c):
            output.append(Result(c, "missing", "client not installed"))
        elif simulate:
            cmd = add_command(c, repo, who, launcher, deadline)
            detail = f"agent {who}; {_timeout_note(c, deadline)}"
            output.append(Result(c, "simulated", detail, (" ".join(cmd),)))
        else:
            output.append(_connect_one(c, repo, who, launcher, runner, force, deadline))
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
            entry = _opencode_registration(read_opencode(opencode_file()))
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


def _registered_timeout_s(client: str) -> float | None:
    """The timeout the client's configuration sets for bifrost, or None when it sets none."""
    try:
        match client:
            case "claude":
                return int(os.environ["MCP_TOOL_TIMEOUT"]) / 1000
            case "codex":
                parsed = tomllib.loads(codex_file().read_text(encoding="utf-8"))
                return float(parsed["mcp_servers"][NAME]["tool_timeout_sec"])
            case "agy":
                parsed = json.loads(agy_file().read_text(encoding="utf-8"))
                return float(parsed["mcpServers"][NAME]["timeoutSeconds"])
            case "gemini":
                parsed = json.loads(gemini_file().read_text(encoding="utf-8"))
                return parsed["mcpServers"][NAME]["timeout"] / 1000
            case _:
                limit = _opencode_registration(read_opencode(opencode_file()))["timeout"]
                if isinstance(limit, dict):
                    limit = cast(dict[str, Any], limit)["execution"]
                return float(cast(float, limit)) / 1000
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _timeout_check(client: str, deadline_s: int) -> Check:
    name = f"{client}: tool timeout"
    written = _registered_timeout_s(client)
    seconds = DEFAULT_TIMEOUT_S[client] if written is None else written
    if written is not None:
        source = "registered"
    elif client in ("claude", "opencode"):  # their default was not reached
        source = f"none set; a {seconds} s call returned"
    else:
        source = "the client's default"
    ok = seconds > deadline_s
    shown = "no timeout" if written is None else f"{seconds:g} s"
    detail = f"{shown} ({source}); the gate takes up to {deadline_s} s"
    if client == "claude":
        hint = f"set MCP_TOOL_TIMEOUT above {deadline_s * 1000} where claude runs"
        if written is None and not ok:  # this is doctor's environment, not claude's
            return Check(name, True, f"{detail}; {hint}", warning=True)
    else:
        hint = f"bifrost connect --client {client}"
    return Check(name, ok, detail, "" if ok else hint)


def _fetch_age(repo: Path) -> str:
    """How old the refs `doctor` reads are."""
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode != 0:
        return "no fetch recorded"
    common = Path(r.stdout.strip())
    # a fetch writes FETCH_HEAD in the worktree it ran in
    heads = [common / "FETCH_HEAD", *common.glob("worktrees/*/FETCH_HEAD")]
    fetched = [x.stat().st_mtime for x in heads if x.is_file()]
    if not fetched:
        return "no fetch recorded"
    seconds = max(0.0, time.time() - max(fetched))
    for size, unit in ((86400, "days"), (3600, "hours")):
        if seconds >= size:
            return f"last fetch {int(seconds // size)} {unit} ago"
    return f"last fetch {int(seconds // 60)} minutes ago"


def _first(names: list[str]) -> str:
    return ", ".join(names[:8]) + (", ..." if len(names) > 8 else "")


def _queue_and_git(repo: Path, db_path: Path) -> Check | None:
    """Phases git shows as merged that the queue still has open. Local refs only, never a fetch,
    and only a warning: `bifrost reconcile` is what fixes it."""
    if not db_path.exists() or not (repo / ".git").exists():
        return None
    name, hint = "queue and git", "bifrost reconcile"
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            items = reconcile.report(con, repo)
        finally:
            con.close()
        age = _fetch_age(repo)
    except (sqlite3.Error, BifrostError, ValueError, OSError, IndexError) as e:  # old schema
        return Check(name, True, f"cannot compare: {e}"[:200], hint, warning=True)
    parts: list[str] = []
    if merged := [x.phase for x in items if x.proof is not None]:
        parts.append(f"{len(merged)} phase(s) merged in git, open in the queue: {_first(merged)}")
    unread = ("base_missing", "history_unreadable")
    if blind := [x.phase for x in items if x.reason in unread]:
        parts.append(f"cannot compare {len(blind)} phase(s), base unreadable: {_first(blind)}")
    if not parts:
        return Check(name, True, f"they agree ({age})")
    return Check(name, True, f"({age}) {'; '.join(parts)}", hint, warning=True)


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
    if compared := _queue_and_git(repo, db_path):
        v.append(compared)
    if exposed := _exposed_user_config():
        v.append(exposed)
    gate = _gate(repo, db_path)
    if gate.error:
        v.append(Check("gate policy", False, gate.error, "fix the config of the base"))
    elif gate.problems:
        v.append(Check("gate policy", True, "; ".join(gate.problems)[:200], warning=True))
    for c in detect(find):
        v.append(reg := registered(c, repo, runner))
        if gate.deadline_s is not None and reg.ok:
            v.append(_timeout_check(c, gate.deadline_s))
    return v


def _exposed_user_config() -> Check | None:
    """The user config says what may run unattended: only its owner should read or write it."""
    # here, not at the top: `bifrost.brain` imports this module
    from bifrost.brain.config import user_config_path

    path = user_config_path()
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    if not mode & 0o077:
        return None
    detail = f"mode {mode:04o}, open to group or others: chmod 600 {path}"
    return Check("user config", True, detail, warning=True)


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
