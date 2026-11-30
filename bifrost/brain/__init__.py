"""Second brain foundations: project binding, vault init, YAML codec, guards and atomic writer.

Locking, auto-commit and the index live in later units."""

import contextlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import time
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bifrost import connect, core
from bifrost.brain import git as brain_git
from bifrost.brain.config import SLUG_RE, BrainConfig, check_vault_path, load_config, set_vault_path
from bifrost.errors import BifrostError

if TYPE_CHECKING:
    from bifrost.brain.index import Diagnostics, Hit, ReindexStats

KINDS = ("decision", "pitfall", "meeting", "note")
SOURCES = ("explicit", "cli", "human")
MAX_TITLE = 160
MAX_BODY_BYTES = 16 * 1024
MAX_TAGS = 10
MAX_TAG_LEN = 40
MAX_SLUG = 60
GITIGNORE_LINES = (".brain/", "**/.tmp.*", ".obsidian/workspace*.json", ".obsidian/cache")
GIT_TIMEOUT = 30
RATE_LIMITS = ((60.0, 10), (3600.0, 50))
DEDUP_WINDOW_S = 300.0

Value = str | list[str] | None


def _err(code: str, message: str) -> BifrostError:
    return BifrostError(message, code=code)


# ------------------------------------------------------------------ project binding


@dataclass(frozen=True)
class ProjectRef:
    slug: str
    root: Path


def sanitize_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).lstrip("._-").rstrip("-")
    return slug or "project"


def resolve_project(repo: Path, cfg: BrainConfig) -> ProjectRef:
    """Same slug for the main checkout and every worktree of a repository."""
    found = connect.repo_root(repo)
    if found is None:
        raise _err("BRAIN_NOT_A_REPO", f"{repo} is not inside a git repository")
    root = found.resolve()
    return ProjectRef(cfg.projects.get(str(root)) or sanitize_slug(core.repo_name(repo)), root)


def _load_bindings(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    try:
        data = json.loads(_read_nofollow(path))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise _err("BRAIN_BINDINGS_INVALID", f"{path.name} is not valid JSON") from e
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, str)
        for k, v in data.items()  # pyright: ignore[reportUnknownVariableType]
    ):
        raise _err("BRAIN_BINDINGS_INVALID", f"{path.name} must map slug to repo root")
    return dict(data)  # pyright: ignore[reportUnknownArgumentType]


def _brain_dir(vault: Path) -> Path:
    path = safe_vault_path(vault, ".brain")
    path.mkdir(mode=0o700, exist_ok=True)
    path.chmod(0o700)
    return path


def bind_project(vault: Path, ref: ProjectRef, cfg: BrainConfig) -> None:
    """Pin slug -> canonical repo root; a different root under the same slug fails closed."""
    _brain_dir(vault)
    path = safe_vault_path(vault, Path(".brain") / "projects.json")
    bindings = _load_bindings(path)
    bound = bindings.get(ref.slug)
    if bound == str(ref.root):
        return
    if bound is not None:
        if cfg.projects.get(str(ref.root)) == ref.slug:
            return
        raise _err(
            "BRAIN_PROJECT_COLLISION",
            f"project '{ref.slug}' is already bound to another repository; "
            "map this one to a distinct slug in [brain.projects]",
        )
    bindings[ref.slug] = str(ref.root)
    _atomic_write(path, json.dumps(bindings, indent=2).encode(), 0o600)


# ------------------------------------------------------------------ safe paths and writes


def safe_vault_path(vault_root: Path, rel_path: str | Path) -> Path:
    """`vault_root / rel_path`, refusing traversal, absolute paths and symlinks on any component."""
    rel = Path(rel_path)
    if not rel.parts or rel.is_absolute() or ".." in rel.parts:
        raise _err("BRAIN_PATH_UNSAFE", f"unsafe vault path: {rel_path}")
    current = vault_root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise _err("BRAIN_PATH_UNSAFE", f"symlink in vault path: {rel_path}")
    if not (vault_root / rel).resolve().is_relative_to(vault_root.resolve()):
        raise _err("BRAIN_PATH_UNSAFE", f"vault path escapes the vault: {rel_path}")
    return vault_root / rel


