"""The MCP clients of a project, for the TUI: which ones are installed, which have bifrost
registered, and the connect and disconnect the owner asks for. No Textual.

The checks and the two actions are the ones of `bifrost doctor`, `bifrost connect` and
`bifrost disconnect` (`bifrost.connect`): each client's own command line is run. The runner here
prints nothing (the terminal is the TUI's), gives the client no stdin and gives up after
`CHECK_TIMEOUT_S`, so a client that hangs or asks a question cannot hold the screen.
"""

import re
import shutil
import subprocess
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from bifrost import connect
from bifrost.errors import BifrostError
from bifrost.tui.actions import Done, Preview

CHECK_TIMEOUT_S = 30
# The name a person knows each client by, next to the command bifrost runs.
LABELS = {"claude": "Claude Code", "gemini": "Gemini CLI", "codex": "Codex (GPT)"}
# These keep ONE registration for the whole machine: connecting a repository replaces the last.
MACHINE_WIDE = frozenset({"agy", "gemini", "codex", "opencode"})
_SHOWS_ITS_CONFIG = ("claude", "codex")  # `mcp get` prints the saved command and environment
_SAVED_AGENT = re.compile(r"BIFROST_AGENT=([A-Za-z0-9._-]+)")
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

CONNECTED = "connected"
NOT_CONNECTED = "not connected"
NOT_INSTALLED = "not installed"


@dataclass(frozen=True)
class ClientRow:
    """One client as the tab shows it. `agent` is the id `connect` proposes for it."""

    client: str
    installed: bool
    registered: bool
    detail: str
    agent: str

    @property
    def state(self) -> str:
        if not self.installed:
            return NOT_INSTALLED
        return CONNECTED if self.registered else NOT_CONNECTED

    @property
    def label(self) -> str:
        name = LABELS.get(self.client)
        return f"{self.client} · {name}" if name else self.client


def which(name: str) -> str | None:
    return shutil.which(name)


def quiet_runner(cmd: Sequence[str], cwd: Path | None = None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            list(cmd),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=CHECK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return 1, f"`{' '.join(cmd[:3])}` did not answer in {CHECK_TIMEOUT_S} s"
    except OSError as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def read(
    repo: Path,
    *,
    runner: connect.Runner = quiet_runner,
    lookup: connect.Lookup | None = None,
) -> tuple[ClientRow, ...]:
    """Every client bifrost knows, in `connect.CLIENTS` order. The installed ones are asked, at
    the same time, whether bifrost is registered in them for `repo`."""
    find = lookup or which

    def one(client: str) -> ClientRow:
        agent = connect.DEFAULT_ID[client]
        if not find(client):
            return ClientRow(client, False, False, "", agent)
        if client in _SHOWS_ITS_CONFIG:
            return _shown(client, repo, runner)
        check = connect.registered(client, repo, runner)
        detail = "" if check.detail in ("registered", "not registered") else check.detail
        if check.ok and client in ("agy", "gemini"):
            detail = "registered on this machine; the client does not show for which repository"
        return ClientRow(client, True, check.ok, detail, agent)

    with ThreadPoolExecutor(max_workers=len(connect.CLIENTS)) as pool:
        return tuple(pool.map(one, connect.CLIENTS))


def _shown(client: str, repo: Path, runner: connect.Runner) -> ClientRow:
    """Claude Code and Codex print the saved registration: the repository and the agent id are
    read from it, so one that points to another repository does not count as connected here."""
    agent = connect.DEFAULT_ID[client]
    rc, output = runner([client, "mcp", "get", connect.NAME], connect.client_cwd(client, repo))
    if rc != 0:
        return ClientRow(client, True, False, "", agent)
    saved = _SAVED_AGENT.search(output)
    if saved:
        agent = saved.group(1)
    if f"BIFROST_REPO={repo}" not in output:
        return ClientRow(client, True, False, "registered for another repository", agent)
    if "disabled" in output.lower():
        return ClientRow(client, True, False, "registered, but DISABLED in the client", agent)
    return ClientRow(client, True, True, f"as {agent}", agent)


def agent_error(text: str) -> str | None:
    """Why this agent id cannot be used, or None."""
    agent = text.strip()
    if not agent:
        return "the agent id is required"
    if not _AGENT_ID.fullmatch(agent):
        return "the agent id takes letters, digits, '.', '_' and '-' (for example claude-1)"
    return None


def connect_preview(repo: Path, client: str, agent: str) -> Preview:
    effect = (
        f"registers bifrost in {client} for {repo}, as agent {agent.strip() or '?'}: a session "
        f"of {client} then gets bifrost's tools. A registration already there is replaced."
    )
    if client in MACHINE_WIDE:
        effect += (
            f" {client} keeps one registration for the whole machine: it stops pointing to any "
            "other repository."
        )
    command = f"bifrost --repo {repo} connect --client {client} --agent {agent.strip()}"
    return Preview(effect, command)


def disconnect_preview(repo: Path, client: str) -> Preview:
    effect = f"removes bifrost's registration from {client}; its sessions lose bifrost's tools"
    if client in MACHINE_WIDE:
        effect += f" ({client} has one registration for the whole machine: it is the one removed)"
    return Preview(effect, f"bifrost --repo {repo} disconnect --client {client}")


def connect_client(
    repo: Path,
    client: str,
    agent: str,
    *,
    runner: connect.Runner = quiet_runner,
    lookup: connect.Lookup | None = None,
) -> Done:
    result = connect.connect(
        repo, [client], agent=agent, runner=runner, lookup=lookup or which, force=True
    )[0]
    if result.action != "connected":
        raise BifrostError(f"{client}: {result.detail or result.action}")
    return Done(f"{client} connected to {repo.name} as {agent}", frozenset())


def disconnect_client(
    repo: Path,
    client: str,
    *,
    runner: connect.Runner = quiet_runner,
    lookup: connect.Lookup | None = None,
) -> Done:
    result = connect.disconnect(repo, [client], runner=runner, lookup=lookup or which)[0]
    if result.action == "removed":
        return Done(f"{client} disconnected", frozenset())
    if result.action == "not_registered":
        return Done(f"{client} had no registration to remove", frozenset())
    raise BifrostError(f"{client}: {result.detail or result.action}")
