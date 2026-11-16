"""`bifrost migrate`: carries a repository over from the old names of the tool.

Two renames moved everything the tool keeps outside its own code. The first one, `ponte` to
`bifrost`: the state directory, the repository's config directory, the pre-commit hook and the MCP
registrations. The second one, Portuguese to English: the `.bifrost/` mirror files, the plan-table
markers and the server log. Each step is idempotent and never overwrites data: when both the old
and the new exist, it stops at a warning and leaves the choice to the owner. Config keys are not
rewritten (the old ones are still read; `bifrost doctor` points at them).
"""

import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bifrost import connect, core, guard

LEGACY = "ponte"
_LEGACY_DIR = Path(f".{LEGACY}")
_NEW_DIR = Path(".bifrost")
# `<!-- ponte:fila:inicio -->` and `<!-- bifrost:fila:inicio -->` (and `fim`) become
# `<!-- bifrost:queue:start -->` and `<!-- bifrost:queue:end -->`.
_LEGACY_MARKER = rf"(?:{LEGACY}|bifrost):fila:(inicio|fim)"
_LEGACY_MARKER_ERE = rf"({LEGACY}|bifrost):fila:(inicio|fim)"  # for `git grep -E`
_MARKER_WORDS = {"inicio": "start", "fim": "end"}
# (old, new) names inside `.bifrost/`
_MIRROR_FILES = (("estado.jsonl", "state.jsonl"), ("memoria.jsonl", "memory.jsonl"))
_OLD_LOG, _NEW_LOG = "servidor.log", "server.log"
# The old name as a whole word (`mcp__ponte__x` counts; `ponteiro` and `apontei` do not).
_LEGACY_WORD = rf"(^|[^[:alpha:]]){LEGACY}([^[:alpha:]]|$)"
_LEGACY_AGENT = re.compile(r"PONTE_AGENT[=:]\s*[\"']?([\w.-]+)")
_LEGACY_REPO = re.compile(r"PONTE_REPO[=:]\s*[\"']?([^\s\"',]+)")


@dataclass(frozen=True, slots=True)
class Step:
    name: str
    action: str  # migrated | simulated | nothing | warning | failed
    detail: str = ""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def legacy_state(repo: Path) -> Path:
    """The repository's state directory under the old name."""
    new = core.state_path(repo).parent
    return new.parent.with_name(LEGACY) / new.name


def _phases(db: Path) -> int:
    if not db.is_file():
        return 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return int(con.execute("SELECT count(*) FROM phases").fetchone()[0])
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def _migrate_state(repo: Path, simulate: bool) -> Step:
    name = "state"
    source, destination = legacy_state(repo), core.state_path(repo).parent
    if not source.is_dir():
        return Step(name, "nothing", f"no {source}")
    if destination.exists() and _phases(destination / "state.db") > 0:
        return Step(
            name,
            "warning",
            f"both {source} and {destination} hold phases; nothing was moved. "
            "Keep one of them by hand",
        )
    if simulate:
        return Step(name, "simulated", f"{source} -> {destination}")
    extra = ""
    if destination.exists():  # an empty database created by a command run before the migration
        stored = destination.with_name(f"{destination.name}.empty-{int(time.time())}")
        destination.rename(stored)
        extra = f" (the empty {destination.name} was kept as {stored.name})"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))
    if not any(source.parent.iterdir()):
        source.parent.rmdir()
    return Step(name, "migrated", f"{source} -> {destination}{extra}")


def _migrate_config(repo: Path, simulate: bool) -> Step:
    name = "config directory"
    source, destination = repo / _LEGACY_DIR, repo / _NEW_DIR
    if not source.is_dir():
        return Step(name, "nothing", f"no {_LEGACY_DIR}/")
    if destination.exists():
        return Step(
            name,
            "warning",
            f"both {_LEGACY_DIR}/ and {_NEW_DIR}/ exist; nothing was moved. Merge them by hand",
        )
    versioned = bool(_git(repo, "ls-files", "--", str(_LEGACY_DIR)).stdout.strip())
    if simulate:
        return Step(name, "simulated", f"{_LEGACY_DIR}/ -> {_NEW_DIR}/")
    if versioned:
        r = _git(repo, "mv", str(_LEGACY_DIR), str(_NEW_DIR))
        if r.returncode != 0:
            return Step(name, "failed", r.stderr.strip()[:200])
        return Step(name, "migrated", f"{_LEGACY_DIR}/ -> {_NEW_DIR}/ (staged: commit it)")
    source.rename(destination)
    return Step(name, "migrated", f"{_LEGACY_DIR}/ -> {_NEW_DIR}/")


