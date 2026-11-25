"""Trusted user config for the second brain: `$XDG_CONFIG_HOME/bifrost/config.toml`.

Never read from the repository: a cloned repo must not be able to redirect another project's diary.
"""

import os
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from bifrost.errors import BifrostError

_BRAIN_HEADER = re.compile(r"\s*\[brain\]\s*(?:#.*)?")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
_BRAIN_KEYS = {
    "vault_path",
    "auto_commit",
    "allow_cross_project_recall",
    "recent_in_prime",
    "projects",
}


@dataclass(frozen=True)
class BrainConfig:
    vault_path: Path | None = None
    auto_commit: bool = True
    allow_cross_project_recall: bool = False
    recent_in_prime: int = 5
    projects: dict[str, str] = field(default_factory=lambda: {})


def _invalid(message: str) -> BifrostError:
    return BifrostError(message, code="BRAIN_CONFIG_INVALID")


def user_config_path() -> Path:
    override = os.environ.get("BIFROST_USER_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "bifrost" / "config.toml"


def _read_table() -> dict[str, Any]:
    path = user_config_path()
    if not path.exists():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise _invalid(f"{path} is not valid TOML: {e}") from e


def _typed(table: dict[str, Any], key: str, kind: type, default: Any) -> Any:
    value = table.get(key, default)
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise _invalid(f"[brain].{key} must be {kind.__name__}")
    return value


def _parse_projects(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise _invalid("[brain.projects] must be a table")
    out: dict[str, str] = {}
    for key, slug in cast(dict[Any, Any], raw).items():
        if not isinstance(key, str) or not Path(key).expanduser().is_absolute():
            raise _invalid("[brain.projects] keys must be absolute repo roots")
        if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug):
            raise _invalid(f"[brain.projects] slug for {key} must match [a-z0-9][a-z0-9._-]*")
        out[str(Path(key).expanduser().resolve())] = slug
    return out


def load_config() -> BrainConfig:
    raw = _read_table().get("brain", {})
    if not isinstance(raw, dict):
        raise _invalid("[brain] must be a table")
    table = cast(dict[str, Any], raw)
    unknown = set(table) - _BRAIN_KEYS
    if unknown:
        raise _invalid(f"unknown [brain] keys: {', '.join(sorted(unknown))}")
    vault = _typed(table, "vault_path", str, "")
    recent = _typed(table, "recent_in_prime", int, 5)
    if recent < 0:
        raise _invalid("[brain].recent_in_prime must be >= 0")
    return BrainConfig(
        vault_path=Path(vault).expanduser() if vault else None,
        auto_commit=_typed(table, "auto_commit", bool, True),
        allow_cross_project_recall=_typed(table, "allow_cross_project_recall", bool, False),
        recent_in_prime=recent,
        projects=_parse_projects(table.get("projects", {})),
    )


def _unsafe(message: str) -> BifrostError:
    return BifrostError(message, code="BRAIN_VAULT_UNSAFE")


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def check_vault_path(vault: Path, repo_root: Path | None = None) -> Path:
    """Refuse `/`, `$HOME`, relative paths, symlinks on any component and overlap with the repo.

    Runs on every operation, never cached."""
    if not vault.is_absolute():
        raise _unsafe("vault_path must be absolute")
    resolved = vault.resolve()
    if resolved == Path("/") or resolved == Path.home().resolve():
        raise _unsafe("vault_path must not be / or the home directory")
    for part in (vault, *vault.parents):
        if part.is_symlink():
            raise _unsafe(f"vault_path has a symlink component: {part}")
    if repo_root is not None and _overlaps(resolved, repo_root.resolve()):
        raise _unsafe("vault_path overlaps the repository")
    return vault


def set_vault_path(vault: Path) -> None:
    """Write/update `[brain].vault_path` in the user config, keeping everything else."""
    load_config()  # refuse to touch a config that is already invalid
    path = user_config_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    line = f"vault_path = {_toml_str(str(vault))}"
    new = _upsert_vault_line(text, line)
    if new != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, new)


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _upsert_vault_line(text: str, line: str) -> str:
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if _BRAIN_HEADER.fullmatch(ln)), None)
    if start is None:
        sep = [""] if lines else []
        return "\n".join([*lines, *sep, "[brain]", line]) + "\n"
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines)
    )
    for i in range(start + 1, end):
        if re.match(r"\s*vault_path\s*=", lines[i]):
            lines[i] = line
            return "\n".join(lines) + "\n"
    lines.insert(start + 1, line)
    return "\n".join(lines) + "\n"
