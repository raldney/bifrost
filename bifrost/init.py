"""`bifrost init`: prepares a git repository to use bifrost.

Only writes inside the target repository (`.bifrost/config.toml` and `.gitignore`); never registers
MCP clients nor touches user configuration (that is `bifrost connect`'s job).
"""

import dataclasses
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from bifrost import config
from bifrost.errors import BifrostError

IGNORED_LINE = ".claude/worktrees/"

# One description per Config key; the test requires every dataclass key to be here.
_DESCRIPTIONS: dict[str, str] = {
    "critical_paths": (
        "Paths that make a review critical (the merge requires --user-ok). An item with a trailing "
        '"/" = directory prefix; without a trailing "/" = exact file.'
    ),
    "protected_branches": "Branches request_review refuses to ask a review from.",
    "integration_script": (
        "Integration script used by `bifrost merge` (relative to the repo, without ..). "
        "No default; "
        "example:"
    ),
    "units_glob": "Pattern of the unit files read by `bifrost plan`.",
    "specs_glob": "Pattern of the spec files read by `bifrost plan`.",
    "common_rules": "Common execution rules, relative to the units directory.",
    "branch_pattern": "Regex of the phase branch; the named group (?P<phase>...) is required.",
    "max_agents": "Phases in progress at the same time (integer >= 1).",
    "max_rounds": "Returns per phase before calling the owner (integer >= 1).",
    "empty_touches": (
        'Phase without `touches` and with files in the review: "refuse" (safe) or "allow" '
        "(no check)."
    ),
    "review_gate": (
        "Quality gate run by request_review over the changed files: a table with `commands` "
        "(each with {files}), `verify` (commands run as written, their result kept with the "
        "review), `cwd`, `extensions`, `timeout_s` (each command), "
        "`total_timeout_s` (the whole gate; none by default), "
        "`tests_glob` (what counts as a test when "
        "one is removed). Absent = runs nothing."
    ),
    "merge": (
        'Native `bifrost merge` / `bifrost pr`: `strategy` ("direct" or "pr"), `pr_draft`, '
        "`checks` (commands run in the phase's worktree), `cwd`, `worktree` (integration checkout),"
        " `after` (hooks after the merge/PR). Absent = plain direct merge."
    ),
    "specs": (
        "Project rules for `bifrost specs check` (forbidden_patterns, required_existing_paths)."
    ),
    "docs": (
        "Where `bifrost docs check` finds each kind of document (globs from the repo root, a "
        "string or a list): `plans_glob`, `units_glob`, `specs_glob`, `decisions_glob`, "
        "`runbooks_glob`, and `path_roots` (roots whose cited paths must exist)."
    ),
    "phase_env": (
        "Extra environment variables `start_phase` returns to the agent, besides BIFROST_AGENT: "
        "a table of NAME = value, where {agent} becomes the agent's id, {phase} the phase "
        "and {slot} or {slot+N} a number no other running phase has. Absent = none."
    ),
    "max_changed_files": "A review with more changed files than this is refused (0 = no limit).",
    "max_changed_lines": "The same for added + removed lines (0 = no limit).",
    "review_other_family": (
        "true: the reviewer must be of another agent family than the author (claude-1 cannot "
        "review claude-2; gemini-1 can)."
    ),
    "shared_paths": (
        "Globs of files every phase may touch at the same time (lock files, a routes index): "
        "they never make two phases wait for each other."
    ),
    "stalled_after_minutes": (
        "A phase in progress with no commit for this long shows as stalled in `bifrost status`."
    ),
    "returned_expiry_minutes": (
        "A returned or blocked phase whose author's claim ran out this many minutes ago can be "
        "taken by another agent (0 = never)."
    ),
    "plan_review": (
        "true: every phase needs a plan approved (submit_plan) before its code can be sent to "
        "review. A unit can ask for it alone with `plan_review = true`."
    ),
    "plan_reviewer": (
        'Who approves a plan: "agent" (another agent, with review_plan) or "owner" (only '
        "`bifrost plan-review approve`)."
    ),
    "sync": (
        "Native backup/sync of the state database: `destination` (`s3://bucket/prefix` or "
        "`dir:/abs/path`, required), `name` (stable repository key), `interval` (seconds between "
        "automatic pushes, 0 = manual), `keep` (snapshots kept). Absent = off."
    ),
    "routing": (
        "Per-Norn agent routing: `auto_assign = true` assigns `implementers` and `reviewers` "
        "automatically by lane, touches and criticality (overridable per unit or in "
        "`[routing.lanes.<lane>]`)."
    ),
}
_EXAMPLES = {
    "phase_env": '{ APP_KEY_PREFIX = "dev-{agent}" }',
    "integration_script": "tools/integrate.sh",
    "review_gate": '{ commands = ["ruff check {files}"], cwd = ".", timeout_s = 300 }',
    "sync": '{ destination = "dir:/mnt/backup/bifrost", interval = 60, keep = 30 }',
    "docs": (
        '{ plans_glob = ["docs/plans/*.md"], units_glob = ["docs/plans/unidades/ut-*.md"], '
        'specs_glob = ["docs/specs/*/SPEC-*.md"], decisions_glob = ["docs/decisions/*.md"], '
        'runbooks_glob = ["docs/runbooks/*.md"], '
        'path_roots = ["backend", "frontend", "docs", "infra"] }'
    ),
    "merge": (
        '{ strategy = "direct", pr_draft = false, checks = ["make check"], cwd = ".", '
        'worktree = "../integration", after = [] }'
    ),
    "routing": (
        '{ auto_assign = false, default_implementers = ["claude", "gemini"], '
        'default_reviewers = ["claude", "gemini"] }'
    ),
}
_RAW = frozenset(
    {"review_gate", "merge", "sync", "docs", "phase_env", "routing"}
)  # TOML tables: the example is already TOML text