def _migrate_file(repo: Path, old: str, new: str, simulate: bool) -> Step:
    """Renames `.bifrost/<old>` to `.bifrost/<new>` (`git mv` when it is tracked)."""
    source, destination = repo / _NEW_DIR / old, repo / _NEW_DIR / new
    if not source.is_file():
        return Step(new, "nothing", f"no {_NEW_DIR}/{old}")
    if destination.exists():
        return Step(
            new,
            "warning",
            f"both {_NEW_DIR}/{old} and {_NEW_DIR}/{new} exist; nothing was moved. "
            "Merge them by hand",
        )
    if simulate:
        return Step(new, "simulated", f"{_NEW_DIR}/{old} -> {_NEW_DIR}/{new}")
    if _git(repo, "ls-files", "--", str(source.relative_to(repo))).stdout.strip():
        r = _git(repo, "mv", str(source.relative_to(repo)), str(destination.relative_to(repo)))
        if r.returncode != 0:
            return Step(new, "failed", r.stderr.strip()[:200])
        return Step(new, "migrated", f"{_NEW_DIR}/{old} -> {_NEW_DIR}/{new} (staged: commit it)")
    source.rename(destination)
    return Step(new, "migrated", f"{_NEW_DIR}/{old} -> {_NEW_DIR}/{new}")


def _migrate_state_file(repo: Path, simulate: bool) -> Step:
    return _migrate_file(repo, *_MIRROR_FILES[0], simulate)


def _migrate_memory_file(repo: Path, simulate: bool) -> Step:
    return _migrate_file(repo, *_MIRROR_FILES[1], simulate)


def _migrate_log(repo: Path, simulate: bool) -> Step:
    name = "server log"
    folder = core.state_path(repo).parent
    source, destination = folder / _OLD_LOG, folder / _NEW_LOG
    if not source.is_file():
        return Step(name, "nothing", f"no {source}")
    if destination.exists():
        return Step(
            name, "warning", f"both {_OLD_LOG} and {_NEW_LOG} exist in {folder}; nothing was moved"
        )
    if simulate:
        return Step(name, "simulated", f"{source} -> {destination}")
    source.rename(destination)
    return Step(name, "migrated", f"{_OLD_LOG} -> {_NEW_LOG}")


def _migrate_markers(repo: Path, simulate: bool) -> Step:
    name = "plan markers"
    r = _git(repo, "grep", "-l", "-z", "-I", "-E", _LEGACY_MARKER_ERE)
    files = [a for a in r.stdout.split("\0") if a]
    if not files:
        return Step(name, "nothing", "no old queue marker in tracked files")
    listing = ", ".join(files[:5]) + (" ..." if len(files) > 5 else "")
    if simulate:
        return Step(name, "simulated", listing)
    for a in files:
        file = repo / a
        text = file.read_text(encoding="utf-8")
        file.write_text(
            re.sub(_LEGACY_MARKER, lambda m: f"bifrost:queue:{_MARKER_WORDS[m[1]]}", text),
            encoding="utf-8",
        )
    return Step(name, "migrated", f"{listing} (not staged: review and commit)")


def _migrate_hook(repo: Path, simulate: bool) -> Step:
    name = "pre-commit hook"
    r = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    hook = Path(r.stdout.strip()) / "pre-commit" if r.returncode == 0 else None
    if hook is None or not hook.is_file():
        return Step(name, "nothing", "no pre-commit hook")
    if guard.LEGACY_MARK not in hook.read_text(encoding="utf-8", errors="replace"):
        return Step(name, "nothing", "not a hook of the old name")
    if simulate:
        return Step(name, "simulated", f"rewrites {hook}")
    guard.install_hook(repo)
    return Step(name, "migrated", str(hook))


