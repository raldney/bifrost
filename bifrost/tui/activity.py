"""Read-only live view of what agents are producing right now: worktree diffs/commits and log tails.

Pure Python (no Textual imports). Every git call is read-only with a tight timeout and every log
read seeks from the tail, so polling from a TUI worker thread stays fast and never alters state.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from bifrost import core, overview

GIT_TIMEOUT_S = 3.0
MAX_COMMITS = 10
MAX_CHANGED_FILES = 40
DEFAULT_LOG_LINES = 120
MAX_LOG_BYTES = 65_536

# Active phases worth inspecting live, ordered so phases being coded right now appear first.
_ACTIVE_ORDER = {
    "IN_PROGRESS": 0,
    "CHANGES_REQUESTED": 1,
    "IN_REVIEW": 2,
    "APPROVED": 3,
    "BLOCKED": 4,
    "PR_OPEN": 5,
}


@dataclass(frozen=True)
class WorktreeActivity:
    phase_id: str
    branch: str
    base_branch: str
    agent: str | None
    status: str
    worktree: Path | None
    exists: bool
    commits: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    branch_stat: str = ""
    uncommitted_stat: str = ""
    error: str | None = None

    @property
    def dirty_count(self) -> int:
        return len(self.changed_files)

    @property
    def summary_stat(self) -> str:
        parts: list[str] = []
        if self.branch_stat:
            parts.append(f"branch: {self.branch_stat}")
        if self.uncommitted_stat:
            parts.append(f"dirty: {self.uncommitted_stat}")
        elif self.changed_files:
            parts.append(f"dirty: {len(self.changed_files)} file(s)")
        return " · ".join(parts) if parts else "clean"


@dataclass(frozen=True)
class LogTail:
    source: str  # "runner" or "server"
    path: Path | None
    lines: tuple[str, ...] = ()
    mtime: float | None = None


@dataclass(frozen=True)
class LiveSnapshot:
    worktrees: tuple[WorktreeActivity, ...] = ()
    runner_log: LogTail = LogTail(source="runner", path=None)
    server_log: LogTail = LogTail(source="server", path=None)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _compare_ref(cwd: Path, base_branch: str, stacked_branch: str | None) -> str | None:
    candidates = (
        [f"refs/heads/{stacked_branch}", f"refs/remotes/origin/{stacked_branch}"]
        if stacked_branch
        else [f"refs/remotes/origin/{base_branch}", f"refs/heads/{base_branch}"]
    )
    for ref in candidates:
        res = _git(cwd, "rev-parse", "--verify", "--quiet", ref)
        if res is not None and res.returncode == 0:
            return ref
    return None


def inspect_worktree(
    *,
    phase_id: str,
    branch: str,
    base_branch: str,
    agent: str | None,
    status: str,
    worktree: Path | None,
    stacked_branch: str | None = None,
) -> WorktreeActivity:
    """Inspects a phase worktree on disk (git status, shortstat, recent commits)."""
    if worktree is None or not worktree.is_dir():
        return WorktreeActivity(
            phase_id=phase_id,
            branch=branch,
            base_branch=base_branch,
            agent=agent,
            status=status,
            worktree=worktree,
            exists=False,
        )

    porcelain = _git(worktree, "status", "--porcelain")
    if porcelain is None:
        return WorktreeActivity(
            phase_id=phase_id,
            branch=branch,
            base_branch=base_branch,
            agent=agent,
            status=status,
            worktree=worktree,
            exists=True,
            error="git status timed out or failed",
        )
    if porcelain.returncode != 0:
        return WorktreeActivity(
            phase_id=phase_id,
            branch=branch,
            base_branch=base_branch,
            agent=agent,
            status=status,
            worktree=worktree,
            exists=True,
            error=(porcelain.stderr or porcelain.stdout).strip() or "git status failed",
        )

    changed = tuple(line for line in porcelain.stdout.splitlines()[:MAX_CHANGED_FILES] if line)

    uncommitted = _git(worktree, "diff", "--shortstat", "HEAD")
    uncommitted_stat = (
        uncommitted.stdout.strip()
        if uncommitted is not None and uncommitted.returncode == 0
        else ""
    )

    ref = _compare_ref(worktree, base_branch, stacked_branch)
    commits: tuple[str, ...] = ()
    branch_stat = ""
    if ref is not None:
        log_res = _git(worktree, "log", "--oneline", f"-n{MAX_COMMITS}", f"{ref}..HEAD")
        if log_res is not None and log_res.returncode == 0:
            commits = tuple(line for line in log_res.stdout.splitlines() if line)
        stat_res = _git(worktree, "diff", "--shortstat", f"{ref}...HEAD")
        if stat_res is not None and stat_res.returncode == 0:
            branch_stat = stat_res.stdout.strip()

    return WorktreeActivity(
        phase_id=phase_id,
        branch=branch,
        base_branch=base_branch,
        agent=agent,
        status=status,
        worktree=worktree,
        exists=True,
        commits=commits,
        changed_files=changed,
        branch_stat=branch_stat,
        uncommitted_stat=uncommitted_stat,
    )


def _resolve_worktree(repo: Path | None, stored: str | None, branch: str) -> Path | None:
    if stored:
        p = Path(stored)
        if p.is_dir():
            return p
    if repo is not None:
        candidate = repo / ".claude" / "worktrees" / branch.replace("/", "-")
        if candidate.is_dir():
            return candidate
    return Path(stored) if stored else None


def _stacked_branch(con: sqlite3.Connection, row: sqlite3.Row) -> str | None:
    keys = row.keys()
    parent_id = row["stacked_on"] if "stacked_on" in keys else None
    if not parent_id:
        return None
    parent = con.execute(
        "SELECT branch, merged_sha, dropped_at FROM phases WHERE id=?", (parent_id,)
    ).fetchone()
    if parent is None or parent["merged_sha"] or parent["dropped_at"] is not None:
        return None
    return str(parent["branch"])


def phase_worktree(project: overview.Project, phase_id: str) -> WorktreeActivity | None:
    """Returns live worktree activity for a single phase, or None if the DB/phase is unavailable."""
    if not project.has_db:
        return None
    try:
        con = overview.open_read_only(project.db)
    except (OSError, sqlite3.Error):
        return None
    try:
        row = con.execute("SELECT * FROM phases WHERE id=?", (phase_id,)).fetchone()
        if row is None:
            return None
        status = core.phase_status(con, phase_id)
        wt = _resolve_worktree(project.repo, row["worktree"], row["branch"])
        stacked = _stacked_branch(con, row)
        return inspect_worktree(
            phase_id=phase_id,
            branch=str(row["branch"]),
            base_branch=str(row["base_branch"]),
            agent=row["claimed_by"],
            status=status,
            worktree=wt,
            stacked_branch=stacked,
        )
    except sqlite3.Error:
        return None
    finally:
        con.close()


def tail_file(
    path: Path, *, max_lines: int = DEFAULT_LOG_LINES, max_bytes: int = MAX_LOG_BYTES
) -> tuple[str, ...]:
    """Reads the last `max_lines` lines from `path` without loading the whole file."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            raw = fh.read()
    except OSError:
        return ()
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # drop partial first line after seek
    return tuple(lines[-max_lines:])