def _value(v: Any) -> str:
    if isinstance(v, frozenset):
        return json.dumps(sorted(cast(frozenset[str], v)))
    if isinstance(v, tuple):
        return json.dumps(list(cast(tuple[str, ...], v)))
    return json.dumps(str(v)) if isinstance(v, Path) else json.dumps(v)


def config_template() -> str:
    """config.toml text: every key, commented out, with the default (or an example)."""
    defaults = config.Config()
    lines = [
        "# bifrost configuration for this repository.",
        "# Everything below is commented out and shows the defaults; uncomment what to change.",
        "# An unknown key or an invalid value is an error (bifrost does not ignore it silently).",
        "",
    ]
    for field_name in dataclasses.fields(config.Config):
        current = getattr(defaults, field_name.name)
        example = _EXAMPLES.get(field_name.name)
        value = (
            example
            if field_name.name in _RAW
            else _value(_EXAMPLES[field_name.name] if current is None else current)
        )
        lines += [f"# {_DESCRIPTIONS[field_name.name]}", f"# {field_name.name} = {value}", ""]
    return "\n".join(lines)


@dataclass
class Result:
    repo: Path
    config_created: bool = False
    gitignore_changed: bool = False
    warnings: list[str] = field(default_factory=list[str])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def _append_gitignore(repo: Path) -> bool:
    file = repo / ".gitignore"
    text = file.read_text(encoding="utf-8") if file.is_file() else ""
    if any(x.strip().strip("/") == IGNORED_LINE.strip("/") for x in text.splitlines()):
        return False
    separator = "" if not text or text.endswith("\n") else "\n"
    file.write_text(f"{text}{separator}{IGNORED_LINE}\n", encoding="utf-8")
    return True


def start(repo: Path, *, force: bool = False) -> Result:
    """Prepares `repo`. Idempotent: does not overwrite the existing config without `force`."""
    if not repo.is_dir() or _git(repo, "rev-parse", "--git-dir").returncode != 0:
        raise BifrostError(f"{repo} is not a git repository (run `git init` first)")
    toplevel = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    root = Path(toplevel) if toplevel else repo
    r = Result(repo=root)
    if _git(root, "remote", "get-url", "origin").returncode != 0:
        r.warnings.append(
            "the repository has no `origin`: bifrost needs a published integration branch "
            "(base_branch); set it up with `git remote add origin <url>`"
        )
    file = root / config.FILE
    if force or not file.exists():
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(config_template(), encoding="utf-8")
        r.config_created = True
    r.gitignore_changed = _append_gitignore(root)
    return r