def _legacy_registration(
    client: str, repo: Path, runner: connect.Runner
) -> tuple[bool, str | None, str | None]:
    """(registered under the old name, its agent, its repository). The last two only when the
    client shows them."""
    if client == "opencode":
        try:
            entry: dict[str, Any] = (
                connect.read_opencode(connect.opencode_file()).get("mcp", {}).get(LEGACY) or {}
            )
        except ValueError:
            return False, None, None
        env: dict[str, Any] = entry.get("environment", {})
        return bool(entry), env.get("PONTE_AGENT"), env.get("PONTE_REPO")
    show = client in ("claude", "codex")  # the others only list all the servers
    cmd = [client, "mcp", "get", LEGACY] if show else [client, "mcp", "list"]
    rc, output = runner(cmd, connect.client_cwd(client, repo))
    if rc != 0 or not (show or re.search(rf"\b{LEGACY}\b", output)):
        return False, None, None
    agent, target = _LEGACY_AGENT.search(output), _LEGACY_REPO.search(output)
    return True, agent and agent.group(1), target and target.group(1)


def _migrate_client(
    client: str,
    repo: Path,
    simulate: bool,
    runner: connect.Runner,
    lookup: connect.Lookup | None,
) -> Step:
    name = f"{client}: registration"
    found, agent, target = _legacy_registration(client, repo, runner)
    if not found:
        return Step(name, "nothing", f"no `{LEGACY}` registration")
    if target and Path(target).resolve() != repo:
        return Step(
            name, "warning", f"the `{LEGACY}` registration points to {target}; run `migrate` there"
        )
    who = agent or connect.DEFAULT_ID[client]
    if simulate:
        return Step(name, "simulated", f"removes `{LEGACY}`, registers `bifrost` as agent {who}")
    new = connect.connect(repo, [client], agent=who, runner=runner, lookup=lookup, force=True)[0]
    if new.action != "connected":
        return Step(name, "failed", f"`{LEGACY}` kept; registering `bifrost` failed: {new.detail}")
    connect.disconnect(repo, [client], runner=runner, lookup=lookup, name=LEGACY)
    return Step(name, "migrated", f"`{LEGACY}` removed, `bifrost` registered as agent {who}")


def _leftovers(repo: Path) -> list[Step]:
    """What the migration does not rewrite: it only points at it."""
    steps: list[Step] = []
    r = _git(repo, "grep", "-l", "-z", "-I", "-i", "-E", _LEGACY_WORD)
    files = [a for a in r.stdout.split("\0") if a]
    if files:
        listing = ", ".join(files[:5]) + (" ..." if len(files) > 5 else "")
        steps.append(
            Step(
                "mentions",
                "warning",
                f"{len(files)} tracked file(s) still say `{LEGACY}` ({listing}): tool names such "
                f"as `mcp__{LEGACY}__*`, commands and env vars in docs and settings are yours "
                "to rewrite",
            )
        )
    variables = sorted(v for v in os.environ if v.startswith("PONTE_"))
    if variables:
        steps.append(
            Step(
                "environment",
                "warning",
                f"{', '.join(variables)} set in this shell: the new names start with BIFROST_",
            )
        )
    return steps


def pending(repo: Path) -> list[str]:
    """What is still under the old name, without touching anything nor calling a client (the
    `doctor` check)."""
    findings: list[str] = []
    if legacy_state(repo).is_dir():
        findings.append(str(legacy_state(repo)))
    if (repo / _LEGACY_DIR).is_dir():
        findings.append(f"{_LEGACY_DIR}/")
    for old, new in _MIRROR_FILES:
        if _migrate_file(repo, old, new, simulate=True).action in ("simulated", "warning"):
            findings.append(f"{_NEW_DIR}/{old}")
    if _migrate_log(repo, simulate=True).action in ("simulated", "warning"):
        findings.append(_OLD_LOG)
    if _migrate_hook(repo, simulate=True).action == "simulated":
        findings.append("pre-commit hook")
    if _migrate_markers(repo, simulate=True).action == "simulated":
        findings.append("plan markers")
    return findings


def migrate(
    repo: Path,
    *,
    simulate: bool = False,
    runner: connect.Runner = connect.real_runner,
    lookup: connect.Lookup | None = None,
) -> list[Step]:
    """Runs every step for `repo` (the main checkout). With `simulate`, only reports."""
    stages: list[Callable[[Path, bool], Step]] = [
        _migrate_state,
        _migrate_config,
        _migrate_state_file,
        _migrate_memory_file,
        _migrate_log,
        _migrate_markers,
        _migrate_hook,
    ]
    steps = [stage(repo, simulate) for stage in stages]
    steps += [_migrate_client(c, repo, simulate, runner, lookup) for c in connect.detect(lookup)]
    return steps + _leftovers(repo)
