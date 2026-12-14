"""Second brain vault lock and surgical git auto-commit. Stdlib only.

`commit_targets` never raises: the note is already on disk when it runs, so every git problem
becomes `(False, commit_warning)`."""

import fcntl
import os
import subprocess
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from bifrost.errors import BifrostError

LOCK_TIMEOUT_S = 5.0
LOCK_POLL_S = 0.05
GIT_TIMEOUT_S = 5
_STATE_MARKERS = (
    "MERGE_HEAD", "REBASE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "BISECT_LOG",
)  # fmt: skip
_HARDEN = (
    "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null",
)  # fmt: skip
_FALLBACK_IDENTITY = ("-c", "user.name=bifrost", "-c", "user.email=bifrost@local")


# ------------------------------------------------------------------ vault.lock


def _open_lock(vault: Path) -> int:
    brain_dir = vault / ".brain"
    if brain_dir.is_symlink():
        raise BifrostError("vault .brain is a symlink", code="BRAIN_PATH_UNSAFE")
    brain_dir.mkdir(mode=0o700, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(brain_dir / "vault.lock", flags, 0o600)


@contextmanager
def vault_lock(vault: Path, timeout_s: float = LOCK_TIMEOUT_S) -> Generator[None]:
    """Exclusive cross-process lock; polls `LOCK_NB` every 50 ms (monotonic, no SIGALRM)."""
    fd = _open_lock(vault)
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BifrostError(
                        f"vault is busy: lock not acquired within {timeout_s:g}s",
                        code="BRAIN_LOCK_TIMEOUT",
                    ) from None
                time.sleep(LOCK_POLL_S)
        yield
    finally:
        os.close(fd)


@contextmanager
def try_lock(vault: Path) -> Generator[bool]:
    """Single `LOCK_NB` attempt for background work (reindex); yields whether it was acquired."""
    fd = _open_lock(vault)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


# ------------------------------------------------------------------ git plumbing


def _git(vault: Path, *args: str, identity: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    cmd = ["git", "-C", str(vault), *_HARDEN, *identity, *args]
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT_S, env=env,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(cmd, 124, "", f"{type(e).__name__}")


def _lines(done: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in done.stdout.splitlines() if line]


def _identity(vault: Path) -> tuple[str, ...]:
    if all(_git(vault, "config", key).returncode == 0 for key in ("user.name", "user.email")):
        return ()
    return _FALLBACK_IDENTITY


def _preflight(vault: Path, targets: Sequence[str]) -> str:
    """Empty string when a surgical commit is safe, otherwise the reason it is not."""
    found = _git(vault, "rev-parse", "--git-dir")
    if found.returncode != 0:
        return "not a git repository"
    git_dir = vault / found.stdout.strip()
    busy = [m for m in _STATE_MARKERS if (git_dir / m).exists()]
    if busy:
        return f"git operation in progress ({busy[0]})"
    if _git(vault, "ls-files", "-u").stdout.strip():
        return "unmerged files in the vault"
    if _git(vault, "symbolic-ref", "-q", "HEAD").returncode != 0:
        return "detached HEAD"
    if _lines(_git(vault, "diff", "--cached", "--name-only", "--", *targets)):
        return "a target is already staged"
    return ""


def _has_head(vault: Path) -> bool:
    return _git(vault, "rev-parse", "--verify", "-q", "HEAD").returncode == 0


def _commit(vault: Path, message: str, targets: Sequence[str]) -> bool:
    identity = _identity(vault)
    if _has_head(vault):
        if _git(vault, "add", "-N", "--", *targets).returncode != 0:
            return False
        done = _git(vault, "commit", "--only", "--no-verify", "-m", message, "--", *targets,
                    identity=identity)  # fmt: skip
        return done.returncode == 0
    if _lines(_git(vault, "diff", "--cached", "--name-only")):
        return False
    if _git(vault, "add", "--", *targets).returncode != 0:
        return False
    return _git(vault, "commit", "--no-verify", "-m", message, identity=identity).returncode == 0


def commit_targets(
    vault: Path, project: str, kind: str, title: str, targets: Sequence[str]
) -> tuple[bool, str]:
    """Commit exactly `targets` (new vault-relative files); `(committed, commit_warning)`."""
    reason = _preflight(vault, targets)
    if reason:
        return False, f"auto-commit skipped: {reason}; note saved but not committed"
    if _commit(vault, f"journal({project}): {kind} - {title}", targets):
        return True, ""
    _git(vault, "reset", "-q", "--", *targets)
    return False, "auto-commit failed (git error or timeout); note saved but not committed"


def untracked(vault: Path, rels: Sequence[str]) -> list[str]:
    """The subset of `rels` that exists on disk and git does not track yet."""
    tracked = set(_lines(_git(vault, "ls-files", "--", *rels)))
    return [r for r in rels if r not in tracked and (vault / r).is_file()]


def _unstage(vault: Path, targets: Sequence[str]) -> None:
    _git(vault, "reset", "-q", "--", *targets)


def commit_rename(vault: Path, message: str, old: str, new: str) -> bool:
    """Commits a move as ONE commit: `old` is deleted when it is tracked (an inbox note that was
    never committed contributes nothing), `new` is added. `False` means nothing was committed and
    both paths are back to their state in HEAD; the caller undoes the files."""
    targets = [old, new]
    if _preflight(vault, targets) or not _has_head(vault):
        return False
    paths = targets if _lines(_git(vault, "ls-files", "--", old)) else [new]
    identity = _identity(vault)
    try:
        staged_ok = _git(vault, "add", "-A", "--", *paths).returncode == 0
        done = staged_ok and _git(
            vault, "commit", "--only", "--no-verify", "-m", message, "--", *paths,
            identity=identity,
        ).returncode == 0  # fmt: skip
    except BaseException:
        _unstage(vault, targets)
        raise
    if not done:
        _unstage(vault, targets)
    return done


# ------------------------------------------------------------------ upstream (read-only)


@dataclass(frozen=True)
class Upstream:
    remote: bool
    tracking: bool
    unpushed: int
    oldest_ts: float | None


def upstream_state(vault: Path) -> Upstream:
    """Remote and upstream presence plus the commits not yet on `@{u}`. Read-only: never pushes."""
    if not _lines(_git(vault, "remote")):
        return Upstream(remote=False, tracking=False, unpushed=0, oldest_ts=None)
    if _git(vault, "rev-parse", "--verify", "-q", "@{u}").returncode != 0:
        return Upstream(remote=True, tracking=False, unpushed=0, oldest_ts=None)
    stamps = [int(s) for s in _lines(_git(vault, "log", "--format=%ct", "@{u}..HEAD"))]
    oldest = float(min(stamps)) if stamps else None
    return Upstream(remote=True, tracking=True, unpushed=len(stamps), oldest_ts=oldest)
