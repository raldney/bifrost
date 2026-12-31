<p align="center">
  <img src="docs/assets/bifrost-banner.svg" alt="bifrost: a three-banded bridge over a night sky" width="100%">
</p>

<p align="center">
  <em>The gods built a burning bridge from Midgard to Asgard, and set Heimdall at its end<br>
  so that nothing would cross it unseen.</em><br>
  <sub>after the Prose Edda, <i>Gylfaginning</i></sub>
</p>

<p align="center">
  <a href="docs/quickstart.md">Quickstart</a> ·
  <a href="#2-installation">Install</a> ·
  <a href="#6-one-phase-end-to-end">One phase, end to end</a> ·
  <a href="#8-reference">Reference</a> ·
  <a href="#94-second-brain-bifrost-brain">Second Brain</a> ·
  <a href="#13-terminal-ui">Terminal UI</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="docs/migrating-from-ponte.md">Migrating from <code>ponte</code></a>
</p>

---

**bifrost** coordinates several coding agents (Claude, Gemini, Codex, opencode…) working on one git
repository. Each agent takes a **phase** (a unit of work) on its own branch and worktree, hands it in with a
structured **review**, and the owner merges it into the integration branch. On the way, bifrost **refuses**
what must not happen: two phases in the same lane, a file outside the phase's scope, a dirty tree, a merge
that is not really in git.

It calls no LLM. It is a SQLite database plus deterministic rules that answer one question well: *what can
cross right now?*

> [!TIP]
> New here? The [quickstart](docs/quickstart.md) gets you from zero to a registered queue in three commands.
> Coming from the old name, `ponte`? Run `bifrost migrate` and follow
> [docs/migrating-from-ponte.md](docs/migrating-from-ponte.md).

### The saga in one table

The names below are a mnemonic, not new commands. Every command and field in this README keeps its plain name.

