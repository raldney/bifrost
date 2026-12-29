"""`[factory]`: what may run unattended, one table per repository root in the user config (the
file `brain.config.user_config_path()` points to). Outside every repository on purpose: a branch
must not choose what runs on the owner's machine.

    [factory."/abs/repo"]
    timeout_s = 3600

    [factory."/abs/repo".impl]        # and .fix and .rev
    command = ["client", "--flag", "{phase}"]
    family = "claude"

No table for the repository means the runner is off. There is no default command."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from bifrost.brain.config import user_config_path
from bifrost.errors import BifrostError

ROLES = ("impl", "fix", "rev")
PLACEHOLDERS = ("phase", "review", "worktree", "agent")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")  # JSON in an argument is left alone

_LIMITS = {"timeout_s": 3600, "max_attempts": 3, "max_runs": 10, "log_keep": 50}
_KEYS = {*ROLES, *_LIMITS, "client_error_patterns", "client_error_exit_codes"}


@dataclass(frozen=True)
class Role:
    command: tuple[str, ...]  # program and arguments, never through a shell
    family: str


@dataclass(frozen=True)
class Factory:
    impl: Role
    fix: Role
    rev: Role
    timeout_s: int  # for each run
    max_attempts: int  # failed runs of a phase before it is parked
    max_runs: int  # processes one `bifrost run` may start
    log_keep: int  # run logs kept
    client_error_patterns: tuple[str, ...]  # regexes: the client failed, not the phase
    client_error_exit_codes: tuple[int, ...]


def _invalid(message: str) -> BifrostError:
    return BifrostError(f"{user_config_path()}: {message}", code="CONFIG_INVALID")


def _as_table(where: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    raise _invalid(f"{where} must be a table")


def _through(path: Path, repo: Path) -> bool:
    """Is absolute `path`, or any symbolic link followed on the way to it, inside `repo`? A branch
    could point a link kept there somewhere else."""
    left, here = list(reversed(path.parts[1:])), Path("/")
    for _ in range(1000):  # a cycle of links ends somewhere
        if here.is_relative_to(repo):
            return True
        if not left:
            return False
        here = here.parent if (part := left.pop()) == ".." else here / part
        if here.is_symlink() and not here.is_relative_to(repo):
            target = here.readlink()
            here = Path("/") if target.is_absolute() else here.parent
            left += reversed([p for p in target.parts if p != "/"])
    return True


def _program(where: str, program: str, repo: Path) -> None:
    """A bare name looked up in PATH, or an absolute path outside the repository. Anything else
    would let the files of a branch decide what runs."""
    absolute = Path(program).is_absolute()
    bare = "/" not in program and program.split() == [program]
    if PLACEHOLDER.search(program) or not (absolute or bare):
        raise _invalid(
            f"{where}: the program must be a name found in PATH or an absolute path, "
            f"without placeholders, got {program!r}"
        )
    if absolute and _through(Path(program), repo):
        raise _invalid(f"{where}: the program {program!r} is inside the repository")


def _command(where: str, value: Any, repo: Path) -> tuple[str, ...]:
    items = cast(list[Any], value) if isinstance(value, list) else []
    if not items or not all(isinstance(x, str) for x in items):
        raise _invalid(f"{where} must be a list of arguments, got {value!r}")
    command = tuple(str(x) for x in items)
    _program(where, command[0], repo)
    for argument in command:
        for name in PLACEHOLDER.findall(argument):
            if name not in PLACEHOLDERS:
                known = ", ".join(f"{{{p}}}" for p in PLACEHOLDERS)
                raise _invalid(f"{where}: unknown placeholder {{{name}}} (known: {known})")
    return command


def _role(where: str, value: Any, repo: Path) -> Role:
    table = _as_table(where, value)
    if unknown := sorted(set(table) - {"command", "family"}):
        raise _invalid(f"{where}: unknown key '{unknown[0]}'")
    family = table.get("family")
    if not isinstance(family, str) or not family.strip():
        raise _invalid(f"{where}.family must be a non-empty string")
    command = _command(f"{where}.command", table.get("command"), repo)
    return Role(command, family.strip().lower())  # as `core` compares families


def _limit(where: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _invalid(f"{where} must be an integer >= 1, got {value!r}")
    return value


def _list(where: str, value: Any) -> list[Any]:
    if isinstance(value, list):
        return cast(list[Any], value)
    raise _invalid(f"{where} must be a list, got {value!r}")


def _pattern(where: str, value: Any) -> str:
    if isinstance(value, str):
        try:
            if not re.compile(value).search(""):
                return value
        except re.error as e:
            raise _invalid(f"{where}: {value!r} is not a valid regex ({e})") from e
    raise _invalid(f"{where}: {value!r} must be a regex that does not match empty text")


def _exit_code(where: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 255:
        raise _invalid(f"{where}: {value!r} must be an exit code from 1 to 255")
    return value


def _factory(where: str, table: dict[str, Any], repo: Path) -> Factory:
    if unknown := sorted(set(table) - _KEYS):
        raise _invalid(f"{where}: unknown key '{unknown[0]}'")
    impl, fix, rev = (_role(f"{where}.{r}", table.get(r, {}), repo) for r in ROLES)
    limits = {k: _limit(f"{where}.{k}", table.get(k, v)) for k, v in _LIMITS.items()}
    key = f"{where}.client_error_patterns"
    patterns = _list(key, table.get("client_error_patterns", []))
    codes_key = f"{where}.client_error_exit_codes"
    codes = _list(codes_key, table.get("client_error_exit_codes", []))
    return Factory(
        impl=impl,
        fix=fix,
        rev=rev,
        client_error_patterns=tuple(_pattern(key, p) for p in patterns),
        client_error_exit_codes=tuple(_exit_code(codes_key, c) for c in codes),
        **limits,
    )


def _entries(tables: dict[str, Any]) -> dict[Path, tuple[str, dict[str, Any]]]:
    """`[factory."<root>"]` by resolved root. A key that is not an absolute path is an error: a
    table written without the root must not read as "off"."""
    found: dict[Path, tuple[str, dict[str, Any]]] = {}
    for key, value in tables.items():
        where = f'[factory."{key}"]'
        if not Path(key).expanduser().is_absolute():
            raise _invalid(f"{where}: the key must be the absolute root of a repository")
        root = Path(key).expanduser().resolve()
        if root in found:
            raise _invalid(f"{where} and {found[root][0]} are the same repository")
        found[root] = where, _as_table(where, value)
    return found


def load(repo: Path) -> Factory | None:
    """The factory of the repository rooted at `repo`, or None when the owner declared none."""
    path, repo = user_config_path(), repo.resolve()
    if not path.exists():
        return None
    if _through(path.absolute(), repo):
        raise _invalid("this file is inside the repository, where a branch could change it")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # invalid TOML and invalid UTF-8 are ValueError
        raise _invalid(f"cannot be read ({e})") from e
    entry = _entries(_as_table("[factory]", raw.get("factory", {}))).get(repo)
    return None if entry is None else _factory(*entry, repo)
