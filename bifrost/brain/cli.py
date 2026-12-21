"""`bifrost brain ...`: the human-facing CLI of the second brain, and the doctor's brain checks.

The CLI is a trusted local human: unlike the MCP tools it may read any project (`--all`,
`--project`), so it talks to the index directly instead of going through the B-01 gate of
`brain.recall`/`brain.digest`, which also need a git repository around the current directory."""

import argparse
import contextlib
import dataclasses
import json
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO

from bifrost import brain, connect
from bifrost.brain import git as brain_git
from bifrost.brain import index as brain_index
from bifrost.brain.config import BrainConfig, check_vault_path, load_config, user_config_path
from bifrost.errors import BifrostError

KIND_ALIASES = {"d": "decision", "p": "pitfall", "m": "meeting", "n": "note"}
KIND_CHOICES = [*KIND_ALIASES, *KIND_ALIASES.values()]
INBOX = "inbox"
SEARCH_LIMIT = 10
DIGEST_DAYS = 7
SENTENCE_ENDS = (". ", "! ", "? ")
IDX_MISSING = "index.db is missing"
# Doctor: inbox notes older than this are flagged. A `[brain]` key would be nicer, but
# brain_config.py is outside this unit's touches, so it stays a constant for now.
INBOX_STALE_DAYS = 14
_INBOX_DAY_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-")
_DETAIL_MAX = 300
_DAY_S = 86400
# `brain log` bodies may be longer than the MCP `journal` limit (brain.MAX_BODY_BYTES).
CLI_MAX_BODY_BYTES = 64 * 1024


def _err(code: str, message: str) -> BifrostError:
    return BifrostError(message, code=code)


def _out(text: str) -> None:
    sys.stdout.write(text + "\n")


# ------------------------------------------------------------------ parser


def register(sub: Any) -> None:
    """Adds `brain` and its subcommands to the top-level subparsers."""
    top = sub.add_parser("brain", help="second brain: init, log, search, digest, reindex")
    cmds = top.add_subparsers(dest="brain_action", required=True)
    init = cmds.add_parser("init", help="creates the vault and registers it in the user config")
    init.add_argument("vault_path")
    log = cmds.add_parser("log", help="captures a note (3-second positional capture)")
    log.add_argument(
        "text", nargs="?", help="note text, or - to read stdin; the title is its first sentence"
    )
    log.add_argument("--file", help="read the note body from this file")
    log.add_argument("--edit", action="store_true", help="write the body in $EDITOR")
    log.add_argument("-k", "--kind", choices=KIND_CHOICES, default="note")
    log.add_argument("--title")
    log.add_argument("--project", help="project slug (default: the git repo of the cwd)")
    log.add_argument("--tag", action="append", default=[], help="repeatable")
    search = cmds.add_parser("search", help="full-text search in the vault")
    search.add_argument("query")
    search.add_argument("--project")
    search.add_argument("-k", "--kind")
    search.add_argument("--all", action="store_true", help="every project")
    search.add_argument(
        "--all-status", action="store_true", help="include superseded and other non-active notes"
    )
    search.add_argument("--status", help="active (default), superseded, archived or any")
    search.add_argument("--tag", help="only notes carrying this exact tag")
    search.add_argument("--since", help="local day YYYY-MM-DD, inclusive")
    search.add_argument("--until", help="local day YYYY-MM-DD, inclusive")
    search.add_argument("--offset", type=int, default=0, help="skip this many hits")
    search.add_argument("--limit", type=int, default=SEARCH_LIMIT)
    search.add_argument("--json", action="store_true")
    digest = cmds.add_parser("digest", help="chronological Markdown summary of recent notes")
    digest.add_argument("--days", type=int, default=DIGEST_DAYS)
    digest.add_argument("--project")
    cmds.add_parser("reindex", help="forces a full reindex and prints the counts")
    supersede = cmds.add_parser(
        "supersede", help="writes a new note that replaces an older one (the old file is untouched)"
    )
    supersede.add_argument("note_id", help="the note being replaced")
    supersede.add_argument("--by", required=True, metavar="NEW_ID", help="existing active note")
    archive = cmds.add_parser(
        "archive", help="writes a note that archives another (hidden by default)"
    )
    archive.add_argument("note_id")
    archive.add_argument("--reason", help="why it is archived")
    triage = cmds.add_parser("triage", help="lists the inbox, or moves one note into a project")
    triage.add_argument("--note", help="inbox note id to move")
    triage.add_argument("--project", help="target project slug")
    triage.add_argument("--kind", help="decision, pitfall, meeting or note (default: keep)")
    triage.add_argument("--tags", help="comma-separated tags (default: keep)")


