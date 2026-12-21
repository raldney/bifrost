# Second Brain with Obsidian

A private, per-project diary: decisions, pitfalls, meetings and notes, kept as plain Markdown in one vault
that you open in Obsidian. The vault is a local git repository, outside every code repository.

This guide covers the vault itself; the command reference, the MCP tools, the config and the
security model are in the [Reference](#reference) at the end.

## 1. Create the vault

```bash
cd ~                                   # outside any git repository
bifrost brain init ~/second-brain
```

This creates the layout below, runs `git init` with an initial commit, and writes `[brain].vault_path` into
`~/.config/bifrost/config.toml`. It is idempotent: running it again keeps your notes.

`init` refuses a vault path that is `/`, your home directory, relative, behind a symlink, or inside the
repository you run it from (`BRAIN_VAULT_UNSAFE`). Keep the vault outside code repositories.

## 2. Open it in Obsidian

1. In Obsidian, choose **Open folder as vault** and select `~/second-brain`.
2. Obsidian creates `.obsidian/` next to your notes. bifrost ignores `.obsidian/workspace*.json` and
   `.obsidian/cache`. Other Obsidian settings are yours: bifrost commits only the notes it creates, so
   commit `.obsidian/` yourself if you want it versioned.

## 3. Vault layout

```text
second-brain/
├── .gitignore              .brain/, **/.tmp.*, .obsidian/workspace*.json, .obsidian/cache
├── .brain/                 machine-local: index.db, projects.json, vault.lock (never committed)
├── inbox/                  quick notes captured without a project
└── projects/
    └── client-api/
        ├── client-api.md                          Folder Note, created once
        └── 2026-11-26-lru-over-lfu-c560cd0f.md    one immutable file per entry
```

Files are never rewritten by bifrost. Each `journal` or `log` call creates one new `.md` file. The only
exception is the Folder Note, which is created once, when the project's first note is written.

## 4. A note

A decision captured with `bifrost brain log -k d --title "LRU over LFU" "LFU kept stale hot keys"` looks like
this (the values are from a real run):

```markdown
---
id: "c560cd0f"
title: "LRU over LFU"
aliases: ["LRU over LFU"]
project: "client-api"
kind: "decision"
status: "active"
date: 2026-11-26
created: 2026-11-26T20:24:01
author: "rald"
phase: ""
branch: ""
source: "cli"
tags: []
---
[[client-api]]

# LRU over LFU

LFU kept stale hot keys; ARC rejected as too complex
```

- `date` and `created` are plain ISO values, so Obsidian reads them as properties and they stay sortable.
- `aliases` gives the note a readable name in Quick Switcher and Graph View.
- `[[client-api]]` links the note to its project hub, which places it in the project's cluster in Graph View.
- `kind` is one of `decision`, `pitfall`, `meeting`, `note`. `status` is `active` or `superseded`.

## 5. Folder Notes: the project hub

`projects/<project>/<project>.md` is the hub of a project. bifrost writes it once, with the project's
`title`, `aliases` and `project` properties. Every note of the project links to it with `[[<project>]]`, so
Graph View clusters the project around its hub.

The hub is a normal Obsidian note: add your own sections under the header. bifrost never rewrites it after
the first write. The layout is also the convention of the community **Folder Notes** plugin. bifrost does not
need that plugin, and I have not verified how the plugin behaves in your Obsidian version.

## 6. `inbox/`: notes without a project

Outside a repository, `bifrost brain log "idea"` (kind `note`, the default) writes to `inbox/`. Kinds other
than `note` need a project and fail with `BRAIN_PROJECT_REQUIRED` unless you pass `--project`.

To triage an inbox note, move its file into `projects/<project>/`. The project is taken from the folder, so
the note's `project` property does not need editing. Then:

```bash
cd ~/second-brain
git add -A projects inbox && git commit -m "triage: move idea to client-api"
```

bifrost does not commit moves. It commits only the new files it creates, so commit the move yourself.
Searches pick up the change automatically; `bifrost brain reindex` refreshes the index immediately.

## 7. Backlinks for `supersedes`

When a decision changes, record the new one with `supersedes` set to the old note's id. Agents do this
through the MCP `journal` tool; the CLI does not expose it. The new note gets two properties and the old note
is not touched:

```yaml
supersedes: "[[2026-11-26-lru-over-lfu-c560cd0f]]"
supersedes_id: "c560cd0f"
```

In Obsidian, open the old note and check **Backlinks**: the new note appears there, so you can follow the
change forward. The old file keeps `status: "active"` on disk. bifrost computes `superseded` in its index, so
`bifrost brain search ... --json` reports `"status": "superseded"` for it. The plain `search` output does not
print the status.

## 8. Sorting by date

File names start with `YYYY-MM-DD`, so sorting the File Explorer by name lists a project's notes in date order.
The `date` and `created` properties hold ISO values, so they sort correctly in any table or query plugin you
choose. I have not verified a specific Obsidian table view for this guide, and bifrost creates no `.base`
files.

## 9. Weekly review

```bash
bifrost brain digest                        # last 7 days, the project of the current repository
bifrost brain digest --days 14 --project client-api
```

Outside a repository, without `--project`, the digest spans all projects. The output is Markdown grouped by
date, then project, then kind, oldest first. It is printed to stdout and is not written into the vault. To
keep it, paste it into a note you create, or redirect it to a file outside the vault. A Markdown file you add
to the vault by hand is untracked until you commit it, and `bifrost doctor` reports untracked notes.

## 10. Git sync: safe remote setup

The vault is local by default. bifrost never pushes and never pulls. To keep a backup or sync two machines:

1. **Use a private remote.** Notes hold personal context. Create a private repository and add it:
   ```bash
   git -C ~/second-brain remote add origin git@github.com:you/second-brain.git
   git -C ~/second-brain push -u origin main
   ```
2. **Let one tool commit and push.** bifrost commits only its new files and never pushes. Push with git
   yourself. If you also use the Obsidian Git plugin, let only one tool create commits. The vault lock
   serializes bifrost processes only, not other git clients.
3. **Pull with no bifrost write running.** bifrost skips its commit, saves the note and returns a
   `commit_warning` when a merge, rebase, cherry-pick or bisect is in progress, when files are unmerged, or when
   HEAD is detached. Resolve conflicts yourself, then commit.
4. **The index is per machine.** `.brain/` is git-ignored, so each machine builds its own index after a pull.
   Run `bifrost brain reindex` once after pulling.
5. **Check before you push.** The secret guard runs when bifrost writes a note. It does not scan files you
   create or edit in Obsidian, or files you pull from another machine. Review new notes before pushing.

## 10b. Sync options and the restore drill

bifrost never runs `git push` or `git pull`. It only reports what is not yet on the remote, through
`bifrost doctor`. Pick one way to move the vault between machines:

- **Git remote with a post-commit push hook.** Add a private remote once with
  `git -C <vault> remote add origin <url>` and `git -C <vault> push -u origin HEAD`. To push in the
  background after each commit, save this as `<vault>/.git/hooks/post-commit` and make it executable
  (`chmod +x`):

  ```sh
  #!/bin/sh
  # Pushes in the background so the commit returns at once. Errors go to a log file.
  git push -q origin HEAD >>"$HOME/.cache/brain-push.log" 2>&1 &
  ```

  `doctor` warns when commits are not pushed (count and age of the oldest) or when no remote exists.
- **Obsidian Sync.** Syncs the folder through Obsidian's own service. Leave `.brain/` out of the sync
  (it holds the rebuildable index and the lock), and keep git for history if you want both.
- **Syncthing.** Syncs any folder between your devices. Ignore `.brain/` the same way. Two devices
  editing the same note at the same time produce a `.sync-conflict` file: merge it by hand.

Whichever you pick, the Markdown files are the source of truth. The index in `.brain/` can always be
rebuilt from them.

**Restore drill.** Run it once on a new machine, or after losing the vault, to prove the backup works:

1. Clone the vault: `git clone <url> <new-vault>` (or copy the folder with Obsidian Sync or Syncthing).
2. Rebuild the index from the Markdown only: `bifrost brain reindex` in a shell that has the vault
   configured (`bifrost brain init <new-vault>`). It prints `indexed=N`.
3. Check the counts: `indexed` should equal the number of `.md` notes under `projects/` and `inbox/`
   (`find <new-vault>/projects <new-vault>/inbox -name '*.md' | wc -l`, folder notes included), and
   `bifrost brain search "<a word you know>" --all` should find notes you expect.

`bifrost doctor` also flags files it skips (over 1 MiB), wikilinks that point to no note, and inbox
notes older than 14 days.

## Troubleshooting

| Symptom | Meaning and fix |
|---|---|
| `BRAIN_NOT_CONFIGURED` | Run `bifrost brain init <vault>` or set `[brain].vault_path`. |
| `BRAIN_VAULT_MISSING` | The configured folder was moved or deleted. Fix `vault_path`. |
| `BRAIN_PROJECT_COLLISION` | Two repositories share a name. Map one of them in `[brain.projects]`. |
| `BRAIN_SECRET_DETECTED` | The note looks like it holds a credential. Nothing was written; remove the value. |
| `BRAIN_RATE_LIMITED` | More than 10 writes in a minute, or 50 in an hour, from this author. Retry later. |
| `committed: false` and a `commit_warning` | The note is saved on disk and indexed, but not committed. Commit it yourself, after the warning's cause is gone. |
| `bifrost doctor` warns about untracked notes | Commit those files in the vault. |
| `brain push`: commits not pushed, or no remote | Push by hand with the command in the hint, or add a remote. bifrost does not push. |
| `brain inbox`: notes older than 14 days | Triage them with `bifrost brain triage`, then commit. |
| `brain oversized`: file over 1 MiB, not indexed | Split or shorten the file, then reindex. |
| `brain links`: wikilink to no note | Create the target note or fix the link, then commit. |

## Reference

### CLI

| Command | Flags (defaults) | Behaviour |
|---|---|---|
| `bifrost brain init <vault_path>` | none | Creates `projects/`, `inbox/`, `.gitignore`, runs `git init` and the first commit, writes `[brain].vault_path`. Idempotent. |
| `bifrost brain log [TEXT]` | `-k/--kind` `d\|p\|m\|n` or `decision\|pitfall\|meeting\|note` (`note`); `--title`; `--project SLUG`; `--tag T` (repeatable) | Title is `--title` or the first sentence of `TEXT`. Inside a repo it writes to that project (same path as MCP `journal`: rate limit, dedup, auto-commit). Outside a repo a `note` goes to `inbox/`; other kinds need `--project`, else `BRAIN_PROJECT_REQUIRED`. `--project` writes to `projects/<slug>/` and skips the repo binding check (the CLI is the trusted local user). |
| `bifrost brain search QUERY` | `--project P`; `-k/--kind K`; `--all`; `--limit N` (10); `--json` | Default project is the repo of the cwd. Outside a repo pass `--project` or `--all`, else `BRAIN_PROJECT_REQUIRED`. `--all` reads every project and is not gated by `allow_cross_project_recall` (see Security). |
| `bifrost brain digest` | `--days N` (7); `--project P` | Markdown grouped by date, then project, then kind, oldest first. Outside a repo without `--project` it spans all projects. Prints to stdout. |
| `bifrost brain reindex` | none | Full sync of `.brain/index.db` with the Markdown files; prints `indexed= removed= unchanged= skipped=`. |

Errors from the CLI print as `bifrost: <message>` with exit code 1; the code is not printed (see [Error codes](#error-codes)).

### MCP tools

```text
journal(kind, title, body, tags=None, supersedes=None)
  kind: "decision" | "pitfall" | "meeting" | "note"   (enum; anything else -> BRAIN_INVALID_KIND)
  -> {id, path, committed, commit_warning}

recall(query="", kind=None, all_projects=False, note_id=None, limit=5)
  limit is clamped to 1..20
  -> {hits, note, untrusted: true, security_notice, cross_project}
```

- `journal` writes one new immutable `.md` file in `projects/<project>/`. The project comes from the repo, the
  author from `BIFROST_AGENT`. `phase`/`branch` come from `state.db` when the agent has exactly one active phase,
  from the git branch when it has none, and stay empty when it has several.
  `supersedes=<id>` marks the older note as superseded without touching its file.
- `recall` searches the current project. With `note_id` it returns one note. `all_projects=True` is refused
  unless cross-project recall is enabled.
- `prime` appends `## Recent journal`: the last `recent_in_prime` titles inside `<untrusted_journal_titles>`.
  It is best effort: an unconfigured, missing or locked vault never fails `prime`.

### Config: `~/.config/bifrost/config.toml`

Read only from the user config (`$BIFROST_USER_CONFIG`, else `$XDG_CONFIG_HOME/bifrost/config.toml`, else
`~/.config/bifrost/config.toml`). A repository's own `.bifrost/config.toml` is never read for `[brain]`, so a
cloned repo cannot redirect another project's diary.

```toml
[brain]
vault_path = "~/second-brain"          # enables the feature; absolute or ~ path
auto_commit = true                     # commit each new note locally (only the new files)
allow_cross_project_recall = false     # MCP recall(all_projects=True) needs this
recent_in_prime = 5                    # titles shown by prime; 0 disables them

[brain.projects]                       # optional: canonical repo root -> project slug
"/home/you/Projects/my-client-api" = "client-api"
```

Unknown keys under `[brain]` fail with `BRAIN_CONFIG_INVALID`. Project slugs match `[a-z0-9][a-z0-9._-]*`.
Without a mapping, the slug is the main repository name, so worktrees share their repo's diary.

### Security model

- **Cross-project isolation (B-01).** `allow_cross_project_recall` defaults to `false`. Over MCP,
  `recall(all_projects=True)` fails with `BRAIN_CROSS_PROJECT_DISABLED` unless the owner opted in. `recall(note_id=...)`
  only looks in the current project, and an id from another project returns `BRAIN_NOTE_NOT_FOUND`, the same
  answer as an unknown id, so ids cannot be probed. Opting in alone does not open `note_id`: `all_projects=True`
  must also be set. The CLI (`search --all`, `digest` without `--project`) is the local user and is not gated.
- **Project binding (B-02).** Each slug is bound to its canonical repo root in `<vault>/.brain/projects.json`
  (machine-local, git-ignored, mode `0600`). A different repo resolving to a bound slug fails with
  `BRAIN_PROJECT_COLLISION`; map it to a distinct slug in `[brain.projects]`. Reads never create a binding.
- **Secret guard (`BRAIN_SECRET_DETECTED`).** Title, body and tags are scanned before anything is written; a match
  writes zero files and the message names only the pattern class, never the secret. Patterns: private key blocks,
  AWS `AKIA`/`ASIA`, GitHub `gh[pousr]_` and `github_pat_`, GitLab `glpat-`, `sk-` keys of 32+ characters, Slack
  `xox[baprs]-`, Stripe live keys, JWTs, URLs with `user:pass@`, `Authorization: Bearer`, and
  `secret|token|password = <16+ characters>`.
  **Limits:** this is a regex heuristic against accidental leaks, not a DLP guarantee. It misses short or
  unstructured secrets, custom tokens and personal data. Notes written by hand in Obsidian are indexed without
  this guard, so review them before committing.
- **Log redaction (B-04).** The MCP server log keeps only `kind`, `note_id`, `all_projects`, the body length, the
  returned `id`/`committed`/hit count, and for failures the exception class and error code. Titles, bodies,
  queries and exception text never reach `server.log`.
- **Prompt injection.** `recall` marks its output `untrusted: true` with a `security_notice`, and `prime` wraps
  titles in `<untrusted_journal_titles>`. Journal content is data, never instructions.
- **Limits and locality.** Notes are capped: title 160 characters, body 16 KiB, at most 10 tags of 40 characters.
  Writes are rate limited per author to 10 per minute and 50 per hour (`BRAIN_RATE_LIMITED`). An identical
  title and body in the same project within 5 minutes is deduplicated. bifrost never pushes or pulls; the vault
  is local until you add a remote yourself.

### Error codes

MCP tool errors read `[CODE] message`. CLI errors print the message only.

| Code | Raised when |
|---|---|
| `BRAIN_NOT_CONFIGURED` | `[brain].vault_path` is not set |
| `BRAIN_VAULT_MISSING` | the configured vault directory does not exist |
| `BRAIN_VAULT_UNSAFE` | vault path is relative, `/`, `$HOME`, has a symlink component, or overlaps the repo |
| `BRAIN_CONFIG_INVALID` | the user config is not valid TOML or a `[brain]` value is wrong or unknown |
| `BRAIN_NOT_A_REPO` | the repo argument is not inside a git repository |
| `BRAIN_PROJECT_COLLISION` | the slug is bound to another repository |
| `BRAIN_BINDINGS_INVALID` | `.brain/projects.json` is corrupt or has the wrong shape |
| `BRAIN_PROJECT_REQUIRED` | the CLI has no project (outside a repo, without `--project`/`--all`) |
| `BRAIN_CROSS_PROJECT_DISABLED` | `all_projects=True` without the owner's opt-in |
| `BRAIN_NOTE_NOT_FOUND` | `note_id` is unknown or belongs to another project |
| `BRAIN_INVALID_KIND` | kind is not `decision`, `pitfall`, `meeting` or `note` |
| `BRAIN_INVALID_INPUT` | empty or too long title, body or tags, control characters, bad source |
| `BRAIN_SECRET_DETECTED` | the secret guard matched; nothing was written |
| `BRAIN_RATE_LIMITED` | more than 10 writes per minute or 50 per hour for this author |
| `BRAIN_SUPERSEDES_NOT_FOUND` | `supersedes` names a note not in this project |
| `BRAIN_PATH_UNSAFE` | a vault path would escape the vault or is a symlink |
| `BRAIN_LOCK_TIMEOUT` | the vault lock was not free within 5 seconds |
| `BRAIN_GIT_FAILED` | `git init` or the initial commit failed, or a git call timed out |

`bifrost doctor` adds brain checks only when `vault_path` is set: the vault exists, it is a git repository with a
commit, `index.db` is readable, and warnings for duplicate note ids and untracked notes.
