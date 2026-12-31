"""`bifrost new`: a project from a task description, in one step.

It does, in the directory given, what the owner would do by hand to get a first phase in the
queue: `bifrost init` (when the repository has no config yet), one unit file holding the task,
the common rules file the unit's instruction points to (when there is none), a commit of exactly
those files, and `bifrost plan sync`. The TUI's `N` key calls the same function.

Nothing here is pushed and no MCP client is registered: `bifrost connect` (or the TUI's Agents
tab) does that.
"""

import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from bifrost import config as config_module
from bifrost import core, plan, routing
from bifrost import init as init_module
from bifrost.errors import BifrostError

DEFAULT_UNITS_DIR = "docs/plans/units"
EVERYTHING = "**"  # the scope of a task that names no files: the whole repository
COMMIT_MESSAGE = "chore(bifrost): add the unit {unit}"
_COMMON_RULES = """# Execution rules

Every unit in this folder follows these rules.

- Change only the files the unit's `touches` allows.
- Run the project's tests before asking for a review, and say in the request what you ran.
- Ask the owner (`ask_owner`) instead of guessing when the task leaves a decision open.
"""

Opener = Callable[[Path], sqlite3.Connection]


@dataclass(frozen=True)
class Created:
    repo: Path
    project: str  # the project's id: its folder under the state root
    db: Path
    unit: str
    unit_file: Path
    base_branch: str
    written: tuple[Path, ...]
    committed: bool
    warnings: tuple[str, ...] = field(default=())

    def as_json(self) -> dict[str, object]:
        return {
            "project": self.project,
            "repo": str(self.repo),
            "unit": self.unit,
            "unit_file": str(self.unit_file),
            "base_branch": self.base_branch,
            "written": [str(path) for path in self.written],
            "committed": self.committed,
            "warnings": list(self.warnings),
        }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def problem(directory: str, title: str, task: str) -> str | None:
    """Why a project cannot be created from this, or None. Writes nothing."""
    if not directory.strip():
        return "the directory is required"
    path = Path(directory.strip()).expanduser()
    if not path.is_dir():
        return f"{path} is not a directory"
    if _git(path, "rev-parse", "--git-dir").returncode != 0:
        return f"{path} is not a git repository (run `git init` there first)"
    if not title.strip():
        return "the title is required"
    if not task.strip():
        return "the task description is required"
    return None


def parse_touches(text: str) -> tuple[str, ...]:
    """The file patterns typed in one line, separated by commas or spaces; none = everything."""
    return tuple(part for part in re.split(r"[,\s]+", text.strip()) if part) or (EVERYTHING,)


def command_line(directory: str, title: str, task: str, base_branch: str, touches: str) -> str:
    """The terminal command that does the same thing."""
    parts = ["bifrost", "--repo", directory.strip() or ".", "new", json.dumps(title.strip())]
    parts += ["--task", json.dumps(task.strip())]
    if base_branch.strip():
        parts += ["--base-branch", base_branch.strip()]
    for pattern in parse_touches(touches):
        if pattern != EVERYTHING:
            parts += ["--touches", json.dumps(pattern)]
    return " ".join(parts)


def _units_dir(root: Path, cfg: config_module.Config) -> Path:
    """The folder that already holds units, else the default one."""
    for pattern in cfg.docs.units_glob:
        for unit in sorted(root.glob(pattern)):
            return unit.parent
    return root / DEFAULT_UNITS_DIR


def _next_unit(root: Path, units_dir: Path, cfg: config_module.Config) -> tuple[str, Path]:
    """An id and a file name no unit of the folder uses: `<repo name>-<n>` in `ut-<n>.md`."""
    prefix = re.sub(r"[^a-z0-9]", "", core.repo_name(root).lower()) or "task"
    taken: set[str] = set()
    if units_dir.is_dir():
        taken = {unit.id for unit in plan.read_units(units_dir, config=cfg)}
    number = 1
    while f"{prefix}-{number}" in taken or (units_dir / f"ut-{number}.md").exists():
        number += 1
    return f"{prefix}-{number}", units_dir / f"ut-{number}.md"