# ------------------------------------------------------------------ vault and project


def _cwd_root() -> Path | None:
    return connect.repo_root(Path.cwd())


def _config() -> tuple[BrainConfig, Path]:
    cfg = load_config()
    if cfg.vault_path is None:
        raise _err("BRAIN_NOT_CONFIGURED", "run `bifrost brain init <vault_path>` first")
    vault = check_vault_path(cfg.vault_path, _cwd_root())
    if not vault.is_dir():
        raise _err("BRAIN_VAULT_MISSING", f"vault directory does not exist: {vault}")
    return cfg, vault


def _repo_project(cfg: BrainConfig) -> str | None:
    """Slug of the git repository around the cwd, `None` outside any."""
    if _cwd_root() is None:
        return None
    return brain.resolve_project(Path.cwd(), cfg).slug


def _kind(value: str) -> str:
    kind = KIND_ALIASES.get(value, value)
    if kind not in brain.KINDS:
        raise _err("BRAIN_INVALID_KIND", f"kind must be one of {', '.join(brain.KINDS)}")
    return kind


# ------------------------------------------------------------------ init


def _init(args: argparse.Namespace) -> int:
    vault = brain.init_vault(Path(os.path.abspath(Path(args.vault_path).expanduser())), Path.cwd())
    _out(f"vault: {vault}")
    _out(f"config: {user_config_path()}")
    return 0


# ------------------------------------------------------------------ log