def read_nofollow(path: Path) -> str:
    """Read a vault file refusing a symlink at the leaf."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise _err("BRAIN_PATH_UNSAFE", f"cannot open {path.name} safely") from e
    with os.fdopen(fd, "rb") as f:
        return f.read().decode("utf-8")


_read_nofollow = read_nofollow


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    """tmp in the target dir -> fsync -> os.replace -> best-effort dir fsync."""
    tmp = path.with_name(f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


# ------------------------------------------------------------------ YAML frontmatter codec

_NATIVE = {
    "date": re.compile(r"\d{4}-\d{2}-\d{2}"),
    "created": re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"),
}
_KEY_RE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_-]*):(?:[ \t]+(.*))?")
_ITEM_RE = re.compile(r"[ \t]*-(?:[ \t]+(.*))?")


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _dump_value(key: str, value: Value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return " [" + ", ".join(_quote(v) for v in value) + "]"
    native = _NATIVE.get(key)
    return " " + (value if native and native.fullmatch(value) else _quote(value))


def dump_frontmatter(meta: Mapping[str, Value]) -> str:
    lines = [f"{key}:{_dump_value(key, value)}" for key, value in meta.items()]
    return "\n".join(["---", *lines, "---"]) + "\n"


def _scalar(raw: str) -> str | None:
    text = raw.strip()
    if text[:1] == '"':
        try:
            value, _ = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            return text.strip('"')
        return value if isinstance(value, str) else text
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1].replace("''", "'")
    text = re.sub(r"\s+#.*$", "", text)
    return None if text in ("", "null", "Null", "NULL", "~") else text


def _split_flow(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    quote = ""
    skip = False
    for ch in inner:
        if skip:
            skip = False
        elif quote:
            skip = ch == "\\" and quote == '"'
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == ",":
            items.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    items.append("".join(buf))
    return [i for i in items if i.strip()]


def _flow_list(text: str) -> list[str]:
    scalars = (_scalar(i) for i in _split_flow(text[1:-1]))
    return [s for s in scalars if s is not None]


def _block_list(lines: list[str], start: int) -> tuple[list[str], int]:
    items: list[str] = []
    i = start
    while i < len(lines) and (m := _ITEM_RE.fullmatch(lines[i])):
        item = _scalar(m.group(1) or "")
        if item is not None:
            items.append(item)
        i += 1
    return items, i


def _parse_lines(lines: list[str]) -> dict[str, Value]:
    meta: dict[str, Value] = {}
    i = 0
    while i < len(lines):
        m = _KEY_RE.fullmatch(lines[i].rstrip())
        i += 1
        if not m:
            continue
        key, raw = m.group(1), (m.group(2) or "").strip()
        if raw.startswith("[") and raw.endswith("]"):
            meta[key] = _flow_list(raw)
        elif raw == "" and i < len(lines) and _ITEM_RE.fullmatch(lines[i]):
            meta[key], i = _block_list(lines, i)
        else:
            meta[key] = _scalar(raw)
    return meta


def parse_frontmatter(text: str) -> tuple[dict[str, Value], str]:
    """(properties, body). Tolerates CRLF, unknown human properties and malformed lines."""
    lines = text.lstrip("﻿").replace("\r\n", "\n").split("\n")
    if lines[0].rstrip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].rstrip() == "---"), None)
    if end is None:
        return {}, text
    return _parse_lines(lines[1:end]), "\n".join(lines[end + 1 :])


# ------------------------------------------------------------------ input validation


@dataclass(frozen=True)
class NoteDraft:
    kind: str
    title: str
    body: str
    tags: tuple[str, ...] = ()
    author: str = ""
    phase: str = ""
    branch: str = ""
    source: str = "explicit"
    supersedes: str = ""
    supersedes_id: str = ""


_SECRET_PATTERNS = {
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "AWS key": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "GitHub token": r"\bgh[pousr]_[A-Za-z0-9_]{36,}|\bgithub_pat_[A-Za-z0-9_]{22,}",
    "GitLab token": r"\bglpat-[A-Za-z0-9_-]{20,}",
    "API key (sk-)": r"\bsk-[A-Za-z0-9_-]{32,}",
    "Slack token": r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
    "Stripe live key": r"\b[sr]k_live_[A-Za-z0-9]{16,}",
    "JWT": r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
    "URL credentials": r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@",
    "bearer token": r"(?i)\bAuthorization:\s*Bearer\s+\S{8,}",
    "assigned secret": r"(?i)\b(?:secret|token|password)\s*=\s*[\"']?[A-Za-z0-9+/_.=-]{16,}",
}
_SECRET_RES = {name: re.compile(rx) for name, rx in _SECRET_PATTERNS.items()}


def _check_secrets(draft: NoteDraft) -> None:
    text = "\n".join([draft.title, draft.body, *draft.tags])
    hits = [name for name, rx in _SECRET_RES.items() if rx.search(text)]
    if hits:
        raise _err(
            "BRAIN_SECRET_DETECTED",
            f"possible secret in the note ({', '.join(hits)}); nothing was written",
        )


_CTRL_RE = re.compile("[\x00-\x1f\x7f\x85\u2028\u2029]")


def _tag_ok(tag: str) -> bool:
    return bool(tag.strip()) and len(tag) <= MAX_TAG_LEN and not _CTRL_RE.search(tag)


def _check_sizes(draft: NoteDraft) -> None:
    if not draft.title.strip() or len(draft.title) > MAX_TITLE or _CTRL_RE.search(draft.title):
        raise _err(
            "BRAIN_INVALID_INPUT",
            f"title must be 1-{MAX_TITLE} printable chars on a single line",
        )
    if len(draft.body.encode()) > MAX_BODY_BYTES:
        raise _err("BRAIN_INVALID_INPUT", f"body exceeds {MAX_BODY_BYTES} bytes")
    if len(draft.tags) > MAX_TAGS or any(not _tag_ok(t) for t in draft.tags):
        raise _err(
            "BRAIN_INVALID_INPUT",
            f"at most {MAX_TAGS} non-blank single-line tags of {MAX_TAG_LEN} chars",
        )
    if draft.source not in SOURCES:
        raise _err("BRAIN_INVALID_INPUT", f"source must be one of {', '.join(SOURCES)}")


def check_draft(draft: NoteDraft) -> None:
    """Validation, then the fail-closed secret guard; runs before anything touches the disk."""
    if draft.kind not in KINDS:
        raise _err("BRAIN_INVALID_KIND", f"kind must be one of {', '.join(KINDS)}")
    _check_sizes(draft)
    _check_secrets(draft)


# ------------------------------------------------------------------ note writer


def _note_slug(title: str) -> str:
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")[:MAX_SLUG].strip("-")
    return slug or "note"


def _note_meta(draft: NoteDraft, project: str, note_id: str, now: datetime) -> dict[str, Value]:
    meta: dict[str, Value] = {
        "id": note_id,
        "title": draft.title,
        "aliases": [draft.title],
        "project": project,
        "kind": draft.kind,
        "status": "active",
        "date": now.date().isoformat(),
        "created": now.replace(microsecond=0, tzinfo=None).isoformat(),
        "author": draft.author,
        "phase": draft.phase,
        "branch": draft.branch,
        "source": draft.source,
        "tags": list(draft.tags),
    }
    if draft.supersedes:
        meta["supersedes"] = draft.supersedes
    if draft.supersedes_id:
        meta["supersedes_id"] = draft.supersedes_id
    return meta


def _ensure_folder_note(vault: Path, project: str) -> None:
    hub = safe_vault_path(vault, Path("projects") / project / f"{project}.md")
    if hub.exists():
        return
    head = dump_frontmatter({"title": project, "aliases": [project], "project": project})
    _atomic_write(hub, f"{head}\n# {project}\n".encode(), 0o644)


def write_note(vault: Path, project: str, draft: NoteDraft, *, now: datetime | None = None) -> Path:
    """Create one new immutable note (and the project Folder Note once); returns the vault-relative
    path. Never overwrites an existing file."""
    if not SLUG_RE.fullmatch(project):
        raise _err("BRAIN_INVALID_INPUT", "invalid project slug")
    check_draft(draft)
    when = now or datetime.now()
    note_id = uuid.uuid4().hex[:8]
    rel = (
        Path("projects")
        / project
        / f"{when.date().isoformat()}-{_note_slug(draft.title)}-{note_id}.md"
    )
    target = safe_vault_path(vault, rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    safe_vault_path(vault, rel)
    _ensure_folder_note(vault, project)
    head = dump_frontmatter(_note_meta(draft, project, note_id, when))
    text = f"{head}[[{project}]]\n\n# {draft.title}\n\n{draft.body}\n"
    _atomic_write(target, text.encode(), 0o644)
    return rel


@dataclass(frozen=True)
class NoteResult:
    path: Path
    committed: bool = False
    commit_warning: str = ""
    note_id: str = ""
    deduplicated: bool = False


def _auto_commit(vault: Path, ref: ProjectRef, draft: NoteDraft, rel: Path) -> NoteResult:
    hub = Path("projects") / ref.slug / f"{ref.slug}.md"
    targets = brain_git.untracked(vault, [rel.as_posix(), hub.as_posix()])
    done, warning = brain_git.commit_targets(vault, ref.slug, draft.kind, draft.title, targets)
    return NoteResult(rel, done, warning, _id_of(rel))


def _id_of(rel: Path) -> str:
    return rel.stem.rsplit("-", 1)[-1]


def _epoch(when: datetime | None) -> float:
    from bifrost.brain import index as brain_index

    return brain_index.epoch(when) if when is not None else time.time()


def _check_binding(vault: Path, ref: ProjectRef, cfg: BrainConfig) -> None:
    """Read-only twin of `bind_project`: never creates files (B-02)."""
    path = safe_vault_path(vault, Path(".brain") / "projects.json")
    bound = _load_bindings(path).get(ref.slug)
    if bound is None or bound == str(ref.root) or cfg.projects.get(str(ref.root)) == ref.slug:
        return
    raise _err(
        "BRAIN_PROJECT_COLLISION",
        f"project '{ref.slug}' is already bound to another repository; "
        "map this one to a distinct slug in [brain.projects]",
    )


def _open_vault(repo: Path) -> tuple[BrainConfig, ProjectRef, Path]:
    """Trusted config -> project -> vault directory -> binding checks."""
    cfg = load_config()
    if cfg.vault_path is None:
        raise _err("BRAIN_NOT_CONFIGURED", "set [brain].vault_path in the user config")
    ref = resolve_project(repo, cfg)
    vault = check_vault_path(cfg.vault_path, ref.root)
    if not vault.is_dir():
        raise _err("BRAIN_VAULT_MISSING", f"vault directory does not exist: {vault}")
    _check_binding(vault, ref, cfg)
    return cfg, ref, vault


def _check_rate(conn: sqlite3.Connection, author: str, now_ts: float) -> None:
    from bifrost.brain import index as brain_index

    for window_s, limit in RATE_LIMITS:
        if brain_index.count_writes(conn, author, now_ts - window_s) >= limit:
            raise _err(
                "BRAIN_RATE_LIMITED",
                f"at most {limit} notes per {window_s:g}s per author; retry later",
            )


def _with_supersedes(conn: sqlite3.Connection, project: str, draft: NoteDraft) -> NoteDraft:
    from bifrost.brain import index as brain_index

    target_id = draft.supersedes_id or draft.supersedes
    if not target_id:
        return draft
    target = brain_index.find_by_id(conn, target_id, project)
    if target is None:
        raise _err("BRAIN_SUPERSEDES_NOT_FOUND", "supersedes target not found in this project")
    return replace(draft, supersedes=f"[[{Path(target.path).stem}]]", supersedes_id=target.id)


def _precheck(vault: Path, project: str, draft: NoteDraft, now_ts: float) -> NoteDraft | NoteResult:
    """Under `vault.lock`: dedup, then rate limit, then supersedes validation."""
    from bifrost.brain import index as brain_index

    def run(conn: sqlite3.Connection) -> NoteDraft | NoteResult:
        brain_index.ensure_populated(conn, vault, now_ts)
        since = now_ts - DEDUP_WINDOW_S
        if dup := brain_index.find_duplicate(conn, project, draft.title, draft.body, since):
            return NoteResult(Path(dup.path), note_id=dup.id, deduplicated=True)
        _check_rate(conn, draft.author, now_ts)
        return _with_supersedes(conn, project, draft)

    return brain_index.with_index(vault, run, now_ts, locked=True)


def _record(vault: Path, rel: Path, now_ts: float) -> None:
    """The note is already on disk; an index hiccup is repaired by the next reindex."""
    from bifrost.brain import index as brain_index

    with contextlib.suppress(sqlite3.Error):
        brain_index.with_index(
            vault, lambda c: brain_index.record_note(c, vault, rel), now_ts, locked=True
        )


def journal_note(repo: Path, draft: NoteDraft, *, now: datetime | None = None) -> NoteResult:
    """Entry point for a repository: trusted config -> vault checks -> project binding -> dedup /
    rate limit / supersedes -> write -> index, all under `vault.lock`, then the surgical
    auto-commit when enabled. `now` (naive = UTC) is injectable for tests."""
    cfg, ref, vault = _open_vault(repo)
    check_draft(draft)
    _brain_dir(vault)
    when = now or datetime.now(UTC)
    with brain_git.vault_lock(vault):
        bind_project(vault, ref, cfg)
        gate = _precheck(vault, ref.slug, draft, _epoch(when))
        if isinstance(gate, NoteResult):
            return gate
        rel = write_note(vault, ref.slug, gate, now=when)
        _record(vault, rel, _epoch(when))
        if not cfg.auto_commit:
            return NoteResult(rel, note_id=_id_of(rel))
        return _auto_commit(vault, ref, gate, rel)


def save_note(repo: Path, draft: NoteDraft, *, now: datetime | None = None) -> Path:
    """`journal_note` returning only the vault-relative path."""
    return journal_note(repo, draft, now=now).path


# ------------------------------------------------------------------ recall, digest, reindex


@dataclass(frozen=True)
class RecallQuery:
    query: str = ""
    kind: str | None = None
    all_projects: bool = False
    note_id: str | None = None
    limit: int = 5


@dataclass(frozen=True)
class RecallResult:
    hits: tuple[Hit, ...] = ()
    note: Hit | None = None
    cross_project: bool = False


def _scope(cfg: BrainConfig, ref: ProjectRef, all_projects: bool) -> str | None:
    """Project to filter on; `None` only when cross-project reading is requested AND opted in."""
    if not all_projects:
        return ref.slug
    if not cfg.allow_cross_project_recall:
        raise _err("BRAIN_CROSS_PROJECT_DISABLED", "cross-project recall is disabled")
    return None


def recall(
    repo: Path, q: RecallQuery | None = None, *, now: datetime | None = None
) -> RecallResult:
    """Search (or fetch by id) notes of the current project. An id outside the scope is
    indistinguishable from an unknown one (B-01)."""
    from bifrost.brain import index as brain_index

    q = q or RecallQuery()
    if q.kind is not None and q.kind not in KINDS:
        raise _err("BRAIN_INVALID_KIND", f"kind must be one of {', '.join(KINDS)}")
    cfg, ref, vault = _open_vault(repo)
    project = _scope(cfg, ref, q.all_projects)
    ts = _epoch(now)
    if q.note_id is not None:
        note = brain_index.get_note(vault, q.note_id, project, ts)
        if note is None:
            raise _err("BRAIN_NOTE_NOT_FOUND", "note not found")
        return RecallResult(note=note, cross_project=q.all_projects)
    query = brain_index.SearchQuery(q.query, project, q.kind, q.limit)
    return RecallResult(tuple(brain_index.search(vault, query, ts)), None, q.all_projects)


def recent_titles(repo: Path, limit: int = 5, *, now: datetime | None = None) -> list[str]:
    """Active note titles of the current project, newest first (for `prime`)."""
    from bifrost.brain import index as brain_index

    _, ref, vault = _open_vault(repo)
    return brain_index.recent_titles(vault, ref.slug, limit, _epoch(now))


def digest(
    repo: Path,
    days: int = 7,
    project: str | None = None,
    *,
    all_projects: bool = False,
    now: datetime | None = None,
) -> list[Hit]:
    """Notes of the last `days` days, oldest first. Another project, or all of them, needs the
    cross-project opt-in (B-01)."""
    from bifrost.brain import index as brain_index

    cfg, ref, vault = _open_vault(repo)
    if all_projects:
        scope = _scope(cfg, ref, True)
    else:
        scope = project or ref.slug
        if scope != ref.slug:
            _scope(cfg, ref, True)
    return brain_index.digest(vault, scope, days, _epoch(now))


def reindex(repo: Path, *, now: datetime | None = None) -> ReindexStats:
    from bifrost.brain import index as brain_index

    _, _, vault = _open_vault(repo)
    return brain_index.reindex(vault, _epoch(now))


def diagnostics(vault_root: Path) -> Diagnostics:
    """Read-only vault health for `doctor`: duplicate ids, untracked notes, index readability."""
    from bifrost.brain import index as brain_index

    return brain_index.diagnostics(vault_root)


# ------------------------------------------------------------------ vault initialization


_GIT_SAFE = (
    "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
)  # fmt: skip


def _git(vault: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_EDITOR": "true",
        "GCM_INTERACTIVE": "never",
    }
    try:
        return subprocess.run(
            ["git", "-C", str(vault), *_GIT_SAFE, *args],
            capture_output=True, text=True, check=False, timeout=GIT_TIMEOUT, env=env,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except subprocess.TimeoutExpired as e:
        raise _err("BRAIN_GIT_FAILED", f"git {args[0]} timed out") from e


def _identity_args(vault: Path) -> list[str]:
    if all(_git(vault, "config", key).returncode == 0 for key in ("user.name", "user.email")):
        return []
    return ["-c", "user.name=bifrost brain", "-c", "user.email=brain@bifrost.invalid"]


def _ensure_git(vault: Path) -> None:
    if not (vault / ".git").exists() and _git(vault, "init", "-q", "-b", "main").returncode != 0:
        raise _err("BRAIN_GIT_FAILED", "git init failed")
    if _git(vault, "rev-parse", "--verify", "-q", "HEAD").returncode == 0:
        return
    _git(vault, "add", ".gitignore")
    done = _git(
        vault, *_identity_args(vault),
        "commit", "-q", "--no-verify", "-m", "init vault",
    )  # fmt: skip
    if done.returncode != 0:
        raise _err("BRAIN_GIT_FAILED", "initial commit failed")


def _ensure_gitignore(vault: Path) -> None:
    path = safe_vault_path(vault, ".gitignore")
    current = _read_nofollow(path).splitlines() if path.exists() else []
    missing = [line for line in GITIGNORE_LINES if line not in current]
    if missing:
        _atomic_write(path, ("\n".join([*current, *missing]) + "\n").encode(), 0o644)


def init_vault(vault: Path, repo: Path | None = None) -> Path:
    """Create the vault layout, git repo + initial commit and register it in the user config.

    Idempotent. Generates no `.base` or `daily/` files."""
    root = connect.repo_root(repo) if repo is not None else None
    check_vault_path(vault, root)
    vault.mkdir(parents=True, exist_ok=True)
    _brain_dir(vault)
    for name in ("projects", "inbox"):
        safe_vault_path(vault, name).mkdir(exist_ok=True)
    _ensure_gitignore(vault)
    _ensure_git(vault)
    set_vault_path(vault)
    return vault


__all__ = [
    "NoteDraft",
    "NoteResult",
    "ProjectRef",
    "RecallQuery",
    "RecallResult",
    "bind_project",
    "check_draft",
    "diagnostics",
    "digest",
    "dump_frontmatter",
    "init_vault",
    "journal_note",
    "parse_frontmatter",
    "read_nofollow",
    "recall",
    "recent_titles",
    "reindex",
    "resolve_project",
    "safe_vault_path",
    "sanitize_slug",
    "save_note",
    "write_note",
]