def _unit_text(
    unit: str,
    title: str,
    task: str,
    touches: Sequence[str],
    *,
    implementers: Sequence[str] = (),
    reviewers: Sequence[str] = (),
) -> str:
    # A JSON string is a valid TOML basic string: quotes, backslashes and newlines are escaped.
    patterns = ", ".join(json.dumps(pattern) for pattern in touches)
    impl_line = (
        f"implementers = [{', '.join(json.dumps(x) for x in implementers)}]\n"
        if implementers
        else ""
    )
    rev_line = (
        f"reviewers = [{', '.join(json.dumps(x) for x in reviewers)}]\n" if reviewers else ""
    )
    return (
        "+++\n"
        f"id = {json.dumps(unit)}\n"
        f"title = {json.dumps(title, ensure_ascii=False)}\n"
        "priority = 1\n"
        f"touches = [{patterns}]\n"
        f"{impl_line}"
        f"{rev_line}"
        "+++\n\n"
        f"# {title}\n\n"
        "## Task\n\n"
        f"{task.strip()}\n"
    )


def _base_branch(root: Path, wanted: str) -> str:
    if wanted.strip():
        return wanted.strip()
    current = _git(root, "branch", "--show-current").stdout.strip()
    if not current:
        raise BifrostError(
            f"{root} is not on a branch: say which integration branch to use (--base-branch)"
        )
    return current


def _commit(root: Path, written: Sequence[Path], unit: str) -> str | None:
    """Commits exactly the files written here. Returns why it could not, or None."""
    paths = [str(path.relative_to(root)) for path in written]
    added = _git(root, "add", "--", *paths)
    if added.returncode != 0:
        return f"the new files were not committed: {added.stderr.strip()[:200]}"
    done = _git(root, "commit", "-q", "-m", COMMIT_MESSAGE.format(unit=unit), "--", *paths)
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()[:200]
        return f"the new files were not committed: {said}"
    return None


def _publication_warnings(root: Path, base_branch: str) -> list[str]:
    if _git(root, "remote", "get-url", "origin").returncode != 0:
        return []  # `init` already said the repository has no origin
    if _git(root, "rev-parse", "--verify", "--quiet", f"origin/{base_branch}").returncode == 0:
        return []
    return [
        f"origin has no branch '{base_branch}' yet: publish it before an agent starts "
        f"(`git push -u origin {base_branch}`)"
    ]


def create(
    directory: Path,
    *,
    title: str,
    task: str,
    base_branch: str = "",
    touches: Sequence[str] = (EVERYTHING,),
    commit: bool = True,
    state_root: Path | None = None,
    opener: Opener = core.open_db,
) -> Created:
    """Creates the project of `directory` (or adds a unit to it, when it already is one) and puts
    the task in its queue. `base_branch` empty means the branch the repository is on."""
    reason = problem(str(directory), title, task)
    if reason is not None:
        raise BifrostError(reason, code="NEW_PROJECT_INVALID")
    started = init_module.start(directory.expanduser().resolve())
    root = started.repo
    warnings = list(started.warnings)
    base = _base_branch(root, base_branch)
    cfg = config_module.load(root)
    units_dir = _units_dir(root, cfg)
    unit, unit_file = _next_unit(root, units_dir, cfg)
    written: list[Path] = []
    if started.config_created:
        written.append(root / config_module.FILE)
    if started.gitignore_changed:
        written.append(root / ".gitignore")
    units_dir.mkdir(parents=True, exist_ok=True)
    rules = cfg.common_rules_file(units_dir)
    if not rules.exists():
        rules.write_text(_COMMON_RULES, encoding="utf-8")
        written.append(rules)
    impls, revs = routing.suggest(
        lane=None, touches=touches, title=title.strip(), routing=cfg.routing
    )
    unit_file.write_text(
        _unit_text(unit, title.strip(), task, touches, implementers=impls, reviewers=revs),
        encoding="utf-8",
    )
    written.append(unit_file)
    committed = False
    if commit:
        failure = _commit(root, written, unit)
        committed = failure is None
        if failure is not None:
            warnings.append(failure)
    warnings.extend(_publication_warnings(root, base))
    default_db = core.state_path(root)
    db = default_db if state_root is None else state_root / default_db.parent.name / "state.db"
    units = plan.read_units(units_dir, plan.discover_specs(units_dir, cfg), config=cfg)
    with closing(opener(db)) as con:
        plan.synchronize(
            con, root, units, base_branch=base, plan="plan",
            common_rules=cfg.common_rules_file(units_dir), config=cfg,
        )  # fmt: skip
    return Created(
        repo=root,
        project=db.parent.name,
        db=db,
        unit=unit,
        unit_file=unit_file,
        base_branch=base,
        written=tuple(written),
        committed=committed,
        warnings=tuple(warnings),
    )
