"""The config a phase is judged by: the one of its base, which the phase cannot edit.

Read from `origin/<base>`; from the local `<base>` only when `origin` does not have that branch.
When the base commit has no config file, the one of the main checkout is used. Nothing is fetched.
A base that has the file but cannot be read or parsed is an error, never a fallback.

Returns the whole `Config`: the caller takes from it only the keys that are policy
(`[review_gate]`, `critical_paths`, `empty_touches`, `[merge].checks` and `after`).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bifrost import config
from bifrost.errors import BifrostError

_REFS: tuple[tuple[Literal["origin", "local"], str], ...] = (
    # full names: a local branch or tag called `origin/<base>` must not take the remote's place
    ("origin", "refs/remotes/origin/"),
    ("local", "refs/heads/"),
)
_REGULAR_MODES = (b"100644", b"100755")


@dataclass(frozen=True)
class Policy:
    config: config.Config
    source: Literal["origin", "local", "checkout"]
    ref: str | None = None  # the base ref it was read from; None for the main checkout
    commit: str | None = None  # the commit of that ref


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "--no-replace-objects", "-C", str(repo), *args]
    return subprocess.run(command, capture_output=True, check=False)


def _git(repo: Path, *args: str) -> bytes:
    r = _run(repo, *args)
    if r.returncode != 0:
        error = r.stderr.decode(errors="replace").strip()
        raise BifrostError(f"git {' '.join(args)} failed: {error}", code="GIT_FAILED")
    return r.stdout


def _base_commit(repo: Path, base: str) -> tuple[Literal["origin", "local"], str, str] | None:
    """(source, ref, commit) of the base, or None when neither ref exists."""
    for source, prefix in _REFS:
        ref = prefix + base
        r = _run(repo, "show-ref", "--verify", "--quiet", ref)
        if r.returncode == 0:
            commit = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
            return source, ref, commit
        if r.returncode != 1:  # 1 = no such ref; anything else is not an answer
            _git(repo, "show-ref", "--verify", ref)
    return None


def _committed_config(repo: Path, commit: str, name: str) -> config.Config | None:
    """The config stored in `commit`, or None when the commit has no such file."""
    path = config.FILE.as_posix()
    entry = _git(repo, "ls-tree", "-z", "--full-tree", commit, "--", path)
    if not entry:
        return None
    mode, _, oid = entry.split(b"\t", 1)[0].split(b" ")
    if mode not in _REGULAR_MODES:
        raise BifrostError(f"{name}: not a regular file", code="CONFIG_INVALID")
    content = _git(repo, "cat-file", "blob", oid.decode())
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as e:
        raise BifrostError(f"{name}: not UTF-8 ({e})", code="CONFIG_INVALID") from e
    return config.parse(text, name)


def _main_checkout(repo: Path) -> Path:
    """The first worktree git lists is the main one, whichever worktree `repo` is."""
    first = _git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0", 1)[0]
    return Path(first.removeprefix(b"worktree ").decode(errors="surrogateescape"))


def read(repo: Path, base: str) -> Policy:
    """The policy for a phase on `base` (a branch name). `repo` is any checkout of the repository.

    Refuses with `CONFIG_INVALID` (bad file) or `GIT_FAILED` (the base could not be read)."""
    main = _main_checkout(repo)
    found = _base_commit(repo, base)
    if found is not None:
        source, ref, commit = found
        committed = _committed_config(repo, commit, f"{ref}:{config.FILE.as_posix()}")
        if committed is not None:
            return Policy(committed, source, ref, commit)
    return Policy(config.load(main), "checkout")
