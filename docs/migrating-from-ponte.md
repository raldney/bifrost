# Migrating from `ponte` to `bifrost`

The tool was renamed from `ponte` to `bifrost`. Everything it keeps outside its own code changed
name with it, so each machine and each target repository needs one migration pass.

| What | Before | After |
|---|---|---|
| CLI and MCP launcher | `bin/ponte`, `bin/ponte-server` | `bin/bifrost`, `bin/bifrost-server` |
| State (per machine) | `~/.local/state/ponte/<repo>-<hash>/` | `~/.local/state/bifrost/<repo>-<hash>/` |
| Config directory (in the target repo) | `.ponte/` | `.bifrost/` |
| Plan-table markers | `<!-- ponte:fila:inicio -->` / `fim` | `<!-- bifrost:fila:inicio -->` / `fim` |
| Pre-commit hook signature | `# ponte-hook:` | `# bifrost-hook:` |
| MCP server name | `ponte` (tools `mcp__ponte__*`) | `bifrost` (tools `mcp__bifrost__*`) |
| Environment variables | `PONTE_*` | `BIFROST_*` |

`bifrost migrate` does the mechanical part. It is idempotent, never overwrites data (when the
old and the new both exist it stops at a warning), and `--dry-run` only reports.

## Before you start

- **Close every agent session** that uses the tool on this machine (Claude Code, Gemini, Codex,
  opencode). A running MCP server keeps the state database open, and it is still the old
  launcher.
- Nothing has to be approved or merged first: phases, reviews and claims travel inside the state
  database and come back exactly as they were.

## Step by step (run on every machine)

### 1. Update the tool

```bash
cd ~/Projects/ponte            # wherever the tool is cloned on this machine
git remote set-url origin git@github.com:raldney/bifrost.git   # the GitHub repo was renamed
git pull                       # brings the rename
uv sync --extra server
```

GitHub redirects the old URL for now, but the redirect breaks if a new repository named `ponte`
is ever created under the same account, so update the remote anyway.

### 2. Fix the command on your PATH

The old symlink points to `bin/ponte`, which no longer exists.

```bash
rm -f ~/.local/bin/ponte ~/.local/bin/ponte-server
ln -s ~/Projects/ponte/bin/bifrost ~/.local/bin/bifrost
bifrost --help                 # confirms the new command answers
```

### 3. Update the target repository first (second machine onwards)

The `.ponte/` → `.bifrost/` rename and the plan markers are committed **once**, from the first
machine (step 5). On every other machine, pull that commit **before** migrating, so the
migration does not redo the rename locally:

```bash
cd <target-repo>
git pull
```

On the first machine, skip this step.

### 4. Migrate

```bash
cd <target-repo>               # the main checkout, not a phase worktree
bifrost migrate --dry-run      # shows each step, changes nothing
bifrost migrate
```

What each line of the output means:

| Line | What it did |
|---|---|
| `state` | Moved `~/.local/state/ponte/<repo>-<hash>/` to `~/.local/state/bifrost/` (database, sync metadata, server log). An empty new database created by accident is kept aside as `<repo>-<hash>.vazio-<timestamp>`. |
| `config directory` | Renamed `.ponte/` to `.bifrost/` with `git mv` (staged, not committed). |
| `plan markers` | Rewrote the `ponte:fila:` markers in tracked files (not staged). |
| `pre-commit hook` | Rewrote a hook that carried the old signature. A hook that is not the tool's is left alone. |
| `<client>: registration` | Registered `bifrost` with the same repository and agent id, then removed `ponte`. If registering fails, the old one is kept. |
| `mentions`, `environment` | Warnings only: see step 6. |

Markers: `ok` migrated, `--` nothing to do, `!!` warning (read it), `XX` failed (exit code 1).

### 5. Commit the repository changes (first machine only)

```bash
git status                     # .ponte/ -> .bifrost/ staged; plan files modified
git add -A .bifrost docs       # adjust the paths to where your plans live
git commit -m "chore: rename ponte to bifrost"
git push
```

Phase branches already in progress still carry `.ponte/`. They pick up the rename when they
take the base branch (merge or rebase); git follows the directory rename.

### 6. Rewrite what the migration only points at

`bifrost migrate` does not edit your documents or settings. Go through the files listed under
`mentions` and fix what refers to the tool:

- **Tool names in permissions and prompts**: `mcp__ponte__*` → `mcp__bifrost__*`
  (`.claude/settings.json`, `.claude/settings.local.json`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`,
  agent definitions in `.claude/agents/` and `~/.claude/agents/`).
- **Commands in docs and scripts**: `ponte status` → `bifrost status`, and so on.
- **Environment variables** exported in your shell profile or CI: `PONTE_REPO`, `PONTE_AGENT`,
  `PONTE_DB`, ... → `BIFROST_REPO`, `BIFROST_AGENT`, `BIFROST_DB`, ...
- **Comments inside `.bifrost/config.toml`**: cosmetic.

Do **not** change the `[sync]` `destino` just because it contains the word `ponte` (for example
`s3://bucket/ponte`). It is the address where the snapshots already live; renaming it without
moving the remote data makes `sync pull` find nothing.

The word also matches unrelated text (it is Portuguese for "bridge"), so some listed files need
no change.

### 7. Check

```bash
bifrost doctor                 # no "old name (ponte)" line; registrations ok
bifrost status                 # the same phases as before
```

Then reopen the agent sessions. Each client must show the `bifrost` server and no `ponte` one.

## If something goes off script

| Symptom | Cause | Fix |
|---|---|---|
| `state` says both directories hold phases | A new database was populated before migrating. | Decide which one is right and remove or rename the other directory by hand, then run `bifrost migrate` again. |
| `config directory` says both exist | `.bifrost/` was created (by `git pull` or `bifrost init`) while local files remained in `.ponte/`. | Move what you still need from `.ponte/` into `.bifrost/` and delete `.ponte/`. |
| `<client>: registration` points to another repository | That client keeps one global registration, made for a different repo. | Run `bifrost migrate` in that repository, or `bifrost connect --client <client>` here. |
| `bifrost status` is empty after migrating | The state was not on this machine under the old name. | `bifrost sync pull` (if `[sync]` is configured) or `bifrost state import`. |
| A commit fails with `ponte: not found` | The hook still calls the old launcher. | `bifrost install-hook` (it recognizes and rewrites the old hook). |
| `doctor` shows `old name (ponte)` | Something is still under the old name. | `bifrost migrate`. |

## Later, if you also rename the tool's own folder

The hook and the MCP registrations store the absolute path of the launcher. After moving the
clone (for example `~/Projects/ponte` → `~/Projects/bifrost`):

```bash
ln -sf ~/Projects/bifrost/bin/bifrost ~/.local/bin/bifrost
cd <target-repo>
bifrost install-hook           # rewrites the launcher path in the hook
bifrost connect --force        # rewrites the launcher path in the registrations
```

`connect --force` registers the default agent id of each client; pass `--client X --agent ID`
for a custom one. The state does not move: its directory is named after the target repository,
not after the tool's folder.