| In the saga | In bifrost |
|---|---|
| **Midgard**, where the work is done | each phase's own branch and worktree (`.claude/worktrees/<branch>`) |
| **Asgard**, where the work must arrive | the integration branch (a phase's `base_branch`) |
| **Bifröst**, the only way across | review, then merge, checked in git at every step |
| **Heimdall**, the watchman | the guards: `bifrost guard` at commit time, `request_review`, the merge check |
| **The Norns**, who weave what comes next | `plan sync` and `ready_work`: the plan becomes the queue |
| **The Thing**, the assembly that judges | the reviewer's verdict: `approved`, `changes_requested`, `blocked`, `merged` |
| **Gjallarhorn**, the horn that warns | `bifrost watch --notify` and `bifrost wait` |
| **Runestones**, what outlasts a lifetime | durable memory in `.bifrost/memory.jsonl` (`remember`, `prime`) |
| **Mímir**, keeper of the well of wisdom | private Second Brain vault in Markdown (`journal`, `recall`, `bifrost brain`) |
| **Yggdrasil**, the tree linking all realms | multi-project Dashboard tab in `bifrost tui` (`d` / `v`) |

## Contents

1. [How it works](#1-how-it-works)
2. [Installation](#2-installation)
3. [Weaving the plan: phases](#3-weaving-the-plan-phases)
4. [Connecting the agents](#4-connecting-the-agents)
5. [Smoke test](#5-smoke-test)
6. [One phase, end to end](#6-one-phase-end-to-end)
7. [Day-to-day operation](#7-day-to-day-operation)
8. [Reference](#8-reference)
9. [State across machines: sync, mirror and memory](#9-state-across-machines-sync-mirror-and-memory)
10. [Docs check](#10-docs-check)
11. [Troubleshooting](#11-troubleshooting)
12. [Known limitations](#12-known-limitations)
13. [Terminal UI](#13-terminal-ui)
14. [Development](#14-development)

---

## 1. How it works

*One crossing at a time, and the watchman sees every one.*

Four roles. The first two are agents; the other two are usually you.

| Role | Typical agent id | What it does |
|---|---|---|
| **Implementer** | `gemini-1` | `ready_work` → `start_phase` → works and commits → `request_review` → reads the `inbox` |
| **Reviewer** | `claude-1` | `list_pending` → `claim_review` → `submit_review` |
| **Owner** | you | runs `bifrost merge` at a terminal, and gives `--user-ok` on critical phases |
| **Orchestrator** | you or an agent | writes the plan, runs `plan sync`, follows `status` |

```
 Implementer                     bifrost (database + git)                      Reviewer
   │  ready_work ──────────────▶ queue: what is unblocked                       │
   │  start_phase(app-1.4) ────▶ claim + branch + worktree                      │
   │  ...works, commits...                                                      │
   │  request_review ──────────▶ checks: clean tree, commits, scope, gate       │
   │                             review PENDING ─────────────────▶ list_pending │
   │                                                              claim_review  │
   │                                                              submit_review │
   │  inbox ◀───────── verdict: approved | changes_requested | blocked ─────────┘
   │  ack
 owner: bifrost merge app-1.4  →  merge --no-ff into the base, push, verified in git  →  MERGED
```

The state lives in `~/.local/state/bifrost/<name>-<hash>/state.db` (or under `$XDG_STATE_HOME/bifrost/`
when that variable is set), outside any repository. The hash comes
from the common git directory: every worktree of a repository shares one database, and two repositories with
the same name in different folders never mix.

Each **phase** has instructions, a `base_branch` (the integration branch), a `lane`, a scope (`touches`), a
priority and dependencies. Its **status is derived** from the database, never stored:

```mermaid
stateDiagram-v2
    [*] --> OPEN: plan sync registers the phase
    OPEN --> IN_PROGRESS: start_phase
    IN_PROGRESS --> ABANDONED: claim expired, no sign of life
    ABANDONED --> IN_PROGRESS: another agent takes it
    IN_PROGRESS --> IN_REVIEW: request_review
    IN_REVIEW --> CHANGES_REQUESTED: changes_requested
    CHANGES_REQUESTED --> IN_REVIEW: request_review, next round
    IN_REVIEW --> BLOCKED: blocked
    BLOCKED --> IN_REVIEW: request_review once unblocked
    IN_REVIEW --> APPROVED: approved
    APPROVED --> MERGED: owner merges, verified in git
    APPROVED --> CHANGES_REQUESTED: merge conflict or failed merge check
    OPEN --> DROPPED: bifrost abandon
    ABANDONED --> DROPPED: bifrost abandon
    CHANGES_REQUESTED --> DROPPED: bifrost abandon
    BLOCKED --> DROPPED: bifrost abandon
    MERGED --> [*]
    DROPPED --> [*]
```

After `max_rounds` returns (default 3), `request_review` is refused until the owner runs
`bifrost grant-round <phase>`.

### 1.1 A full cycle, with every actor

```mermaid
sequenceDiagram
    participant I as Implementer
    participant B as bifrost (database and git)
    participant R as Reviewer
    participant O as Owner

    I->>B: ready_work
    B-->>I: phases whose dependencies are merged
    I->>B: start_phase
    B-->>I: claim, branch, worktree, touches
    Note over I: works inside touches and commits
    I->>B: request_review (summary, tests)
    Note over B: clean tree, commits, scope, review_gate
    B-->>R: list_pending shows the review
    R->>B: claim_review (refused for the author)
    R->>B: submit_review
    B-->>I: the verdict waits in the inbox
    I->>B: ack
    alt changes_requested
        I->>B: fixes, then request_review again
        Note over B: after max_rounds the owner must run grant-round
    else approved
        O->>B: bifrost merge (interactive terminal, y/N, --user-ok if critical)
        Note over B: head check, merge --no-ff, [merge].checks on the result, push, ancestor check
        B-->>I: phase MERGED, dependents unblock
    end
```

Nobody has to poll: `bifrost wait --inbox <agent>` or `bifrost wait --reviews` blocks until something
happens, and `bifrost watch --notify` prints (and announces) every event.

### 1.2 Where the state lives

```mermaid
flowchart LR
    subgraph docs[Documents in the repository]
        F[plans, units and specs with front matter]
    end
    subgraph local[Your machine]
        DB[(state.db in ~/.local/state/bifrost)]
        EJ[.bifrost/state.jsonl]
        MJ[.bifrost/memory.jsonl]
    end
    S3[(snapshots: s3:// or dir:)]

    F -- bifrost plan sync --> DB
    DB -- bifrost state export --> EJ
    EJ -- bifrost state import, additive --> DB
    DB -- remember and prime --> MJ
    DB -- bifrost sync push, also automatic from the MCP server --> S3
    S3 -- bifrost sync pull, server stopped --> DB
    F -- bifrost docs check --> W[errors and warnings]
    DB -- merged phases --> W
```

### 1.3 Side channels (a workspace convention, not a bifrost feature)

bifrost only knows its database and git. Real workspaces often add two things around it:

- **File notes** (for example a `.handoff/` folder outside git). The receiver only sees a note when it runs
  the script that reads it; nothing is pushed into a running session.
- **Sub-agents.** A sub-agent has no bifrost tools, so the main session calls `claim_review` and
  `submit_review` for it, after checking the sub-agent's findings against the files.

Use the database (`request_review`, `submit_review`, `remember`) for anything that must be authoritative and
visible to every agent. Treat file notes as a side channel that may not have been read yet.

---

## 2. Installation

*Raise the bridge once per machine.*

**Prerequisites:** `git`, [`uv`](https://docs.astral.sh/uv/) and Python 3.14 (`uv` downloads it if missing).
The target repository needs an `origin` and a published integration branch.

**The short way.** Once bifrost is installed (below), one command in the target repository creates the
project and puts a first task in its queue; `N` in `bifrost tui` is the same thing as a form:

```bash
cd ~/code/my-app
bifrost new "Login page" --task "Build the login page with e-mail validation."
```

It runs `init` when the repository has no config, writes the task as a unit under `docs/plans/units/`
(`--touches 'src/**'` narrows what the task may change; the default is the whole repository), commits those
files without pushing (`--no-commit` leaves them for you) and runs the first `plan sync` on the current branch
(`--base-branch` names another). The steps below are the same thing by hand, for a plan with many units.

bifrost is not published as a package yet (`pyproject.toml` has `package = false`). Run it from a checkout:

```bash
git clone git@github.com:raldney/bifrost.git ~/code/bifrost
cd ~/code/bifrost
make install                                             # dependencies into .venv, `bifrost` on your PATH
bifrost doctor                                           # from any directory: checks the installation
```

The project is managed with [uv](https://docs.astral.sh/uv/) (`uv.lock` is the lock file; Poetry and plain
`pip install` are not supported), and the `Makefile` wraps it: `make` alone lists every command.

`make install` links `bifrost` and `bifrost-server` into `~/.local/bin` (another folder:
`make install BIN_DIR=/some/bin`), and says so when that folder is not on your `PATH`. The links point to this
checkout, so a `git pull` is the update; run `make install` again when the dependencies change.
`make uninstall` removes the two links and nothing else. By hand, the minimum is `uv sync --extra server` and
`ln -s ~/code/bifrost/bin/bifrost ~/.local/bin/bifrost`.

`bin/bifrost` (CLI) and `bin/bifrost-server` (what the MCP clients run) work from any directory and need no
activated virtual environment.

Then, inside each target repository:

```bash
cd ~/code/my-app
bifrost init           # .bifrost/config.toml with every key commented, and .claude/worktrees/ in .gitignore
bifrost install-hook   # pre-commit that runs `bifrost guard`
bifrost connect        # registers bifrost in the MCP clients installed here
bifrost doctor         # checks everything, with the fix for each failure
```

- **`bifrost init`** never overwrites an existing config (`--force` redoes it), warns without failing when
  there is no `origin`, and never touches client configuration.
- **`bifrost install-hook`** writes the `pre-commit` in the common hooks directory, which every worktree
  shares. It is idempotent and **refuses** to overwrite a `pre-commit` that is not bifrost's (call
  `bifrost guard` from inside yours). `git commit --no-verify` skips it; `request_review` is still the final
  guard.
- **`bifrost guard`** runs in a phase worktree and refuses (exit 1, naming the phase and the files) a commit
  with a staged file outside `touches`, using exactly the same rule as `request_review`. On a branch that
  belongs to no phase it does nothing.

---

## 3. Weaving the plan: phases

*The Norns spin the thread; `plan sync` turns it into the queue.*

### 3.1 The plan is the source: `bifrost plan sync`

Each unit of the plan is a **unit**: a `ut-*.md` file with TOML front matter. There is no separate seed and
no separate prompt: the unit is the unit (what to do, the scope, what to prove).

```markdown
+++
id = "app-1.4"
title = "Optional days off in the template"
lane = "C"
priority = 1
depends_on = ["app-0.6"]
touches = ["src/builder/days_off.py", "tests/builder/test_days_off.py"]
+++

# Unit 1.4
... what to do and how to prove it ...
```

The plan file holds a section between `<!-- bifrost:queue:start -->` and `<!-- bifrost:queue:end -->`. One
command works in both directions:

```bash
bifrost plan sync docs/plans/units --plan docs/plans/my-plan.md --base-branch integration/v2
bifrost plan show docs/plans/units        # only prints the state table
```

- **unit → queue:** each unit becomes (or updates) a phase with its dependencies, scope and the instruction
  "execute unit X". Edit the unit and run `sync` again; the phases' state is never touched.
- **state → plan:** the table between the markers shows each unit as ✅ merged, 🔄 in progress, 👀 in review,
  🔁 being fixed, ⏳ queued or 🔒 waits for its dependencies (columns: State, UT, Title, Lane, Depends on,
  Unit).

> [!WARNING]
> `--base-branch` defaults to `main` and is written to **every** phase on each sync. With an integration
> branch, always pass `--base-branch` (and `--plan`), or merges start being verified against `origin/main`.

**Front matter fields:** `id` and `title` (required), `lane`, `priority` (1 first), `depends_on`, `touches`
(file patterns the phase may change), `branch`, `critical`, `checks` (commands `request_review` runs
for this phase, kept as evidence), `stack_on` (start from that dependency once it is `APPROVED`, see
[stacked phases](#66-stacked-phases)), `plan_review` (`true`: an approved plan before any code review),
`review` (`"agent"`, the default, or `"human"`: only the owner reviews the code),
`plan_file` (path of the plan file), `absorbs`, plus
the document fields of the [docs check](#10-docs-check) (`kind`, `status`, `owner`, `area`, `created_at`,
`updated_at`, `plan`). Keys are English. The old Portuguese spellings still read as aliases (the list is in the
[migration guide](docs/migrating-from-ponte.md#renamed-in-english)). Writing a field in both spellings is an error.

**Stacked units.** A unit normally starts only after its dependencies are merged. With
`stack_on = "app-1.3"` (which also makes it depend on `app-1.3`) it starts as soon as `app-1.3` is
`APPROVED`, without waiting for the owner's merge:

- its worktree is created from the parent's branch, not from the base;
- its review is compared against the parent's branch, so the reviewer and the size limits see only its
  own work, and overlapping `touches` or a shared lane between the two are not a conflict;
- it is merged only after the parent (`MERGE_PARENT_PENDING` until then; `merge --queue` orders them). The
  merge is `--no-ff`, so its history already holds the parent's commits and nothing is rebased;
- if the parent goes back to its author and gets new commits, `bifrost status` shows `parent_moved` on the
  stacked phase: its agent merges the parent's branch into its own.

Both units must have the same base branch. Only `APPROVED` unlocks the start: a parent still in review
changes too often.

**Specs** (`--specs DIR`, repeatable, or discovered in `docs/specs/<area>/` next to `docs/plans`):
`SPEC-*.md` files with the same front matter. A spec overrides the unit with the same `id`, and with
`absorbs = ["app-1.6"]` it covers other units: the absorbed ones leave the queue and the table (the owner
shows as `1.5 (+1.6)`), and whoever depended on them now depends on the spec. Two specs that absorb each other
are an error. The `id` prefix defines the plan (`app-1.4`, `ocr-2.1`); the table shows the id without it.

```bash
bifrost plan sync docs/plans/units --specs docs/specs/app --specs docs/specs/ocr \
  --plan docs/plans/my-plan.md --base-branch integration/v2
```

- **Cleanup:** `plan sync ... --prune` deletes the phases that left the plan (absorbed, discarded). It never
  deletes a merged phase, one with a review, or a claimed one.
- **Index:** `bifrost plan index docs/specs --out docs/specs/INDEX.md` lists every spec with its area, title,
  `| **State** |` row and phase state. It is generated: do not edit it by hand.

### 3.2 Checking units and specs: `bifrost specs check`

`bifrost specs check [DIR] [--specs DIR ...] [--json]` validates the units before they reach the queue.

- **Errors** (exit 1): wrong or unknown front matter fields, a repeated `id`, `depends_on` or `absorbs`
  naming an id that does not exist, a dependency cycle, a unit that absorbs itself, two units that absorb
  each other.
- **Warnings** (exit 0): two units of the same lane with no dependency between them and overlapping
  `touches` (already merged units are left out).

Project rules live in the `specs` table of `.bifrost/config.toml`:

```toml
[[specs.forbidden_patterns]]
pattern = "TODO"                 # regex that must not appear in any unit
reason = "close before merging"

[specs]
required_existing_paths = '`(src/[\w./-]+)`'   # regex with one group: the cited path
```

A cited path must exist from the repo root or match a glob of the unit's own `touches`.

### 3.3 Legacy: JSON seed

`bifrost seed phases.json` loads `{"phases": [...]}` (example in `examples/seed-example.json`). It is
idempotent and verifies in git every phase that carries `merged_sha`. Prefer `plan sync`; the seed remains
for scripts.

```json
{"id": "app-0.4", "plan": "app", "phase": "0.4", "slug": "comparator", "title": "UT 0.4: comparator",
 "instructions": "Follow docs/plans/units/ut-0-4.md", "base_branch": "integration/v2",
 "branch": "feat/app-0-4", "priority": 1, "critical": false, "lane": "A",
 "touches": ["src/comparator.py"], "blocked_by": ["app-0.2"]}
```

The default `branch` is `feat/<plan>-<phase>` with dots turned into hyphens (`app` + `0.4` →
`feat/app-0-4`).

---

## 4. Connecting the agents

*Each traveller gives a name at the gate.*

### 4.1 The short way: `bifrost connect`

```bash
cd ~/code/my-app
bifrost connect --dry-run      # shows what it would run
bifrost connect                # registers in every installed client
bifrost doctor --probe        # also starts the server and lists its tools
```

`connect` detects which clients exist (`claude`, `agy`, `gemini`, `codex`, `opencode`), uses each one's
default agent id (`claude-1`, `gemini-1` for `agy` and `gemini`, `codex-1`, `opencode-1`) and the repository
of the current directory. So that a long gate is not cut off, it also sets the tool timeout of `codex`, `agy` and
`opencode` (1800 s, more if `total_timeout_s` needs it), and of `gemini` only when `total_timeout_s` is set.
Claude Code reads `MCP_TOOL_TIMEOUT`, which `connect` does not write; `doctor` checks it. It is idempotent; `--force` redoes a registration. Options: `--client X`
(repeatable), `--agent <id>` (with a single client), `--repo <path>`. `bifrost disconnect` undoes it.

`doctor` shows, line by line, what is up (launcher, `uv`, `origin`, database, open reviews, sync, each
client's registration, queue against git, leftovers of the old `ponte` name) and the command that fixes each
failure. A
registration **disabled** by an untrusted folder (Gemini CLI) shows up too.

Each agent needs **its own** registration with a **different `BIFROST_AGENT`**: the id is how bifrost knows
who claimed a phase and who may review it.

> [!TIP]
> Ready-to-copy agent prompts and doc templates live in [examples/agents/](examples/agents/):
> `implementer.md`, `reviewer.md`, `orchestrator.md`, `_common.md`, and `unit-template.md`.

### 4.2 By hand

<details>
<summary>Claude Code, Gemini CLI, Codex, opencode and any stdio client</summary>

**Claude Code** (`local` scope: only you, only this project, never committed):

```bash
cd ~/code/my-app
claude mcp add bifrost \
  -e BIFROST_REPO="$HOME/code/my-app" \
  -e BIFROST_AGENT=claude-1 \
  -- "$HOME/code/bifrost/bin/bifrost-server"
```

Do not use `-s project`: it writes your machine's paths into a versioned `.mcp.json`.

**Gemini CLI** (`-s user` writes to `~/.gemini/settings.json`):

```bash
gemini mcp add bifrost "$HOME/code/bifrost/bin/bifrost-server" -s user \
  -e BIFROST_REPO="$HOME/code/my-app" -e BIFROST_AGENT=gemini-1 --timeout 600000
```

`--trust` skips Gemini's per-tool confirmation. Every bifrost guard still applies, but the human confirmation
is gone.

**opencode** has no `mcp add`: `bifrost connect --client opencode` writes `mcp.servers.bifrost` into
`~/.config/opencode/opencode.json`, keeps the rest of the file and one copy in `opencode.json.bifrost.bak`.
A file with comments (JSONC) is never rewritten: register by hand.

**Any stdio MCP client:** command `bin/bifrost-server`, no arguments, `BIFROST_REPO` and `BIFROST_AGENT` in
the environment.

</details>

### 4.3 Environment variables

| Variable | What for |
|---|---|
| `BIFROST_REPO` | Target repository. **Required** for the server. |
| `BIFROST_AGENT` | Agent id (`gemini-1`, `claude-1`…). **Required** for the server. |
| `BIFROST_DB` | Database path. Default `<state root>/<name>-<hash>/state.db`; the state root is `$XDG_STATE_HOME/bifrost` when the variable holds an absolute path, else `~/.local/state/bifrost`. A database already in `~/.local/state/bifrost` keeps being used until the XDG root has one for the repository. |
| `BIFROST_ADMIN` | `1` also exposes `upsert_phase`. Only for whoever registers phases; ignored in a limited run. |
| `BIFROST_FAMILY` | Model family of this agent (`claude`, `qwen`…), for `review_other_family`. It wins over the family told by the client or the id. |
| `BIFROST_ONLY_PHASE` · `BIFROST_ROLE` | Set together by whoever starts an unattended run: the session may only act on that phase, as `impl` (`start_phase`, `request_review`, `ack`) or `rev` (`claim_review`, `submit_review`). Half set, or another role, refuses every tool that writes. Enforced by the MCP server, not by the CLI. |
| `BIFROST_RUN_TOKEN` | Id of that run, stored with the session and shown nowhere. Set without the two above, writes are refused too. |
| `BIFROST_CLIENT` | Client name shown in `agents` (`claude-code`, `gemini-cli`…). |
| `BIFROST_HEARTBEAT_S` | Seconds between presence heartbeats (default 20). |
| `BIFROST_LOG_FILE` | Log file; `BIFROST_QUIET=1` turns logging off. |
| `BIFROST_OPENCODE_CONFIG` | Path of opencode's config (used in tests). |

`BIFROST_AGENT=claude-1` names a **family**: each session started with it takes the lowest free number
(`claude-1`, `claude-2`…), so simultaneous sessions stay distinct. A restarted session reuses its number if
the old one is dead. If the old session is still alive, the new one takes the next number and does not see
the old one's phase until that session expires. A name without a numeric suffix (`doctor`, `ci`) is used as
it is.

### 4.4 Per-repository configuration: `.bifrost/config.toml`

Missing file means defaults. An unknown key or an invalid value is an error that names the key and the file;
bifrost never ignores one silently.

| Key | Default | Effect |
|---|---|---|
| `critical_paths` | `[]` | Paths that make a review critical (the merge needs `--user-ok`). A trailing `/` is a directory prefix; without it, an exact file. |
| `protected_branches` | `["main", "master"]` | Branches `request_review` refuses. Every registered `base_branch` is protected too. |
| `integration_script` | absent | Legacy integration script used by `bifrost merge` (relative to the repo, no `..`). |
| `units_glob` | `"ut-*.md"` | Unit file pattern for `bifrost plan`. |
| `specs_glob` | `"SPEC-*.md"` | Spec file pattern. |
| `common_rules` | `"_common.md"` | Common execution rules, relative to the units directory; every instruction points to it. With the default, a directory that only has the old `_comum.md` keeps using it. |
| `branch_pattern` | `"feat/[a-z0-9]+-(?P<phase>.+)"` | Phase branch regex; the `phase` group is passed to the legacy script. |
| `max_agents` | `3` | Active phases at the same time (`IN_PROGRESS`, `IN_REVIEW`, `CHANGES_REQUESTED`, `APPROVED`). |
| `max_rounds` | `3` | Returns per phase before the owner is called. |
| `max_changed_files` · `max_changed_lines` | `0` | A review with more changed files, or more added plus removed lines, is refused (`REVIEW_TOO_LARGE`). `0` = no limit. |
| `review_other_family` | `false` | The reviewer must be of a different model family than every author of the phase. A family that cannot be told is refused. |
| `stalled_after_minutes` | `120` | A phase `IN_PROGRESS` with no commit for this long shows as `stalled` in `status`. |
| `empty_touches` | `"refuse"` | A phase without `touches` and with changed files: `"refuse"` refuses the review (safe), `"allow"` skips the scope check. |
| `review_gate` | absent | Quality gate run by `request_review` (below). |
| `merge` | `{}` | Native `bifrost merge` (see [6.3](#63-owner-the-merge)). |
| `sync` | absent | Backup and hand-off of the state database (see [9.1](#91-sync-the-database-across-machines)). |
| `docs` | `{}` | Globs of `bifrost docs check` (see [10](#10-docs-check)). |
| `specs` | `{}` | Project rules of `bifrost specs check` (see [3.2](#32-checking-units-and-specs-bifrost-specs-check)). |
| `phase_env` | `{}` | Extra environment variables `start_phase` returns to the agent, as `NAME = "value"`; `{agent}` becomes the agent's id, `{phase}` the phase id, `{slot}` the lowest number no other running phase holds and `{slot+N}` that number plus N (a port or database name per worktree). `[review_gate].verify` and the unit's `checks` receive them too; `commands` does not. `BIFROST_AGENT` is always there and cannot be set here. |
| `max_changed_files` · `max_changed_lines` | `0` | A review above either is refused with `REVIEW_TOO_LARGE`: split the phase. `0` = no limit. |
| `review_other_family` | `false` | `true`: the reviewer must be of another agent family than any author (`claude-2` cannot review `claude-1`; `gemini-1` can). |
| `shared_paths` | `[]` | Globs of files every phase may touch at once (lock files, a routes index): they never make two phases wait for each other. |
| `stalled_after_minutes` | `120` | A phase in progress with no commit for this long shows `stalled` in `bifrost status`. |
| `returned_expiry_minutes` | `0` | A returned or blocked phase whose author's claim ran out this long ago becomes `ABANDONED`, so another agent can take it over. The time never counts from before the verdict, so the author always gets this long to come back. `0` = never. |
| `plan_review` | `false` | `true`: every phase needs an approved plan (`submit_plan`) before `request_review` accepts its code. One unit can ask for it alone with `plan_review = true`. |
| `plan_reviewer` | `"agent"` | Who approves a plan: `"agent"` (with `review_plan`: any agent but the author and whoever holds the phase now, and under `review_other_family` nobody of their families) or `"owner"` (only `bifrost plan-review approve`). |

```toml
critical_paths = ["db/migrations/", ".github/workflows/", "Dockerfile"]
protected_branches = ["main", "master", "develop"]
max_agents = 2
max_rounds = 4

[review_gate]
commands = ["ruff check {files}", "ruff format --check {files}"]
cwd = "backend"
```

A `[factory]` table does not belong in this file and is an error here: it goes in the user config
(`~/.config/bifrost/config.toml`), so a branch cannot choose what runs unattended on your machine. `doctor`
warns when that file is open to group or others. What it configures is `bifrost run`:
[docs/factory-runner.md](docs/factory-runner.md).

Whatever the config says, changing `.bifrost/config.toml`, `.bifrost/state.jsonl`,
`.bifrost/memory.jsonl` or the `integration_script` script always makes a review critical.

**`[review_gate]`.** `request_review` runs each command in `commands` over the files the phase changed against
its base (filtered by `extensions`, default `[".py"]`, and by `cwd`, default `.`). `{files}` becomes those
paths as separate arguments (no shell). With no matching file, those commands do not run.

| `[review_gate]` key | Default | Effect |
|---|---|---|
| `commands` | `[]` | Run over the changed files; each must contain `{files}`. |
| `verify` | `[]` | Run as written on every request (the test suite). `commands` may be left out when this is set. |
| `tests_glob` | usual test file names | A deleted file that matches is reported to the reviewer as a removed test. |
| `timeout_s` | `300` | Limit of each command. |
| `total_timeout_s` | no limit | Limit of the whole gate, `verify` and the unit's `checks` included. |

- A command that fails refuses the request with `REVIEW_GATE_FAILED` and the end of its output. One that could
  not run, timed out or was killed from outside (`SIGKILL`, `SIGTERM`) is `REVIEW_GATE_ERROR`. One gate runs per phase at a time (`REVIEW_GATE_BUSY`).
- For `verify` and the unit's `checks`, the command, exit code and end of the output are stored with the review
  as `evidence`, which `list_pending` shows, together with removed tests, added test skips and changes to check
  settings found in the diff.
- The gate, `critical_paths` and `empty_touches` are read from the **base** branch, not from the phase's: a
  phase cannot loosen its own checks.
- Asking again for the same commit, while your review of it is open and unclaimed, rewrites `summary` and
  `tests` without running the gate again.

`verify` is a second list, of commands run as they are on every request (the test suite). Together with the
unit's own `checks`, their command, exit code, duration and last lines are stored with the review and shown to
the reviewer as `evidence`: "the tests pass" stops being the author's word. A test file the branch deleted
(`tests_glob`, default `tests/**`, `**/test_*`, `**/*.test.*`…) is listed there too as `removed_tests`.

```toml
[review_gate]
commands = ["ruff check {files}"]
verify = ["uv run pytest -q"]
```

---

## 5. Smoke test

*Test the bridge before the army crosses.*

1. **CLI and database:** `bifrost status` inside the target repository lists the phases.
2. **Server, no client:** the launcher starts and waits on stdin (Ctrl+C exits):
   `BIFROST_REPO=$PWD BIFROST_AGENT=test ~/code/bifrost/bin/bifrost-server`
3. **Client:** ask the agent to *"use bifrost's `ready_work` tool"*. It returns the phases it may start (at
   most one per lane, within `max_agents`) and the rest under `waiting`, each with its reason.
4. **Guard:** ask for `request_review` while on the integration branch. The answer must be a readable refusal
   (`BRANCH_PROTECTED`). A bare "Error executing tool" means something is wrong (see
   [Troubleshooting](#11-troubleshooting)).

---

## 6. One phase, end to end

*From Midgard to Asgard: phase `app-1.4`, start to merge.*

### 6.1 Implementer

1. **`ready_work`** returns the queue. The agent picks `app-1.4`.
2. **`start_phase(phase_id="app-1.4")`** claims the phase, creates the worktree
   `<repo>/.claude/worktrees/feat-app-1-4` from the base and returns `branch`, `worktree`, `touches`,
   `instructions` and `env` (`BIFROST_AGENT`, plus whatever the repository sets in
   [`[phase_env]`](#44-per-repository-configuration-bifrostconfigtoml)).
   - An existing worktree is reused.
   - If git fails (missing base, say), the claim is **returned** and the phase goes back to its previous state.
   - If only `git fetch` fails, the phase starts from the local ref and the answer carries a `warning`.
   - Taking a phase over from another agent, the answer carries `handover` (the previous agent and the number
     of reviews).
   - The claim belongs to the session that took it. A disconnect or a dead client process makes the phase
     `ABANDONED` at once; call `start_phase` again to resume.
3. **Works inside the worktree**, only on `touches`, and **commits** everything.
4. **`request_review(summary, tests, cwd=<worktree>)`**. `summary` says what changed; `tests` says what ran
   and the result. bifrost refuses when `summary` or `tests` is empty, the tree is dirty, there is no new
   commit, the branch is protected, or a file is outside `touches`.
   - Asking again while the review is `PENDING` **replaces** it (same round).
   - Once a reviewer has claimed it, a new request is **refused** (`REVIEW_IN_PROGRESS`) until the verdict
     arrives or the reviewer's 2 h claim expires.
5. **`inbox`** (or `bifrost wait --inbox <agent>`) shows the verdict; **`ack(review_id)`** clears it.
   - `changes_requested` comes with `findings` (file, line, problem, expected, severity). The phase shows as
     **P1** in `ready_work`: fix, commit, `request_review` again.
   - `blocked` comes with the reason in `notes`. Once resolved, `request_review` again.
   - `approved`: wait for the owner's merge.

### 6.2 Reviewer

1. **`list_pending`** shows reviews waiting, with summary, files and stat (never the whole diff: use
   `git diff`).
2. **`claim_review(review_id)`** claims atomically. Refused for anyone who wrote any round of the phase or
   holds it now; with `review_other_family`, also for a reviewer of an author's family.
3. Reviews the branch (`git diff <compare_with>...<head_sha>`, tests, scope). `compare_with` comes from
   `list_pending`: use `origin/<compare_with>` for a base, and the local branch for a stacked phase's parent.
   The claim lasts 2 h.
4. **`submit_review(review_id, verdict, notes, findings)`**:
   - `changes_requested` needs `findings`, each with `file`, `line`, `problem`, `expected` and an optional
     `severity` (`BLOCKER`, `MAJOR`, `MINOR`; without it, a `"BLOCKER: ..."` prefix in `problem`
     counts);
   - `approved` is refused while a `BLOCKER` or `MAJOR` finding remains;
   - `blocked` needs `notes`;
   - `merged` is only accepted if the phase's head is already in the base (checked in git).

   The verdict is stored atomically, and only if the review is still exactly as validated (same reviewer,
   live claim, same `head_sha`). Otherwise nothing is stored (`REVIEW_CHANGED`): re-read and claim again.

**`approved` holds its ground.** An approved phase keeps its lane, its files and its slot in
`max_agents`, and does **not** unblock its dependents: only the merge does.

### 6.3 Owner: the merge

**Agents never merge; the owner does, at a terminal.** `bifrost merge <phase>` refuses unless stdin and
stdout are an interactive terminal and the person answers `y` (`MERGE_NEEDS_OWNER` otherwise). A critical
phase also needs `--user-ok`.

```bash
cd ~/code/my-app
bifrost merge app-1.4             # add --user-ok for a critical phase
```

With neither `integration_script` nor `--script`, the merge is **native**:

1. The phase branch's HEAD must equal the approved review's `head_sha` (`MERGE_HEAD_DIVERGED`). What you saw
   when you confirmed is checked again before the merge and before the push (`MERGE_CONFIRMATION_STALE`).
2. In the integration checkout, which must be clean and on the phase's `base_branch` (`MERGE_WRONG_BASE`),
   bifrost fast-forwards the base and runs `git merge --no-ff` of the approved sha. A conflict is aborted and
   the phase returns to its author. A local base with unpushed commits is refused (`MERGE_LOCAL_AHEAD`).
3. Each `[merge].checks` command runs on the **merged result**, under `cwd` in the integration checkout. If
   the checks fail there and pass on the base alone, the merge is undone and the phase returns to its author.
   A check that could not run, or was killed from outside, is `MERGE_CHECK_ERROR` and returns nobody.
4. bifrost pushes. A refused push undoes the merge, takes the new `origin/<base>` and checks again, up to 3
   times (`MERGE_PUSH_FAILED`).
5. git must confirm the sha is on `origin/<base>`. The phase becomes `MERGED`.
6. Each `[merge].after` command runs in the integration checkout with `BIFROST_PHASE`, `BIFROST_BRANCH`,
   `BIFROST_BASE_BRANCH` and `BIFROST_REVIEW` in the environment (`MERGE_HOOK_FAILED`; the phase is already
   merged).

`checks`, `cwd` and `after` come from the base commit, so the phase being merged cannot change them. Set
`[merge].worktree` to a checkout of its own: without it, the repository's current checkout holds merged and
unpushed code while the checks run. One merge runs per repository at a time (`MERGE_IN_PROGRESS`).

Ctrl+C, a closed terminal or `SIGTERM` stops the checks and undoes the local merge; if the push had already
reached `origin`, the phase is recorded instead. Only `SIGKILL` or a power cut leaves the local merge behind.

**Several at once.** `bifrost merge --queue` merges every `APPROVED` phase, parents first, after one answer;
critical phases are listed and left out. `bifrost merge --queue --batch` merges them together, checks the
combined result once and pushes once. It needs `[merge].checks` (`MERGE_NO_CHECKS`), and finds by bisection the
phase that breaks the result and returns it. A phase that conflicts with the resulting base goes back to its
author; one that conflicted only with a phase that was itself left out stays `APPROVED`.

```toml
[merge]
worktree = "../integration"          # checkout of the base; relative to the repo
checks = ["make check"]              # run on the merged result
cwd = "backend"                      # optional, relative to the checkout
after = ["./tools/notify.sh"]       # optional hooks after the merge

[merge.worktrees]                    # optional: one checkout per base
staging = "."
"integration/v2" = ".claude/worktrees/integ-v2"
```

The merge does not rewrite the plan table: run `plan sync` again to refresh it.

**Several at once.** `bifrost merge --queue` merges every `APPROVED` phase after one answer, one at a time,
each with its own checks, and stops at the first failure (a failing `[merge].after` hook is not one: that
phase is merged already, so it is listed in `failed` and the queue goes on). Add `--batch` to test them together:

```bash
bifrost merge --queue --batch
```

The approved phases are merged locally in the integration checkout, `[merge].checks` run **once** on the
combined result (in that checkout, under `[merge].cwd`) and one push sends everything. When the combined
result fails, bifrost finds the first phase whose arrival breaks it by bisection (about log2(n) more runs),
leaves it out, hands it back to its author as `changes_requested` with the failing output, and tries the
rest again. A phase that conflicts goes back the same way, and a phase stacked on one that left stays
`APPROVED` and is listed in `skipped`. After the push every phase is settled on its own: one whose
`[merge].after` hook fails is listed in `failed` and the others still become `MERGED`. If the base alone already fails the checks, nothing is merged and no
phase is blamed. An error that stops the batch after a phase was already merged or returned does not hide
that: the result is printed, with the phases that did not go through in `failed` (they stay `APPROVED`;
when the base had no phase left, one entry with the `base` and an empty `phase` carries the error). Between attempts the checkout is reset to where it started; it was checked to be clean
first, so only this run's merge commits are undone. A tracked file that changes there while the batch runs
(your own edit, when the merge has no `[merge].worktree`, or something a check wrote) stops it with
`MERGE_DIRTY` instead of being reset away.

**Legacy script.** With `integration_script` (or `--script`), the script does the whole merge. It runs from the repo
root with `$1` the phase suffix (the `phase` group of `branch_pattern`), `$2` the review id and `$3` the
message, plus `BIFROST_PHASE`, `BIFROST_BRANCH`, `BIFROST_BASE_BRANCH` and
`BIFROST_MERGE_CONFIRMED=<phase_id>:<review_id>`; it should refuse to run without that last one. The reviewer
then records `merged`.

**By hand.** You can also merge with plain git and push. The reviewer then calls
`submit_review(..., verdict="merged")`, which fetches and checks that the head is an ancestor of
`origin/<base>`. A failed fetch **refuses** (it never confirms against a stale ref); only with a trustworthy
local ref, the CLI accepts `submit ... --no-fetch`.

Every confirmed merge records a `merge_confirmed` event (`bifrost watch` shows
`<system user> owner confirmed merge of <phase>`). The terminal check stops naive automation; it is **not a
security boundary** (see [Known limitations](#12-known-limitations) and [SECURITY.md](SECURITY.md)).

### 6.4 Critical phases

A phase is critical when it touches a path in `critical_paths` or one of bifrost's own files, or has
`critical: true`. Recording `merged` on it needs the owner's go-ahead, which MCP cannot give: it comes from the
CLI, at an interactive terminal, with a `y`.

```bash
bifrost claim <review_id> --agent claude-1
bifrost submit <review_id> --agent claude-1 --verdict merged --user-ok
# Authorize the critical merge of review 7 (phase app-1.4)? [y/N]: y
```

### 6.5 What unblocks next

When `app-1.4` becomes `MERGED`, the phases that depended only on it appear in `ready_work`, and its lane is
free for the next phase of that lane.

### 6.6 Stacked phases

A unit with `stack_on = "app-1.4"` may start once `app-1.4` is `APPROVED`, from its branch. `base_branch` stays
the integration branch; `start_phase` returns `stacked_on` and `stacked_branch`, `list_pending` says what to
diff against in `compare_with`, and `status` shows `parent_moved` when the parent has commits the child lacks
(merge them in). The parent is merged first (`MERGE_PARENT_PENDING`).

---

## 7. Day-to-day operation

*Heimdall needs no sleep; you do. Let the horn wake you.*

```bash
bifrost status                       # every phase and its status
bifrost pending                      # reviews waiting for a reviewer
bifrost agents                       # who is connected right now
bifrost stats                        # per agent and per plan (see below)
bifrost reconcile                    # phases merged in git that the queue still has open
bifrost prime                        # memory and queue state, for opening a session
```

**Flow numbers.** `bifrost stats` also prints, per plan, the time from start to the first review request and
from approval to merge (mean and median), review rounds, merges per ISO week and returns by the size of the
first review. Only phases merged through the flow with known dates enter the averages; the rest are counted
apart. When the merge commit is built before the approval, there is no
approval-to-merge wait, and the phase is counted apart from that number.

### 7.1 Presence

Each MCP server registers a **session** on startup, beats every 20 s (every tool call also counts) and
unregisters on exit. A session is **lost** when its pid dies or 90 s pass without a signal.

### 7.2 Gjallarhorn: `watch` and `wait`

```bash
bifrost watch                        # follows events in real time (Ctrl+C exits)
bifrost watch --notify               # also a desktop notification (notify-send)
bifrost wait --reviews               # blocks until a pending review exists
bifrost wait --reviews gemini-1      # ...one gemini-1 may claim (not its own; `owner`: the human-only ones)
bifrost wait --inbox gemini-1        # blocks until a verdict reaches gemini-1
bifrost wait --ready gemini-1        # blocks until new work enters gemini-1's queue
bifrost wait --reviews --timeout 1800   # exit 2 if nothing arrives in time
```

`watch` prints one line per event: connections, lost sessions, phase started, review requested, claimed and
decided, merge confirmed. `wait` prints what it found (JSON) and exits 0. It is read-only: it neither claims
nor renews anything. Started in the background, it wakes whoever launched it when it ends, which is how a
Claude Code session waits without polling. Inside MCP, `wait_for(what, timeout_s)` does the same for up to
25 s per call.

### 7.3 When something goes sideways

- **A phase does not show up in `ready_work`:** read `waiting`, which carries the reason (`waits for
  app-1.1`, `same lane B as app-1.1`, `no slot`, `files contested with …`).
- **An agent vanished mid-phase:** the claim renews with its session's heartbeats. A disconnect or a dead
  process makes the phase `ABANDONED` at once; a live but silent session keeps the 30 min lease. It then shows
  up for another agent, and the worktree and branch are reused.
- **The queue disagrees with git** (someone merged by hand): `bifrost reconcile` lists what git proves merged
  and why not the rest; `--apply` records it after your answer at a terminal (`RECONCILE_NEEDS_OWNER`
  otherwise); `--no-fetch` reads the local refs. Proof is the approved head or the merge subject
  `(<branch> -> <base>)`; squash and rebase merges need `bifrost mark-merged <phase> --sha <sha>`,
  also at a terminal (`MERGE_NEEDS_OWNER`). `proved_by: subject` means only the merge message says so: look at it.
  `bifrost doctor` warns about the disagreement.
- **A merge conflict or a failed check:** `bifrost merge` returns the phase to its author
  (`CHANGES_REQUESTED`), without counting against `max_rounds`. `bifrost stats` shows what holds the queue.
- **Hand a phase to another agent:** `bifrost reassign <phase> <agent>` (CLI only). The holder's
  heartbeats keep its claim alive while its session is open, so the claim would never expire. Keeps branch,
  worktree and commits. Allowed from `IN_PROGRESS`, `ABANDONED`, `CHANGES_REQUESTED` and `BLOCKED`; refused
  while a review is open or approved.
- **Hit the return limit:** `bifrost grant-round <phase> [--n 1]` allows another round.
- **A phase leaves the plan for good:** `bifrost abandon <phase> --reason "<text>"` marks it `DROPPED`.
  Allowed from `OPEN`, `ABANDONED`, `CHANGES_REQUESTED` and `BLOCKED`; refused while someone works on it or
  while a live phase depends on it. `plan sync` never brings it back.
- **Who runs these three:** the owner, or an agent when necessary. `reassign`, `grant-round` and `abandon` need no
  terminal; merging and recording a merge do.
- **Old worktrees pile up:** `bifrost gc` removes the worktree of every `MERGED` or `DROPPED` phase, and the
  local branch of a merged one once git confirms it is in the remote base. A worktree with uncommitted files
  is left alone, and a branch git refuses to delete (checked out somewhere) is listed in `skipped` and tried
  again on the next run; `--dry-run` only lists.
- **An agent found work outside its phase, or needs a file outside `touches`:** it calls `propose_phase` or
  `request_scope`. `bifrost requests` lists what is waiting; `bifrost requests grant <id>` widens the phase's
  `touches` at once (write the same paths in the unit, or the next `plan sync` takes them back) or prints a
  unit skeleton for a proposed phase; `decline <id> --answer "..."` says no. A scope request for files a
  running phase already holds shows `contested_with` in the list; granting it is still your call, and the
  answer repeats it with a `warning`, because the two phases can then edit the same file.
- **An agent needs a decision only you can make:** it calls `ask_owner`. The phase shows `needs_answer` in
  `bifrost status` and stops counting as stalled; reply with `bifrost requests answer <id> --answer "..."`.
  Your answer to any request reaches the agent's queue once, as `read_answer`, and an approved plan as
  `plan_approved`: an agent blocked on `bifrost wait --ready <agent>` is woken by either.
- **A plan before the code:** with `plan_review`, the agent's queue starts with `submit_plan`. Another agent
  finds it in its own queue as `review_plan` and approves or returns it with `review_plan` (or you do, with `bifrost plan-review approve <id>` /
  `return <id> --notes "..."`; `plan_reviewer = "owner"` makes that the only way). `request_review` answers
  `PLAN_NOT_APPROVED` until then. A pending plan sent again gets a new number and the old one takes no
  verdict, so nobody approves a text it did not read. An approved plan is final and stays with the phase if
  another agent takes it over (that agent reads it in `plans_status`, and may not approve a pending one).
- **A person reviews the code:** a unit with `review = "human"` is refused to agents (`REVIEW_HUMAN_ONLY`).
  You claim and decide from a terminal: `bifrost claim <review> --agent owner`, then
  `bifrost submit <review> --agent owner --verdict approved`.
- **The queue is slow and you want to know why:** `bifrost stats` ends with the phases other phases wait
  for (the one holding most first, with how long ago it was started), the paths two or more live phases
  contend for, and the flow numbers per plan.
- **Taking a phase over:** `start_phase` on a phase someone else held returns `handover`: the previous agent,
  the number of reviews and the last verdict with its findings.
- **Starting over:** delete `~/.local/state/bifrost/<name>-<hash>/` and run `plan sync`. Branches and
  worktrees are not touched; remove them with `git worktree remove` and `git branch -D`.

---

## 8. Reference

*The runes, carved in full.*

### 8.1 MCP tools

| Tool | Who | What it does |
|---|---|---|
| `ready_work` | implementer | P1: fix what came back. P2: start an unblocked phase (one per lane, within `max_agents`). `waiting` carries the rest with the reason. |
| `start_phase(phase_id)` | implementer | Claims the phase and creates the worktree from its base. |
| `request_review(summary, tests, cwd?)` | implementer | Opens or replaces the review of the phase of the `cwd` branch. |
| `inbox` / `ack(review_id)` | implementer | Verdicts not yet acknowledged / acknowledge one. |
| `list_pending` | reviewer | Reviews waiting for a reviewer. |
| `claim_review(review_id)` | reviewer | Claims atomically (never the author; 2 h claim). |
| `submit_review(review_id, verdict, notes?, findings?)` | reviewer | `approved`, `changes_requested`, `blocked` or `merged`. |
| `status` | everyone | Phases, status and agents. |
| `agents` | everyone | Connected agents, with client, connection time and last signal. |
| `whoami` | everyone | Agent, repo, code version, exposed tools, and whether the server is stale. |
| `wait_for(what, timeout_s)` | everyone | Waits up to 25 s for `inbox`, `queue` or `reviews`; repeat while `found` is false. |
| `remember(fact, tag)` / `prime()` | everyone | Durable memory (see [9.3](#93-durable-memory-remember-and-prime)). |
| `journal(...)` / `recall(...)` | everyone | Private Second Brain vault (see [9.4](#94-second-brain-bifrost-brain)). |
| `upsert_phase(...)` | admin (`BIFROST_ADMIN=1`) | Registers or updates a phase; never touches its state. Every field is written: one left out goes back to its default. |
| `propose_phase(title, reason, touches?, found_in?)` · `request_scope(phase_id, files, reason)` · `my_requests` | implementer | Work found outside the phase, or files the phase needs outside `touches`: asked of the owner (`bifrost requests`) instead of worked around. |
| `ask_owner(phase_id, question)` | implementer | A decision only the owner can make; the answer comes back in `my_requests`. |
| `submit_plan(phase_id, plan)` · `plans_status` · `review_plan(plan_id, verdict, notes?)` | implementer · everyone · reviewer | The plan before the code, when `plan_review` asks for one: send it, follow it (and see the plans waiting for you), decide another agent's (`approved` or `changes_requested` with `notes`). |

Also: the prompt `prime`, and the read-only resources `bifrost://status`, `bifrost://queue` (the queue
without renewing or claiming) and `bifrost://phase/{phase_id}`. Every answer carries an `warning` when bifrost's
code changed after the server started ("restart the client session").

<details>
<summary>MCP contract details: annotations, closed values, outputSchema</summary>

- **Annotations:** `status`, `agents`, `list_pending`, `whoami` and `wait_for` are read-only. `inbox` and
  `prime` renew the agent's claim or sync memory (idempotent, non-destructive). `ack` and
  `remember` are idempotent; `ready_work` renews the claim too but tells its news (`plan_approved`,
  `read_answer`) once, so it is not; `claim_review` and `request_review` create state on every call; `start_phase` and
  `submit_review` talk to the git remote (`openWorldHint`); `upsert_phase` overwrites (`destructiveHint`).
- **Closed values** in the JSON Schema (as `enum`): `verdict`, `what` of `wait_for` (`queue`, `inbox`,
  `reviews`) and findings' `severity`. An invalid value still reaches the core and gets the usual message.
- **outputSchema:** `ack`, `claim_review`, `remember`, `inbox`, `agents`, `list_pending`, `wait_for` and
  `status` publish their keys; the others return an open object.
- **Errors** return `isError` with the text `[CODE] message`. SDK 2.3.0 prepends
  `Error executing tool <name>: ` and cannot attach a structured field, so the code travels in the text. In
  Python, `BifrostError.code` (default `BIFROST_ERROR`).

</details>

### 8.2 Error codes

| Code | When |
|---|---|
| `PHASE_NOT_FOUND` · `PHASE_STATUS_INVALID` · `PHASE_BLOCKED` | unknown phase · `start_phase` outside OPEN/ABANDONED · open dependency, lane or file conflict |
| `AGENT_LIMIT` | already `max_agents` active phases |
| `PHASE_RESERVED_BY_OTHER_AGENT` | the phase belongs to another agent |
| `BRANCH_WITHOUT_PHASE` · `BRANCH_PROTECTED` | the `cwd` branch is no phase's · is protected or an integration branch |
| `REVIEW_WRONG_REPOSITORY` | `cwd` is not a worktree of the server's repository (another clone, for example) |
| `REVIEW_DATA_REQUIRED` | empty `summary` or `tests` |
| `TOUCHES_EMPTY` · `SCOPE_VIOLATION` | phase without `touches` · files outside `touches` |
| `REVIEW_GATE_FAILED` · `REVIEW_GATE_ERROR` · `REVIEW_GATE_BUSY` | a gate command failed · could not run or timed out · a gate is already running for the phase |
| `REVIEW_TOO_LARGE` · `INVALID_CHECKS` | over `max_changed_files`/`max_changed_lines` · bad `checks` in a unit |
| `CLAIM_LOST` · `CLAIM_CHANGED` | the phase changed hands while its worktree was prepared · while the checks ran |
| `REVIEWER_SAME_FAMILY` · `REVIEWER_FAMILY_UNKNOWN` | `review_other_family`: same family as an author · family cannot be told |
| `STACK_PARENT_MISSING` · `MERGE_PARENT_PENDING` | stacked phase: parent branch missing · parent not merged yet |
| `RUN_PHASE_MISMATCH` · `RUN_ROLE_MISMATCH` · `RUN_BOUNDARY_INVALID` | a limited run: another phase · another role · limits half set |
| `FACTORY_OFF` · `RUN_NEEDS_OWNER` · `RUN_ALREADY_ACTIVE` · `RUN_NESTED` · `RUN_STOPPED` | `bifrost run`: not configured · no terminal · a runner is active · started from a run · the stop file is there |
| `RUN_CLIENT_FAILURE` · `RUN_INTERRUPTED` | `bifrost run`: the client failed, see its log · stopped by a signal |
| `RECONCILE_NEEDS_OWNER` · `BASE_NOT_FOUND` · `GIT_FAILED` | `reconcile --apply` without a terminal · the base does not exist · git could not read it |
| `MERGE_CHECK_ERROR` · `MERGE_NO_CHECKS` | a merge check could not run · `--batch` without `[merge].checks` |
| `MERGE_CONFIRMATION_STALE` · `MERGE_IN_PROGRESS` · `MERGE_LOCAL_AHEAD` | changed since you confirmed · another merge is running · the local base has unpushed commits |
| `MERGE_WARNING` | in `merge --queue` output: merged and recorded, but look at it |
| `REQUEST_DATA_REQUIRED` · `REQUEST_NOT_FOUND` · `REQUEST_DECIDED` · `REQUEST_KIND_MISMATCH` | `propose_phase`/`request_scope` without text · no such request · already answered · `answer` on a scope or phase request, or `grant`/`decline` on a question |
| `PLAN_NOT_APPROVED` · `PLAN_EMPTY` · `PLAN_ALREADY_APPROVED` | `request_review` before the plan is approved · `submit_plan` without text · on a plan already approved |
| `PLAN_NOT_FOUND` · `PLAN_DECIDED` · `PLAN_OWNER_ONLY` · `NOTES_REQUIRED` | `review_plan`: no such plan · already decided, or replaced by a newer text of its author (read `plans_status` again) · `plan_reviewer = "owner"` · `changes_requested` without `notes` |
| `REVIEW_HUMAN_ONLY` · `REVIEW_NEEDS_OWNER` | an agent claiming a `review = "human"` phase · `--agent owner` without an interactive terminal |
| `PLAN_NEEDS_OWNER` · `REQUEST_NEEDS_OWNER` | `plan-review approve`/`return` · `requests grant`/`decline`/`answer` without an interactive terminal (listing needs none) |
| `PHASE_FIELD_INVALID` | unknown `review` value, or `stack_on` across base branches |
| `RETURN_LIMIT_REACHED` · `REVIEW_IN_PROGRESS` | `max_rounds` reached · a reviewer holds the review |
| `REVIEW_NOT_FOUND` · `REVIEW_UNAVAILABLE` · `REVIEWER_IS_AUTHOR` | no such review · already claimed or decided · reviewer is the author |
| `REVIEW_NOT_CLAIMED` · `CLAIM_EXPIRED` · `REVIEW_CHANGED` | not claimed · claim expired · changed since validation |
| `VERDICT_INVALID` · `FINDINGS_REQUIRED` · `FINDING_INCOMPLETE` · `SEVERITY_INVALID` | bad verdict · findings missing · field missing · bad severity |
| `APPROVED_WITH_SEVERE_FINDING` · `BLOCKED_WITHOUT_NOTES` | `approved` with a severe finding · `blocked` without `notes` |
| `CRITICAL_PHASE_WITHOUT_USER_OK` | critical merge without the owner's go-ahead |
| `MERGE_NEEDS_OWNER` | `merge`, `mark-merged` or `pr mark-merged` without an interactive terminal |
| `MERGE_SHA_UNKNOWN` | `pr mark-merged`: no such commit here |
| `MERGE_NOT_VERIFIED` | head not in the base, or the fetch failed |
| `MERGE_HEAD_DIVERGED` · `MERGE_CHECK_FAILED` · `MERGE_WRONG_BASE` · `MERGE_DIRTY` | native merge: head moved · a check failed · wrong base checked out · dirty checkout |
| `MERGE_CONFLICT` · `MERGE_PUSH_FAILED` · `MERGE_HOOK_FAILED` | native merge: conflict (aborted) · push failed 3 times · a `after` hook failed |
| `MERGE_FAILED` | `merge --queue --batch`: `git merge` failed with no conflicting file (no git identity, a hook that refuses); nothing merged, no phase returned |
| `MERGE_NO_BRANCH` · `MERGE_NO_WORKTREE` · `MERGE_PARENT_PENDING` | native merge: phase branch or worktree missing · the phase stacks on one not merged yet |
| `NO_VERDICT_TO_ACK` · `PHASE_CYCLE` | `ack` without a verdict · circular dependency |
| `DROP_REASON_REQUIRED` · `PHASE_ALREADY_MERGED` · `PHASE_ALREADY_DROPPED` · `PHASE_IN_USE` · `PHASE_HAS_DEPENDENTS` · `PHASE_DROPPED` | `abandon` refusals, and `request_review` on a dropped phase |
| `SYNC_NOT_CONFIGURED` · `SYNC_DIVERGED` · `SYNC_CHECKSUM` · `SYNC_NO_STATE` | `sync`: no `[sync]` · divergence guard · bad checksum · nothing to send or fetch |
| `CONFIG_INVALID` · `ENVIRONMENT_NOT_CONFIGURED` · `PARAMETER_INVALID` | bad config · `BIFROST_REPO`/`BIFROST_AGENT` missing · bad `what` |
| `BIFROST_ERROR` | any other refusal |

### 8.3 CLI

`bifrost [--repo R] [--db D] <command>` (or `BIFROST_REPO` / `BIFROST_DB`). Without `--repo`, the git
repository of the current directory (also from inside a worktree).

| Group | Commands |
|---|---|
| Setup | `new TITLE --task TEXT [--base-branch B] [--touches G] [--no-commit]` · `init [--force]` · `install-hook` · `guard` · `connect [--client C] [--agent ID] [--dry-run] [--force]` · `disconnect [--client C]` · `doctor [--probe] [--repair]` · `migrate [--dry-run]` |
| Plan | `plan sync\|show\|index DIR [--specs DIR] [--plan F] [--base-branch B] [--prune] [--out F]` · `specs check [DIR] [--specs DIR] [--json]` · `docs check [PATH ...] [--strict] [--json]` · `seed FILE [--no-fetch]` |
| Follow | `reconcile [--apply] [--no-fetch]` · `status` · `pending` · `agents` · `stats` · `tui [--project P] [--theme T]` · `watch [--notify] [--since N] [--interval S]` · `wait [--reviews [A]] [--inbox A] [--ready A] [--timeout S]` · `export [--out F]` |
| Decide | `claim REVIEW --agent A` · `submit REVIEW --agent A --verdict V [--notes N] [--findings JSON] [--user-ok] [--no-fetch]` · `merge PHASE [--user-ok] [--message M] [--script S]` · `merge --queue [--batch]` · `mark-merged PHASE --sha S [--no-fetch]` · `pr open\|sync\|mark-merged` · `grant-round PHASE [--n N]` · `reassign PHASE AGENT` · `abandon PHASE --reason TEXT` · `requests [grant\|decline\|answer ID] [--answer T] [--all]` · `plan-review [approve\|return ID] [--notes T]` |
| State | `sync status\|push\|pull [--force]` · `state export\|import [--file F]` · `remember TEXT [--tag T]` · `forget ID` · `prime` · `gc [--dry-run]` |
| Run | `run [--dry-run] [--reset PHASE]`: starts the configured clients over the queue (see [docs/factory-runner.md](docs/factory-runner.md)) |
| Brain | `brain init\|log\|search\|digest\|reindex` (see [9.4](#94-second-brain-bifrost-brain)) |

### 8.4 Heimdall's guards

| Guard | Where |
|---|---|
| Two phases in the same lane, or with overlapping `touches`, never run together; at most `max_agents` active phases | `ready_work`, `start_phase` |
| Dirty tree, no new commit, protected branch, file outside `touches`, phase of another agent, review already claimed | `request_review` |
| A staged file outside `touches` | `bifrost guard` (pre-commit) |
| `merged` only if the head is an ancestor of `origin/<base_branch>`, after a successful fetch (fail closed) | `submit_review`, `bifrost merge`, `seed` |
| The verdict is stored only if reviewer, claim and `head_sha` are unchanged | `submit_review` |
| A failed worktree creation returns the claim | `start_phase` |
| A critical phase needs `--user-ok`, from the CLI, at an interactive terminal, with `y` | `submit`, `merge` |
| Any merge, or recording one by hand, needs the owner at an interactive terminal | `merge`, `mark-merged`, `pr mark-merged`, `reconcile --apply` |
| The reviewer is never an author of any round (nor, with `review_other_family`, of an author's family) | `claim_review` |
| What is pushed was checked as merged, and is what the owner confirmed | `bifrost merge` |
| A verdict leaves the inbox only on `ack` | `inbox`, `ack` |

### 8.5 Layout

```
bifrost/core.py      rules and state (no MCP SDK): phases, reviews, guards, seed, export
bifrost/server.py    MCP server (stdio), a thin shell over the core
bifrost/cli.py       CLI
bifrost/merge.py   native merge
bifrost/procs.py   runs a command with a deadline and leaves no process behind
bifrost/policy.py  reads the policy from the base commit
bifrost/evidence.py  test skips and loosened checks in a diff
bifrost/gitproof.py  proof from git that a phase is on its base
bifrost/reconcile.py  queue against git
bifrost/flow.py    flow numbers per plan
bifrost/plan.py     plan sync: units and specs into the queue, state into the plan table
bifrost/guard.py    pre-commit guard and hook installer
bifrost/sync.py      snapshots, dir: and s3:// destinations, single-writer guards
bifrost/migrate.py   migration from the old name (ponte)
bifrost/overview.py  read-only queries for the TUI and status views
bifrost/brain/       Second Brain: vault and secret guard (__init__), FTS5 index, git lock, config, CLI
bifrost/tui/         Textual TUI: the app in layers (base, tables, docs_tab, brain_tab, dash_tab,
                     clients_tab, live, writes, app) plus format, load, dash, clients, norse, themes,
                     screens, dialogs
examples/agents/     ready-to-copy prompts & templates (implementer, reviewer, orchestrator, _common)
bin/                 bifrost and bifrost-server launchers
tests/               real git, the CLI, and the server over stdio with an MCP client
```

---

## 9. State across machines: sync, mirror and memory

*What is carved in runestone survives the journey.*

### 9.1 Sync: the database across machines

The state database is local and per machine. `[sync]` backs it up to a destination and restores it
elsewhere, with no external tool besides the `aws` CLI for S3.

| `[sync]` key | Default | Effect |
|---|---|---|
| `destination` | required | `s3://bucket/prefix` (uses the `aws` CLI) or `dir:/absolute/path`. |
| `name` | derived | Repository key under the destination: the slug of the `origin` URL, else the folder name. The same on every machine. |
| `interval` | `60` | Seconds between automatic pushes when the state changed; `0` = manual only. |
| `keep` | `30` | Snapshots kept at the destination. |

```toml
[sync]
destination = "s3://my-bucket/bifrost"
interval = 60
keep = 30
```

The destination holds `<destination>/<name>/state-YYYYMMDDTHHMMSSZ.db.gz` (a consistent SQLite online backup)
and `LATEST.json` (`version`, `when`, `machine`, `writer`, `seq`, `sha256`, `file`), written last.

- **Commands:** `bifrost sync status`, `push`, `pull`; `--force` skips the divergence guard (never the
  checksum).
- **Automatic push:** with `interval > 0`, the MCP server pushes when the `events` position changed, and once
  more on exit. A sync error never fails a phase operation; `bifrost doctor` reports it.
- **Single writer:** `push` refuses when the remote is ahead or was written by another machine since this
  one's last sync; `pull` refuses when the local database is ahead. Every replacing `pull` first copies the
  database to `state.db.before-pull-<timestamp>`, and the snapshot must pass its checksum and SQLite's
  integrity check.
- **New machine:** install bifrost, keep the same `[sync]` (committed), stop any running server, then
  `bifrost sync pull`.

It is a backup and hand-off, not a shared database: two machines writing at the same time are not supported.

### 9.2 Versioned mirror: `bifrost state export|import`

`bifrost state export` writes phases, dependencies, reviews, plans and requests to the owner to
`.bifrost/state.jsonl` (version it in git).
`bifrost state import` only adds what is missing and brings back missing `merged_sha` values.

### 9.3 Durable memory: `remember` and `prime`

Short facts that must outlive a session: a decision, a preference, a pitfall. Inspired by beads'
`bd remember`/`bd prime`. Every write also goes to `.bifrost/memory.jsonl` (version it), and every read merges
that file back by id (content-based id; newest `updated_at` wins; deletion leaves a tombstone), so memory
travels with `git pull`.

```bash
bifrost remember "Sub-agents: Sonnet or Haiku only" --tag preference
bifrost prime            # facts by tag + queue state: run it when opening a session
bifrost forget <id>      # the id shows up in prime
```

The file goes into git: never store personal data in it.

### 9.4 Second Brain: `bifrost brain`

A private diary per project: decisions, pitfalls, meetings and notes, stored as plain Markdown in one
Obsidian-compatible vault outside every code repository. It is opt-in: without `[brain].vault_path` in the
user config, nothing changes and `prime` works as before. Obsidian setup, vault layout and the weekly review
are in [docs/second-brain.md](docs/second-brain.md).

**Boundary.** Three places hold knowledge, and they do not overlap:

| Where | What | Shared |
|---|---|---|
| `remember` / `prime` (`.bifrost/memory.jsonl`) | One-line operational rules of the repo ("run tests with uv") | Team, through git |
| `journal` / `bifrost brain` (the vault) | Micro-decisions, rejected alternatives, pitfalls, meetings, personal notes | Only you; never in a code repo |
| `docs/decisions/*.md` | Formal ADRs, validated by `bifrost docs check` | Team, through git |

Agents call `journal` for non-obvious trade-offs and pitfalls, never for what `git log` already says.

```bash
bifrost brain init ~/second-brain           # vault, git repo, [brain] in the user config
cd ~/Projects/my-client-api
bifrost brain log "Redis TTL 5m; the stampede came from missing jitter"   # kind note, title = 1st sentence
bifrost brain log -k d --title "LRU over LFU" "LFU kept stale hot keys; ARC rejected as too complex"
bifrost brain search "redis ttl"            # this project (the repo of the cwd)
bifrost brain digest --days 7               # weekly review, Markdown on stdout
bifrost doctor                              # brain vault, git and index checks
```

The CLI flags, the MCP tools (`journal`, `recall`), the `[brain]` user config, the security model and the
`BRAIN_*` error codes are in [docs/second-brain.md](docs/second-brain.md#reference).

---

## 10. Docs check

*Read the runes before trusting them.*

`bifrost docs check [PATH ...] [--strict] [--json]` validates the plan's documents by `kind`: plans, units
(units), specs, decisions and runbooks. It is **read-only**: it never writes a file nor creates the state
database.

```toml
# .bifrost/config.toml (every key optional; these are the defaults)
[docs]
plans_glob = "docs/plans/*.md"
units_glob = "docs/plans/unidades/ut-*.md"
specs_glob = "docs/specs/*/SPEC-*.md"
decisions_glob = "docs/decisions/*.md"
runbooks_glob = "docs/runbooks/*.md"
path_roots = ["backend", "frontend", "docs", "infra"]   # cited paths under these roots must exist
```

**Front matter** (TOML between `+++` lines):

| Key | Type | Notes |
|---|---|---|
| `id` | text | Required and unique (a unit and a spec may share one). |
| `title` | text | Required for `unit` and `spec`. |
| `kind` | `plan`, `unit`, `spec`, `decision`, `runbook`, `session` | Missing = inferred from the path and the globs. |
| `status` | enum per kind | `plan`/`unit`/`spec`: `draft`, `active`, `done`, `abandoned`, `archived`. `decision`: `proposed`, `accepted`, `superseded`, `rejected`. |
| `owner`, `area` | text | `area` is lowercase words joined by `-`. |
| `created_at`, `updated_at` | date | `YYYY-MM-DD`. |
| `depends_on`, `absorbs`, `touches` | list of text | Ids of other documents; file globs for `touches`. |
| `lane`, `priority`, `plan` | text, integer, text | `plan` is the id of a unit's parent plan. |

- **Errors** (exit 1): unreadable front matter; `id` missing or repeated; `kind` or `status` outside its enum;
  a field in both spellings; a reference to an unknown id; a cycle; a wrong type or date; a unit or spec
  without `title` or with an unknown field.
- **Warnings** (exit 0, or 1 with `--strict`): no front matter; missing `status`, `owner` or `updated_at`; a
  document still `draft`/`active` for a phase already merged; a unit and a spec with the same `id`; a cited
  path that does not exist; commit SHAs and `file.py:123` line anchors (they age: cite the symbol); a broken
  relative link; an old key spelling.

**Status is declared, progress is derived.** How many units are merged is never typed in a document: it
comes from bifrost's state and git.

---

## 11. Troubleshooting

*When the bridge trembles.*

| Symptom | Cause and fix |
|---|---|
| `set BIFROST_REPO and BIFROST_AGENT in the MCP client configuration` | The registration lacks the variables. `bifrost connect --force`. |
| `request_review` says the branch belongs to no phase | Without `cwd` it uses the server's directory. Pass `cwd=<the phase's worktree>`. |
| Only *"Error executing tool …"*, no message | Should not happen; run the equivalent CLI command to see the real error, and report it. |
| `ModuleNotFoundError: mcp` | Started without the extra. Use `bin/bifrost-server`, or `uv sync --extra server`. |
| Timeout on the first call | `uv` is syncing. Run `uv sync --extra server` once; in Gemini, `--timeout 600000`. |
| `base 'X' does not exist (nor origin/X)` | The integration branch is not published: `git push -u origin X`. |
| `0 commits in origin/X..HEAD` · `there are uncommitted files` | Commit on the phase branch first. |
| `files outside the phase's scope (touches)` | Revert the file, or widen `touches` in the unit and `plan sync`. |
| `… is not an ancestor of origin/X` | Not merged or not pushed yet. Or `plan sync` ran without `--base-branch` and the base fell back to `main`. |
| `could not update origin/X (…)` | `git fetch` failed. Fix network or credentials; `--no-fetch` only with a trustworthy local ref. |
| `review N changed since it was validated` | The review moved underneath. `list_pending`, claim and decide again. |
| `review N is being reviewed by X` | Wait for the verdict, or for the 2 h claim to expire. |
| `the user go-ahead requires an interactive terminal` | Run it yourself: in Claude Code, `! bifrost submit … --user-ok`. |
| `lane B occupied by app-1.1` | Another phase of that lane is active. Wait for its merge. |
| `phase 'X' is reserved for gemini-1, not for …` | Use the same `BIFROST_AGENT` as whoever started it. |
| A commit fails with `ponte: not found` | A hook from the old name: `bifrost migrate` or `bifrost install-hook`. |

**Logs.** Every command logs to **stderr** (stdout is for JSON and tables). The MCP server logs every tool
call, with agent, parameters and a summary of the answer, to `~/.local/state/bifrost/<name>-<hash>/server.log`:
`tail -f` it to see what an agent is doing.

---

## 12. Known limitations

*Even Bifröst falls at Ragnarök. These are the cracks we know of.*

Full threat model: [SECURITY.md](SECURITY.md). bifrost is a coordination gate, not a sandbox.

- **Self-declared identity.** `BIFROST_AGENT`/`--agent` carry no token. A registration's sub-agents all share
  its id; for separate identities, register another name.
- **`--user-ok` and the terminal check are not a security boundary.** A process running as your user can fake
  a terminal or write to SQLite directly. The owner's go-ahead can be given at a terminal with the CLI or in the
  [Terminal UI](#13-terminal-ui)'s confirmation modal, which itself refuses to run without a terminal. The same
  caveat applies to both: they stop an agent that calls the CLI from a shell with no terminal, not a process that
  already runs as your user. For a real guarantee, run agents in a sandbox without access to
  `~/.local/state/bifrost` and the CLI, or approve from another system user.
- **No expiry by default in review or blocked.** A phase `IN_REVIEW` never expires. `CHANGES_REQUESTED` and
  `BLOCKED` expire only with `returned_expiry_minutes`; otherwise the implementer resolves it with a new
  `request_review`, or the owner hands it to another agent with `bifrost reassign <phase> <agent>` (allowed
  outside open/approved reviews).
- **The owner sets the pace.** `APPROVED` phases keep their agent slot, and merges go one at a time at a
  terminal (`merge --queue` takes all but the critical ones after one answer, with `--batch` to test the
  combined result once).
- **No push into an agent's session.** `wait`, `wait_for` and `watch` cover waiting; nothing wakes an idle
  agent from inside MCP.
- **Stacking is opt-in.** A phase starts before a dependency is merged only with `stack_on`. After
  a squash merge of the parent, a child that was not rebased shows the parent's changes.
- **`--agent owner` is a convention.** A `review = "human"` phase and an owner-only plan are refused to agents
  over MCP, and the CLI asks for a terminal, under the same caveat as the merge confirmation above.
- **The TUI only reads the new facts.** The phase detail shows stalled, waiting for an answer, the plan's
  state, the stack and the review evidence; plans and requests are answered from the CLI.
- **One writer at a time** for the synced database.
- `touches` uses segment globs: `*` and `?` never cross `/`, `**` does; a lone `*` matches only root files.

---

## 13. Terminal UI

*Watch the realms from one window.*

`bifrost tui` opens a full-screen app over every bifrost project on this machine: the phase queue, the reviews
waiting and their verdicts, the agents connected, the durable memory, the event log, the repository docs,
the Second Brain vault, and the Dashboard. The owner can act from
it: create a project from a task (`N`), claim a review, grant returns, acknowledge a verdict, sync the plan,
merge or abandon a phase, and connect
or disconnect the MCP clients (Claude Code, Gemini CLI, Codex and the others) on the Agents tab. Reads
never create a file or a directory; writes go through the same core functions as the CLI, and only for a project
that already has a database (connecting a client needs only the repository).

```bash
uv sync --extra tui                          # Textual 8.2.8, only for the TUI
bifrost tui                                  # every project in the state root
bifrost tui --project my-app --theme neutral
```

Keys, tabs, themes, the Norse effects and the terminal requirements are in [docs/tui.md](docs/tui.md).

---

## 14. Development

*Forge new runes.*

```bash
make install        # uv sync --all-extras, and the commands on your PATH
make check          # lint, types and tests: what a change must pass
make test           # every test, including TUI snapshots & MCP stdio
make lint           # ruff check and format check
make typecheck      # pyright (strict)
make format         # ruff format and autofix
make run ARGS="status"      # the CLI of this checkout; `make tui` opens the terminal UI
```

Python 3.14. The core (`bifrost/core.py`) has no dependencies; only `bifrost/server.py` uses the `mcp==2.3.0`
SDK. Tests run with a temporary `HOME` and `XDG_*`, so no test touches your real client registrations.

Quirks of SDK 2.x:

- The API is `from mcp.server.mcpserver import MCPServer` (1.x called it `FastMCP`).
- An ordinary exception in a tool reaches the client only as "Error executing tool …". That is why
  `server._state` turns `BifrostError` into `ToolError`, which the SDK forwards with its text.

Possible next step: active delivery of verdicts into agent sessions.

<p align="center"><sub>ᛒ ᛁ ᚠ ᚱ ᛟ ᛊ ᛏ</sub></p>