def derive_title(text: str) -> str:
    """First non-empty line, cut at the first sentence end, at most `brain.MAX_TITLE` chars."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    cuts = [i + 1 for end in SENTENCE_ENDS if (i := line.find(end)) != -1]
    if cuts:
        line = line[: min(cuts)]
    return line[: brain.MAX_TITLE].rstrip()


def _one_source(args: argparse.Namespace) -> None:
    given = [args.text is not None, args.file is not None, args.edit]
    if sum(given) > 1:
        raise _err("BRAIN_INVALID_INPUT", "give only one of: text, -, --file or --edit")


def _captured(stream: BinaryIO) -> str:
    """Reads at most one byte over the limit, so a huge input is never held in memory."""
    raw = stream.read(CLI_MAX_BODY_BYTES + 1)
    if len(raw) > CLI_MAX_BODY_BYTES:
        raise _err("BRAIN_INVALID_INPUT", f"body exceeds {CLI_MAX_BODY_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _err("BRAIN_INVALID_INPUT", "the body must be UTF-8 text") from exc
    if not text.strip():
        raise _err("BRAIN_INVALID_INPUT", "the captured body is empty; nothing was written")
    return text


def _from_file(path: str) -> str:
    try:
        with Path(path).expanduser().open("rb") as fh:
            return _captured(fh)
    except OSError as exc:
        raise _err("BRAIN_INVALID_INPUT", f"cannot read --file {path}: {exc.strerror}") from exc


def _from_editor() -> str:
    editor = os.environ.get("EDITOR") or "vi"
    fd, name = tempfile.mkstemp(prefix="bifrost-brain-", suffix=".md")
    os.close(fd)
    try:
        result = subprocess.run([*shlex.split(editor), name], check=False)
        if result.returncode != 0:
            raise _err("BRAIN_INVALID_INPUT", "the editor failed; nothing was written")
        with open(name, "rb") as fh:
            return _captured(fh)
    finally:
        Path(name).unlink(missing_ok=True)


def _body(args: argparse.Namespace) -> str:
    """The body from the one input source given: positional text, `-` (stdin), --file or --edit."""
    _one_source(args)
    if args.edit:
        return _from_editor()
    if args.file is not None:
        return _from_file(args.file)
    if args.text == "-":
        return _captured(sys.stdin.buffer)
    return args.text or ""


def _draft(args: argparse.Namespace) -> brain.NoteDraft:
    text = _body(args).strip()
    title = (args.title or derive_title(text)).strip()
    if not title:
        raise _err("BRAIN_INVALID_INPUT", "give the note text or --title")
    return brain.NoteDraft(
        kind=_kind(args.kind),
        title=title,
        body=text or title,
        tags=tuple(args.tag),
        author=os.environ.get("USER") or "human",
        source="cli",
    )


def _note_slug(title: str) -> str:
    """Same ASCII-folded slug as `brain._note_slug` (private there, so replicated)."""
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")[: brain.MAX_SLUG].strip("-")
    return slug or "note"


def _atomic_create(target: Path, data: bytes) -> None:
    """tmp file (O_NOFOLLOW) + fsync + os.replace; the tmp file never outlives a failure."""
    tmp = target.with_name(f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _write_inbox(vault: Path, draft: brain.NoteDraft, when: datetime) -> Path:
    brain.check_draft(draft, max_body_bytes=CLI_MAX_BODY_BYTES)
    note_id = uuid.uuid4().hex[:8]
    slug = _note_slug(draft.title)
    rel = Path(INBOX) / f"{when.date().isoformat()}-{slug}-{note_id}.md"
    target = brain.safe_vault_path(vault, rel)
    target.parent.mkdir(exist_ok=True)
    meta = {
        "id": note_id,
        "title": draft.title,
        "aliases": [draft.title],
        "project": INBOX,
        "kind": draft.kind,
        "status": "active",
        "date": when.date().isoformat(),
        "created": when.replace(microsecond=0).isoformat(),
        "author": draft.author,
        "source": draft.source,
        "tags": list(draft.tags),
    }
    text = f"{brain.dump_frontmatter(meta)}\n# {draft.title}\n\n{draft.body}\n"
    _atomic_create(target, text.encode())
    return rel


def _write_loose(cfg: BrainConfig, vault: Path, project: str | None, draft: brain.NoteDraft) -> str:
    """A note for a project given by name (or the inbox) when there is no repo to resolve."""
    when = datetime.now().astimezone()
    with brain_git.vault_lock(vault):
        rel = (
            brain.write_note(vault, project, draft, now=when, max_body_bytes=CLI_MAX_BODY_BYTES)
            if project
            else _write_inbox(vault, draft, when)
        )
        with contextlib.suppress(sqlite3.Error):
            brain_index.with_index(
                vault, lambda c: brain_index.record_note(c, vault, rel), time.time(), locked=True
            )
        if not cfg.auto_commit:
            return rel.as_posix()
        wanted = [rel.as_posix()]
        if project is not None:
            wanted.append((Path("projects") / project / f"{project}.md").as_posix())
        targets = brain_git.untracked(vault, wanted)
        _, warning = brain_git.commit_targets(
            vault, project or INBOX, draft.kind, draft.title, targets
        )
    if warning:
        sys.stderr.write(f"warning: {warning}\n")
    return rel.as_posix()


def _log(args: argparse.Namespace) -> int:
    cfg, vault = _config()
    draft = _draft(args)
    if args.project is None and _cwd_root() is not None:
        result = brain.journal_note(Path.cwd(), draft, max_body_bytes=CLI_MAX_BODY_BYTES)
        if result.commit_warning:
            sys.stderr.write(f"warning: {result.commit_warning}\n")
        _out(f"{result.path.as_posix()} ({result.note_id})")
        return 0
    if args.project is None and draft.kind != "note":
        raise _err(
            "BRAIN_PROJECT_REQUIRED",
            f"a {draft.kind} needs a project: run inside a git repository or pass --project",
        )
    _out(_write_loose(cfg, vault, args.project, draft))
    return 0


# ------------------------------------------------------------------ search


def _hit_line(hit: brain_index.Hit) -> str:
    return f"[{hit.kind}] {hit.project}  {hit.title}  ({hit.id})  {hit.path}"


def _search(args: argparse.Namespace) -> int:
    cfg, vault = _config()
    kind = _kind(args.kind) if args.kind else None
    project = None if args.all else args.project or _repo_project(cfg)
    if project is None and not args.all:
        raise _err("BRAIN_PROJECT_REQUIRED", "outside a git repository pass --project or --all")
    status = _status_arg(args)
    since, until = brain_index.day_bounds(args.since, args.until)
    query = brain_index.SearchQuery(
        args.query, project, kind, args.limit, status, args.tag, since, until, args.offset
    )  # fmt: skip
    hits = brain_index.search(vault, query, time.time())
    if args.json:
        _out(json.dumps([dataclasses.asdict(h) for h in hits], ensure_ascii=False, indent=2))
    else:
        for hit in hits:
            _out(_hit_line(hit))
            _out(f"    {hit.snippet}")
    return 0


def _status_arg(args: argparse.Namespace) -> str | None:
    if args.all_status:
        return brain_index.search_status(brain_index.ANY_STATUS)
    return brain_index.search_status(args.status or brain_index.ACTIVE_STATUS)


# ------------------------------------------------------------------ digest


def render_digest(hits: list[brain_index.Hit], days: int) -> str:
    """Markdown grouped by date, then project, then kind; hits come oldest first."""
    if not hits:
        return f"No notes in the last {days} days."
    tree: dict[str, dict[str, dict[str, list[brain_index.Hit]]]] = {}
    for hit in hits:
        tree.setdefault(hit.date, {}).setdefault(hit.project, {}).setdefault(hit.kind, []).append(
            hit
        )
    lines = [f"# Brain digest: last {days} days"]
    for day, projects in tree.items():
        lines += ["", f"## {day}"]
        for project, kinds in projects.items():
            lines += ["", f"### {project}"]
            for kind, group in kinds.items():
                lines += ["", f"#### {kind}", *(f"- {h.title} ({h.id})" for h in group)]
    return "\n".join(lines)


def _digest(args: argparse.Namespace) -> int:
    cfg, vault = _config()
    project = args.project or _repo_project(cfg)
    hits = brain_index.digest(vault, project, args.days, time.time())
    _out(render_digest(hits, args.days))
    return 0


# ------------------------------------------------------------------ reindex


def _reindex(_args: argparse.Namespace) -> int:
    _, vault = _config()
    s = brain_index.reindex(vault, time.time())
    _out(f"indexed={s.indexed} removed={s.removed} unchanged={s.unchanged} skipped={s.skipped}")
    return 0


# ------------------------------------------------------------------ supersede, archive, triage


def _author() -> str:
    return os.environ.get("USER") or "human"


def _report_retirement(result: brain.NoteResult) -> int:
    if result.commit_warning:
        sys.stderr.write(f"warning: {result.commit_warning}\n")
    _out(f"{result.path.as_posix()} ({result.note_id})")
    return 0


def _supersede(args: argparse.Namespace) -> int:
    result = brain.supersede_note(Path.cwd(), args.note_id, args.by, author=_author())
    return _report_retirement(result)


def _archive(args: argparse.Namespace) -> int:
    result = brain.archive_note(
        Path.cwd(), args.note_id, reason=args.reason or "", author=_author()
    )
    return _report_retirement(result)


def _tags(text: str) -> tuple[str, ...]:
    return tuple(t.strip() for t in text.split(",") if t.strip())


def _triage_list(vault: Path) -> int:
    notes = brain.list_inbox(vault)
    if not notes:
        _out("inbox is empty")
    for note in notes:
        _out(f"{note.id}  {note.created}  {note.title}  {note.path}")
    return 0


def _triage(args: argparse.Namespace) -> int:
    cfg, vault = _config()
    if args.note is None and args.project is None:
        return _triage_list(vault)
    if args.note is None or args.project is None:
        raise _err("BRAIN_INVALID_INPUT", "triage needs both --note and --project")
    kind = _kind(args.kind) if args.kind else None
    tags = _tags(args.tags) if args.tags is not None else None
    opts = brain.TriageOptions(
        kind=kind, tags=tags, auto_commit=cfg.auto_commit, max_body_bytes=CLI_MAX_BODY_BYTES
    )
    moved = brain.triage_inbox_note(vault, args.note, args.project, opts)
    _out(f"{moved} ({args.note})")
    return 0


_HANDLERS = {
    "init": _init,
    "log": _log,
    "search": _search,
    "digest": _digest,
    "reindex": _reindex,
    "supersede": _supersede,
    "archive": _archive,
    "triage": _triage,
}


def run(args: argparse.Namespace) -> int:
    return _HANDLERS[args.brain_action](args)


# ------------------------------------------------------------------ doctor


def _git_check(vault: Path) -> connect.Check:
    done = subprocess.run(
        ["git", "-C", str(vault), "rev-parse", "--verify", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
        timeout=brain.GIT_TIMEOUT,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if (vault / ".git").exists() and done.returncode == 0:
        return connect.Check("brain git", True, "vault is a git repository with a commit")
    return connect.Check(
        "brain git", False, "vault is not a healthy git repository", "bifrost brain init <vault>"
    )


def _index_check(diag: brain_index.Diagnostics) -> connect.Check:
    if diag.index_readable:
        return connect.Check("brain index", True, "index.db is readable")
    hint = "bifrost brain reindex"
    if diag.index_error == IDX_MISSING:
        return connect.Check("brain index", True, IDX_MISSING, hint, warning=True)
    return connect.Check("brain index", False, diag.index_error[:200], hint)


def _warn(name: str, detail: str, hint: str) -> connect.Check:
    return connect.Check(name, True, detail[:_DETAIL_MAX], hint, warning=True)


def _health_warnings(diag: brain_index.Diagnostics) -> list[connect.Check]:
    out: list[connect.Check] = []
    if diag.duplicate_ids:
        ids = ", ".join(sorted(diag.duplicate_ids))
        out.append(_warn("brain ids", f"duplicate note ids: {ids}",
                         "give each note a unique id in its front matter"))  # fmt: skip
    if diag.untracked:
        files = ", ".join(diag.untracked[:5])
        out.append(_warn("brain untracked", f"{len(diag.untracked)} untracked: {files}",
                         "commit them in the vault (git add && git commit)"))  # fmt: skip
    return out


def _content_warnings(diag: brain_index.Diagnostics, vault: Path) -> list[connect.Check]:
    out: list[connect.Check] = []
    if diag.oversized:
        files = ", ".join(diag.oversized[:5])
        out.append(_warn(
            "brain oversized",
            f"{len(diag.oversized)} Markdown file(s) over 1 MiB, not indexed: {files}",
            f"split or shorten them, then: git -C {vault} add -A && "
            f"git -C {vault} commit -m 'split oversized notes'",
        ))  # fmt: skip
    if diag.broken_links:
        links = ", ".join(diag.broken_links[:5])
        out.append(_warn(
            "brain links",
            f"{len(diag.broken_links)} wikilink(s) resolve to no note: {links}",
            f"create or fix the target, then: git -C {vault} add -A && "
            f"git -C {vault} commit -m 'fix wikilinks'",
        ))  # fmt: skip
    return out


def _age_days(oldest_ts: float | None) -> int:
    if oldest_ts is None:
        return 0
    return int((time.time() - oldest_ts) // _DAY_S)


def _push_checks(vault: Path) -> list[connect.Check]:
    """Read-only: reports unpushed commits, never runs push or pull."""
    state = brain_git.upstream_state(vault)
    if not state.remote:
        return [_warn(
            "brain push",
            "no git remote configured: the vault exists only on this machine",
            f"git -C {vault} remote add origin <url>",
        )]  # fmt: skip
    if not state.tracking:
        return [_warn("brain push", "current branch has no upstream",
                      f"git -C {vault} push -u origin HEAD")]  # fmt: skip
    if not state.unpushed:
        return []
    age = _age_days(state.oldest_ts)
    detail = f"{state.unpushed} commit(s) not pushed; oldest {age} day(s) old"
    return [_warn("brain push", detail, f"git -C {vault} push")]


def _inbox_day(name: str) -> date | None:
    match = _INBOX_DAY_RE.match(name)
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _stale_inbox_checks(vault: Path) -> list[connect.Check]:
    limit = date.today() - timedelta(days=INBOX_STALE_DAYS)
    stale = [
        p.name
        for p in sorted((vault / INBOX).glob("*.md"))
        if (day := _inbox_day(p.name)) is not None and day < limit
    ]
    if not stale:
        return []
    detail = (
        f"{len(stale)} inbox note(s) older than {INBOX_STALE_DAYS} days: {', '.join(stale[:5])}"
    )
    hint = (f"triage them (bifrost brain triage), then: git -C {vault} add -A && "
            f"git -C {vault} commit -m 'triage inbox'")  # fmt: skip
    return [_warn("brain inbox", detail, hint)]


def verify() -> list[connect.Check]:
    """Doctor's brain checks: `[]` unless `[brain].vault_path` is set; never raises."""
    try:
        cfg = load_config()
        if cfg.vault_path is None:
            return []
        vault = check_vault_path(cfg.vault_path, _cwd_root())
        if not vault.is_dir():
            return [connect.Check("brain vault", False, f"missing: {vault}", "bifrost brain init")]
        diag = brain.diagnostics(vault)
    except BifrostError as e:
        return [connect.Check("brain vault", False, str(e)[:200])]
    return [
        connect.Check("brain vault", True, str(vault)),
        _git_check(vault),
        _index_check(diag),
        *_health_warnings(diag),
        *_content_warnings(diag, vault),
        *_push_checks(vault),
        *_stale_inbox_checks(vault),
    ]