def _read_log(source: str, path: Path | None, *, max_lines: int) -> LogTail:
    if path is None or not path.is_file():
        return LogTail(source=source, path=path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return LogTail(source=source, path=path)
    return LogTail(
        source=source, path=path, lines=tail_file(path, max_lines=max_lines), mtime=mtime
    )


def latest_runner_log(state_dir: Path) -> Path | None:
    """Returns the newest `factory/logs/*.log` file under `state_dir`, or None."""
    logs_dir = state_dir / "factory" / "logs"
    if not logs_dir.is_dir():
        return None
    best: tuple[float, Path] | None = None
    try:
        for entry in logs_dir.iterdir():
            if not entry.is_file() or entry.suffix != ".log":
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, entry)
    except OSError:
        return None
    return best[1] if best is not None else None


def read_live(project: overview.Project, *, log_lines: int = DEFAULT_LOG_LINES) -> LiveSnapshot:
    """Captures active phase worktrees plus live tails of runner and MCP server logs."""
    state_dir = project.db.parent
    runner = _read_log("runner", latest_runner_log(state_dir), max_lines=log_lines)
    server = _read_log("server", state_dir / "server.log", max_lines=log_lines)
    if not project.has_db:
        return LiveSnapshot(worktrees=(), runner_log=runner, server_log=server)

    worktrees: list[tuple[int, str, WorktreeActivity]] = []
    try:
        con = overview.open_read_only(project.db)
    except (OSError, sqlite3.Error):
        return LiveSnapshot(worktrees=(), runner_log=runner, server_log=server)
    try:
        rows = con.execute("SELECT * FROM phases ORDER BY priority, id").fetchall()
        for row in rows:
            pid = str(row["id"])
            status = core.phase_status(con, pid)
            rank = _ACTIVE_ORDER.get(status)
            if rank is None:
                continue
            wt_path = _resolve_worktree(project.repo, row["worktree"], row["branch"])
            stacked = _stacked_branch(con, row)
            act = inspect_worktree(
                phase_id=pid,
                branch=str(row["branch"]),
                base_branch=str(row["base_branch"]),
                agent=row["claimed_by"],
                status=status,
                worktree=wt_path,
                stacked_branch=stacked,
            )
            worktrees.append((rank, pid, act))
    except sqlite3.Error:
        pass
    finally:
        con.close()

    worktrees.sort(key=lambda item: (item[0], item[1]))
    return LiveSnapshot(
        worktrees=tuple(item[2] for item in worktrees),
        runner_log=runner,
        server_log=server,
    )


def format_worktree_section(wt: WorktreeActivity | None) -> str:
    """Formats live worktree status for PhaseScreen and Live tab detail panes."""
    if wt is None:
        return ""
    lines = ["", "live worktree"]
    if not wt.exists:
        where = str(wt.worktree) if wt.worktree else "not created yet"
        lines.append(f"  worktree: {where}")
        return "\n".join(lines)
    lines.append(f"  path: {wt.worktree}")
    if wt.error:
        lines.append(f"  error: {wt.error}")
        return "\n".join(lines)
    lines.append(f"  diff: {wt.summary_stat}")
    if wt.changed_files:
        lines.append(f"  uncommitted ({len(wt.changed_files)}):")
        lines.extend(f"    {entry}" for entry in wt.changed_files[:15])
        if len(wt.changed_files) > 15:
            lines.append(f"    ... +{len(wt.changed_files) - 15} more")
    if wt.commits:
        lines.append(f"  commits ({len(wt.commits)}):")
        lines.extend(f"    {commit}" for commit in wt.commits[:8])
    return "\n".join(lines)
