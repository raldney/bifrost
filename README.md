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

The state lives in `~/.local/state/bifrost/<name>-<hash>/state.db`, outside any repository. The hash comes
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
    APPROVED --> PR_OPEN: bifrost pr open (strategy = "pr")
    PR_OPEN --> MERGED: bifrost pr sync / mark-merged
    APPROVED --> MERGED: owner merges, verified in git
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
        Note over B: head check, [merge].checks, merge --no-ff, push, ancestor check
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

bifrost is not published as a package yet (`pyproject.toml` has `package = false`). Run it from a checkout:

```bash
git clone git@github.com:raldney/bifrost.git ~/code/bifrost
cd ~/code/bifrost
uv sync --extra server                                   # the core and the MCP SDK (mcp==2.3.0)
uv run --extra server pytest -q                          # every test green = healthy install
ln -s ~/code/bifrost/bin/bifrost ~/.local/bin/bifrost    # puts `bifrost` on PATH
```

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
(file patterns the phase may change), `branch`, `critical`, `plan_file` (path of the plan file), `absorbs`, plus
the document fields of the [docs check](#10-docs-check) (`kind`, `status`, `owner`, `area`, `created_at`,
`updated_at`, `plan`). Keys are English. The old Portuguese spellings still read as aliases (the list is in the
[migration guide](docs/migrating-from-ponte.md#renamed-in-english)). Writing a field in both spellings is an error.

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
of the current directory. It is idempotent; `--force` redoes a registration. Options: `--client X`
(repeatable), `--agent <id>` (with a single client), `--repo <path>`. `bifrost disconnect` undoes it.

`doctor` shows, line by line, what is up (launcher, `uv`, `origin`, database, open reviews, sync, each
client's registration, leftovers of the old `ponte` name) and the command that fixes each failure. A
registration **disabled** by an untrusted folder (Gemini CLI) shows up too.

Each agent needs **its own** registration with a **different `BIFROST_AGENT`**: the id is how bifrost knows
who claimed a phase and who may review it.

> [!TIP]
> Ready-to-copy agent prompts and doc templates live in [examples/agents/](examples/agents/):
> `implementer.md`, `reviewer.md`, `orchestrator.md`, `_comum.md`, and `unit-template.md`.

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
  -e BIFROST_REPO="$HOME/code/my-app" -e BIFROST_AGENT=gemini-1 --timeout 30000
```

`--trust` skips Gemini's per-tool confirmation. Every bifrost guard still applies, but the human confirmation
is gone.

**opencode** has no `mcp add`: `bifrost connect --client opencode` writes `mcp.bifrost` into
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
| `BIFROST_DB` | Database path. Default `~/.local/state/bifrost/<name>-<hash>/state.db`. |
| `BIFROST_ADMIN` | `1` also exposes `upsert_phase`. Only for whoever registers phases. |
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
| `common_rules` | `"_comum.md"` | Common execution rules, relative to the units directory; every instruction points to it. |
| `branch_pattern` | `"feat/[a-z0-9]+-(?P<phase>.+)"` | Phase branch regex; the `phase` group is passed to the legacy script. |
| `max_agents` | `3` | Active phases at the same time (`IN_PROGRESS`, `IN_REVIEW`, `CHANGES_REQUESTED`, `APPROVED`). |
| `max_rounds` | `3` | Returns per phase before the owner is called. |
| `empty_touches` | `"refuse"` | A phase without `touches` and with changed files: `"refuse"` refuses the review (safe), `"allow"` skips the scope check. |
| `review_gate` | absent | Quality gate run by `request_review` (below). |
| `merge` | `{}` | Native `bifrost merge` (see [6.3](#63-owner-the-merge)). |
| `sync` | absent | Backup and hand-off of the state database (see [9.1](#91-sync-the-database-across-machines)). |
| `docs` | `{}` | Globs of `bifrost docs check` (see [10](#10-docs-check)). |
| `specs` | `{}` | Project rules of `bifrost specs check` (see [3.2](#32-checking-units-and-specs-bifrost-specs-check)). |

```toml
critical_paths = ["db/migrations/", ".github/workflows/", "Dockerfile"]
protected_branches = ["main", "master", "develop"]
max_agents = 2
max_rounds = 4

[review_gate]
commands = ["ruff check {files}", "ruff format --check {files}"]
cwd = "backend"
```

Whatever the config says, changing `.bifrost/config.toml`, `.bifrost/state.jsonl`,
`.bifrost/memory.jsonl` or the `integration_script` script always makes a review critical.

**`[review_gate]`.** `request_review` runs each command in `commands` over the files the phase changed against
its base (filtered by `extensions`, default `[".py"]`, and by `cwd`, default `.`). `{files}` becomes those
paths as separate arguments (no shell). A failing, missing or slow command (`timeout_s`, default 300) refuses
the request with `REVIEW_GATE_FAILED` and the last lines of its output. With no matching file, nothing runs.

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
   `instructions` and `env` (`BIFROST_AGENT`, plus a fixed `S3_PREFIXO_CHAVES=dev-<agent>` kept from the
   project bifrost grew up in).
   - An existing worktree is reused.
   - If git fails (missing base, say), the claim is **returned** and the phase goes back to its previous state.
   - If only `git fetch` fails, the phase starts from the local ref and the answer carries an `warning`.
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
2. **`claim_review(review_id)`** claims atomically. Refused for the phase's author.
3. Reviews the branch (`git diff <base>...<branch>`, tests, scope). The claim lasts 2 h.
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

1. The phase branch's HEAD must equal the approved review's `head_sha` (`MERGE_HEAD_DIVERGED`).
2. Each `[merge].checks` command runs in the phase's worktree (`MERGE_CHECK_FAILED`).
3. In the integration checkout, which must be clean and on the phase's `base_branch` (`MERGE_WRONG_BASE`),
   bifrost fast-forwards the base, runs `git merge --no-ff` of the approved sha (`MERGE_CONFLICT` aborts it)
   and pushes, with up to 3 attempts (`MERGE_PUSH_FAILED`).
4. git must confirm the sha is an ancestor of `origin/<base>`. The phase becomes `MERGED` and the review's
   verdict becomes `merged`.
5. Each `[merge].after` command runs in the integration checkout with `BIFROST_PHASE`, `BIFROST_BRANCH`,
   `BIFROST_BASE_BRANCH` and `BIFROST_REVIEW` in the environment (`MERGE_HOOK_FAILED`; the phase is already
   merged).

```toml
[merge]
strategy = "direct"                  # "direct" (default) | "pr" (push branch + gh pr)
pr_draft = false                     # optional, only for strategy = "pr"
pr_require_owner = false             # optional: require interactive y/N before opening a PR (default false)
worktree = "../integration"          # checkout of the base; relative to the repo (direct mode)
checks = ["make check"]              # run in the phase's worktree
cwd = "backend"                      # optional, relative to the worktree
after = ["./tools/notify.sh"]       # optional hooks after the merge or PR (BIFROST_PR_URL in pr mode)

[merge.worktrees]                    # optional: one checkout per base (direct mode)
staging = "."
"integration/v2" = ".claude/worktrees/integ-v2"
```

**Pull-request mode (`strategy = "pr"`).** For repositories where direct pushes to the integration branch are
blocked and approved phases go to Pull Requests, set `strategy = "pr"` under `[merge]`. In this mode,
`bifrost merge <phase>` refuses (`MERGE_STRATEGY_IS_PR`) and the owner uses `bifrost pr`:

```bash
bifrost pr open app-1.4              # checks, git push -u, gh pr create (or reuses open PR) -> PR_OPEN
bifrost pr sync                      # inspects PR_OPEN phases via `gh pr view` -> marks MERGED (incl. squash/rebase)
bifrost pr mark-merged app-1.4       # manual fallback (accepts --sha) when `gh` is unavailable
```

- `PR_OPEN` frees the agent slot, `lane`, `touches` and `blocked_by` so work keeps flowing while the PR awaits
  human review.
- **Stacked PRs:** when a phase depends on a single `PR_OPEN` phase, `start_phase` automatically sets its
  `base_branch` to the parent PR's branch (and records `stacked_on`), so the new worktree inherits the parent's
  commits, `request_review` diffs only the child's commits, and `bifrost pr open` targets the parent branch on
  GitHub. If a phase has 2+ simultaneous `PR_OPEN` dependencies (diamond), it stays waiting until at most one
  remains open.

The merge does not rewrite the plan table: run `plan sync` again to refresh it.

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

---

## 7. Day-to-day operation

*Heimdall needs no sleep; you do. Let the horn wake you.*

```bash
bifrost status                       # every phase and its status
bifrost pending                      # reviews waiting for a reviewer
bifrost agents                       # who is connected right now
bifrost stats                        # per agent: phases, merged, returns, findings by severity
bifrost prime                        # memory and queue state, for opening a session
```

### 7.1 Presence

Each MCP server registers a **session** on startup, beats every 20 s (every tool call also counts) and
unregisters on exit. A session is **lost** when its pid dies or 90 s pass without a signal.

### 7.2 Gjallarhorn: `watch` and `wait`

```bash
bifrost watch                        # follows events in real time (Ctrl+C exits)
bifrost watch --notify               # also a desktop notification (notify-send)
bifrost wait --reviews               # blocks until a pending review exists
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
- **An agent vanished mid-phase:** the 30 min claim renews on every tool call and every heartbeat. Once the
  session drops, the phase becomes `ABANDONED` 30 minutes later and shows up for another agent; the worktree
  and branch are reused.
- **Hand a phase to another agent:** `bifrost reassign <phase> <agent>` (owner only, CLI). The holder's
  heartbeats keep its claim alive while its session is open, so the claim would never expire. Keeps branch,
  worktree and commits. Allowed from `IN_PROGRESS`, `ABANDONED`, `CHANGES_REQUESTED` and `BLOCKED`; refused
  while a review is open or approved.
- **Hit the return limit:** the owner allows another round with `bifrost grant-round <phase> [--n 1]`.
- **A phase leaves the plan for good:** `bifrost abandon <phase> --reason "<text>"` marks it `DROPPED`.
  Allowed from `OPEN`, `ABANDONED`, `CHANGES_REQUESTED` and `BLOCKED`; refused while someone works on it or
  while a live phase depends on it. `plan sync` never brings it back.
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
| `upsert_phase(...)` | admin (`BIFROST_ADMIN=1`) | Registers or updates a phase; never touches its state. |

Also: the prompt `prime`, and the read-only resources `bifrost://status`, `bifrost://queue` (the queue
without renewing or claiming) and `bifrost://phase/{phase_id}`. Every answer carries an `warning` when bifrost's
code changed after the server started ("restart the client session").

<details>
<summary>MCP contract details: annotations, closed values, outputSchema</summary>

- **Annotations:** `status`, `agents`, `list_pending`, `whoami` and `wait_for` are read-only. `ready_work`,
  `inbox` and `prime` renew the agent's claim or sync memory (idempotent, non-destructive). `ack` and
  `remember` are idempotent; `claim_review` and `request_review` create state on every call; `start_phase` and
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
| `REVIEW_DATA_REQUIRED` | empty `summary` or `tests` |
| `TOUCHES_EMPTY` · `SCOPE_VIOLATION` | phase without `touches` · files outside `touches` |
| `REVIEW_GATE_FAILED` | a `[review_gate]` command failed |
| `RETURN_LIMIT_REACHED` · `REVIEW_IN_PROGRESS` | `max_rounds` reached · a reviewer holds the review |
| `REVIEW_NOT_FOUND` · `REVIEW_UNAVAILABLE` · `REVIEWER_IS_AUTHOR` | no such review · already claimed or decided · reviewer is the author |
| `REVIEW_NOT_CLAIMED` · `CLAIM_EXPIRED` · `REVIEW_CHANGED` | not claimed · claim expired · changed since validation |
| `VERDICT_INVALID` · `FINDINGS_REQUIRED` · `FINDING_INCOMPLETE` · `SEVERITY_INVALID` | bad verdict · findings missing · field missing · bad severity |
| `APPROVED_WITH_SEVERE_FINDING` · `BLOCKED_WITHOUT_NOTES` | `approved` with a severe finding · `blocked` without `notes` |
| `CRITICAL_PHASE_WITHOUT_USER_OK` | critical merge without the owner's go-ahead |
| `MERGE_NEEDS_OWNER` | `bifrost merge` without an interactive terminal |
| `MERGE_NOT_VERIFIED` | head not in the base, or the fetch failed |
| `MERGE_HEAD_DIVERGED` · `MERGE_CHECK_FAILED` · `MERGE_WRONG_BASE` · `MERGE_DIRTY` | native merge: head moved · a check failed · wrong base checked out · dirty checkout |
| `MERGE_CONFLICT` · `MERGE_PUSH_FAILED` · `MERGE_HOOK_FAILED` | native merge: conflict (aborted) · push failed 3 times · a `after` hook failed |
| `MERGE_NO_BRANCH` · `MERGE_NO_WORKTREE` | native merge: phase branch or worktree missing |
| `MERGE_STRATEGY_IS_PR` · `GH_NOT_FOUND` · `GH_TIMEOUT` | `bifrost merge` on a `strategy = "pr"` repo · `gh` missing or timed out |
| `PR_PUSH_FAILED` · `PR_CREATE_FAILED` · `PR_HOOK_FAILED` · `MERGE_SHA_REQUIRED` | `bifrost pr`: push failed · `gh pr create` failed · `after` hook failed · no SHA for `mark-merged` |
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
| Setup | `init [--force]` · `install-hook` · `guard` · `connect [--client C] [--agent ID] [--dry-run] [--force]` · `disconnect [--client C]` · `doctor [--probe] [--repair]` · `migrate [--dry-run]` |
| Plan | `plan sync\|show\|index DIR [--specs DIR] [--plan F] [--base-branch B] [--prune] [--out F]` · `specs check [DIR] [--specs DIR] [--json]` · `docs check [PATH ...] [--strict] [--json]` · `seed FILE [--no-fetch]` |
| Follow | `status` · `pending` · `agents` · `stats` · `tui [--project P] [--theme T]` · `watch [--notify] [--since N] [--interval S]` · `wait [--reviews] [--inbox A] [--ready A] [--timeout S]` · `export [--out F]` |
| Decide | `claim REVIEW --agent A` · `submit REVIEW --agent A --verdict V [--notes N] [--findings JSON] [--user-ok] [--no-fetch]` · `merge PHASE [--user-ok] [--message M] [--script S]` · `pr open PHASE [--title T] [--body B] [--draft] [--user-ok]` · `pr sync` · `pr mark-merged PHASE [--sha SHA]` · `grant-round PHASE [--n N]` · `reassign PHASE AGENT` · `abandon PHASE --reason TEXT` |
| State | `sync status\|push\|pull [--force]` · `state export\|import [--file F]` · `remember TEXT [--tag T]` · `forget ID` · `prime` |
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
| Any merge needs the owner at an interactive terminal | `bifrost merge` |
| The reviewer is never the author | `claim_review` |
| A verdict leaves the inbox only on `ack` | `inbox`, `ack` |

### 8.5 Layout

```
bifrost/core.py      rules and state (no MCP SDK): phases, reviews, guards, seed, export
bifrost/server.py    MCP server (stdio), a thin shell over the core
bifrost/cli.py       CLI
bifrost/merge.py   native merge
bifrost/pr.py      pull-request workflow (`strategy = "pr"`): open, sync, manual mark-merged
bifrost/plan.py     plan sync: units and specs into the queue, state into the plan table
bifrost/guard.py    pre-commit guard and hook installer
bifrost/sync.py      snapshots, dir: and s3:// destinations, single-writer guards
bifrost/migrate.py   migration from the old name (ponte)
bifrost/overview.py  read-only queries for the TUI and status views
bifrost/brain*.py    Second Brain vault, FTS5 index, secret guard, git lock
bifrost/tui/         Textual TUI (app, dash, format, load, norse, themes, brain_modal)
examples/agents/     ready-to-copy prompts & templates (implementer, reviewer, orchestrator, _comum)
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
and `LATEST.json` (`versao`, `quando`, `maquina`, `escritor`, `seq`, `sha256`, `arquivo`), written last.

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

`bifrost state export` writes phases, dependencies and reviews to `.bifrost/state.jsonl` (version it in git).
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

#### CLI

| Command | Flags (defaults) | Behaviour |
|---|---|---|
| `bifrost brain init <vault_path>` | none | Creates `projects/`, `inbox/`, `.gitignore`, runs `git init` and the first commit, writes `[brain].vault_path`. Idempotent. |
| `bifrost brain log [TEXT]` | `-k/--kind` `d\|p\|m\|n` or `decision\|pitfall\|meeting\|note` (`note`); `--title`; `--project SLUG`; `--tag T` (repeatable) | Title is `--title` or the first sentence of `TEXT`. Inside a repo it writes to that project (same path as MCP `journal`: rate limit, dedup, auto-commit). Outside a repo a `note` goes to `inbox/`; other kinds need `--project`, else `BRAIN_PROJECT_REQUIRED`. `--project` writes to `projects/<slug>/` and skips the repo binding check (the CLI is the trusted local user). |
| `bifrost brain search QUERY` | `--project P`; `-k/--kind K`; `--all`; `--limit N` (10); `--json` | Default project is the repo of the cwd. Outside a repo pass `--project` or `--all`, else `BRAIN_PROJECT_REQUIRED`. `--all` reads every project and is not gated by `allow_cross_project_recall` (see Security). |
| `bifrost brain digest` | `--days N` (7); `--project P` | Markdown grouped by date, then project, then kind, oldest first. Outside a repo without `--project` it spans all projects. Prints to stdout. |
| `bifrost brain reindex` | none | Full sync of `.brain/index.db` with the Markdown files; prints `indexed= removed= unchanged= skipped=`. |

Errors from the CLI print as `bifrost: <message>` with exit code 1; the code is not printed (see the code table).

#### MCP tools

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

#### Config: `~/.config/bifrost/config.toml`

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

#### Security model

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

#### Error codes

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
| Timeout on the first call | `uv` is syncing. Run `uv sync --extra server` once; in Gemini, `--timeout 30000`. |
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
- **No automatic expiry in review or blocked.** A phase `IN_REVIEW`, `CHANGES_REQUESTED` or `BLOCKED` does not
  expire automatically; today the implementer resolves it with a new `request_review`, or the owner hands it
  to another agent with `bifrost reassign <phase> <agent>` (allowed outside open/approved reviews).
- **The owner sets the pace.** `APPROVED` phases keep their agent slot, and merges go one at a time at a
  terminal. There is no merge queue and no batch merge.
- **No push into an agent's session.** `wait`, `wait_for` and `watch` cover waiting; nothing wakes an idle
  agent from inside MCP.
- **No branch stacking.** A phase starts only after its dependencies are merged.
- **One writer at a time** for the synced database.
- `touches` uses segment globs: `*` and `?` never cross `/`, `**` does; a lone `*` matches only root files.

---

## 13. Terminal UI

*Watch the realms from one window.*

`bifrost tui` opens a full-screen app over every bifrost project on this machine: the phase queue, the reviews
waiting and their verdicts, the agents connected, the durable memory, the event log, the repository docs,
the Second Brain vault, and the Dashboard. The owner can act from
it: claim a review, grant returns, acknowledge a verdict, sync the plan, and merge or abandon a phase. Reads
never create a file or a directory; writes go through the same core functions as the CLI, and only for a project
that already has a database.

### Install and start

```bash
uv sync --extra tui                          # Textual 8.2.8, only for the TUI
bifrost tui                                  # every project under ~/.local/state/bifrost
bifrost tui --project sindipay --theme neutral
```

Without the extra, `bifrost tui` prints the install command and exits with status 1. Stdin and stdout must be
a terminal; otherwise it exits with status 1 and a message. `--project` takes the project's name or id, and an
unknown one exits with status 1 before anything opens.

### Layout

Wide (100 columns and more): the projects on the left, the tabs on the right, the event strip at the bottom.
From 80 to 99 columns the project list is a picker (`p`). Below 100 columns the strip is hidden, and the Events
tab shows the same events. Below **60×16** the app shows `terminal too small (needs 60x16)` and nothing else;
it restores its state when the window grows again.

Each tab shows its own states: loading, empty (with the command that fills it, such as `bifrost plan sync`),
an error with the core's message, and "not initialized" for a project without a database. A database that
cannot be read shows `disconnected` and the app keeps retrying.

### Keys

| Key | Tab | What it does |
|---|---|---|
| `enter` | queue, reviews | open the phase: its card, blockers, touches and last review (`esc` returns) |
| `/` | queue, docs, brain | filter the queue by id, title or lane; the docs tree by title or path; FTS5 search in brain (`esc` clears) |
| `h` | queue | show or hide the history: merged, dropped and abandoned phases (hidden by default) |
| `d` | any | jump to the Dashboard tab |
| `v` | brain, dash | toggle scope between the current project and all projects |
| `n` | brain | open the modal to create a new vault note |
| `i` | brain | cycle note kind filter (`all`, `decision`, `pitfall`, `meeting`, `note`) |
| `enter` | docs | show the selected document; after a filter, `enter` hands the keys back to the tree |
| `enter` | dash | jump directly to the selected review, queue phase, or project |
| `r` | docs, brain, dash | reload docs, reindex the brain vault, or reload dash stats and multi-project pulse |
| `f` | docs | jump to the unit's phase in the queue (a unit with a phase id only) |
| `o` | phase | open the phase's document in the Docs tab (`esc` closes the phase first) |
| `c` | reviews | claim the review as the reviewing agent (`BIFROST_AGENT`, editable); `enter` confirms |
| `k` | reviews | acknowledge the verdict on a review, as its author; `enter` confirms |
| `g` | queue | grant returns on the phase (`--n`, default 1); `enter` confirms |
| `m` | queue | integrate an `APPROVED` phase: `bifrost merge` (or `bifrost pr open` when `[merge].strategy = "pr"`), then the owner's modal; only `y` runs |
| `P` | any | run `bifrost pr sync` on the current project and reload all tabs |
| `a` | queue | abandon the phase with a reason; only `y` abandons |
| `s` | any | sync the queue with the plan (units folder and integration branch); `enter` confirms |
| `p` | any, under 80 columns | show or hide the project picker |
| `t` | any | switch the theme between `nordic` and `neutral` |
| `?` | any | the keys above, read from the app's own bindings |
| `q` | any | quit |

Every write shows the exact effect and the equivalent CLI line before it runs. A key that cannot run says why
(for example, `m` on a phase that is not `APPROVED`). A refused write changes nothing. The owner's modal answers
only to `y`; `n` or `esc` cancels, and quitting while it is open cancels too.

### The queue: groups of next action

The queue lists the phases in groups, in the order of what needs doing next. Each group has a header row with
its count (`review · 3`); a header row is not a phase, so `m`, `a`, `g` and `enter` on it say so and do nothing.

1. **approved**: waiting for the owner's merge; the oldest approval first.
2. **review**: in review or with changes requested; the oldest request first.
3. **working**: a phase an agent started; the oldest start first.
4. **ready**: no pending blocker; by priority, then by how many live phases it unblocks (directly or through
   others), then by id.
5. **blocked**: waits for a pending blocker, or its last verdict is `blocked`; the fewest pending blockers
   first, then by priority, then by id.
6. **merged**, then **dropped/abandoned**: hidden. The header says `(h to show)`; `h` shows them, and then
   `(h to hide)`. Within them, the merged phases are the most recent first.

A filter (`/`) keeps the groups: a group with no match is left out, and the order of the rest does not change.
The cursor stays on its phase across a reload and across `h`. Pending blockers and unblocked counts come from
the whole queue, so a filter cannot change them. A phase whose status is not one of the core's is shown in a
last group, `other`, and never hides the rest of the queue.

### Docs tab

The Docs tab browses the repository's plans, units, specs, decisions and runbooks, and reads them. It is the
only tab that reads files, not the database, and it writes nothing: no file, no database, no cache in the repository.

- **What is listed.** The `[docs]` globs of `.bifrost/config.toml` (repository-relative; the defaults are in section 10).
  Grouped as Plans, Units, Specs, Decisions and Runbooks, each with its count. A file that resolves outside the
  repository (a symlink) is not listed.
- **Titles.** The front matter `title`, else the first `# ` heading outside a code block, else the file name.
  A broken front matter does not hide the document.
- **Header.** The path, then `status`, `owner` and `updated_at` when the front matter gives them.
- **Reading.** The body without the front matter, rendered as Markdown. A file over 1 MB is not shown; a path
  outside the repository (`..` or a symlink) is refused; bytes that are not UTF-8 are refused.
- **Units and phases.** A unit shows its phase id. From the phase screen, `o` opens the unit that defines the
  phase; from a unit, `f` goes to the phase in the queue. A phase that is not in the queue says so.
- **Unknown repository.** The tab says so and lists nothing; the project's registry entry (above) names the path.
- **Narrow terminals.** Below 80 columns the tree is a short strip above the text; every row stays reachable.
- **Theme.** `nordic` labels it `Eddas · docs` with the rune ᚨ (ansuz, the spoken and written word: the Eddas are
  lore set down in writing); `neutral` labels it `Docs` with no rune.

### Brain tab

The Brain tab browses your private [Second Brain](#94-second-brain-bifrost-brain) vault without leaving the TUI:
FTS5 search (`/`), kind cycling (`i`), project vs. all-projects scope (`v`), full reindex (`r`), and a modal
to create new notes (`n`). `nordic` labels it `Mimir · brain` with the rune `ᛗ`; `neutral` labels it `Brain`.

### Dashboard tab

The Dashboard tab answers *"what needs my attention right now?"* in one screen (`d` jumps to it from any tab):

- **KPI strip**: progress bar (`merged/alive`), pending reviews, approved merges, blocked phases, online
  agents, durable memory count, and 7-day Second Brain note count.
- **Needs Attention**: actionable items sorted by urgency (`REVIEW` critical → `REVIEW` → `MERGE` → `CHANGES`
  → `BLOCKED` / `ABANDONED`). `enter` jumps straight to the corresponding review or queue phase.
- **Agents & Stats**: live sessions combined with read-only `core.stats` (`MRG`, `RET/P`, `BLK`).
- **Multi-project pulse (`v`)**: switches between the selected project and all initialized projects on the
  machine; `enter` selects that project and opens its queue.
- **Layout & theme**: 2 columns from 100 columns wide, stacked below 100, and compact on the `60×16` floor.
  `nordic` labels it `Yggdrasil · dash` with the rune `ᛇ`; `neutral` labels it `Dash`.

### Themes

- `nordic` (default) uses the saga names next to the technical ones (`Norns · queue`), and the Norse effects below.
- `neutral` uses the technical names only, with a low-chroma palette and none of the effects.

The theme comes from, in order: `NO_COLOR` or `TERM=dumb` (forces `neutral` with ASCII glyphs, and `t` does
nothing), then `--theme`, then `tui.toml`, then `nordic`.

```toml
# ~/.config/bifrost/tui.toml (both keys optional)
[tui]
theme = "neutral"        # nordic | neutral
poll_interval = 1.0      # seconds between two reads of the event log (positive number)
```

### Norse effects (nordic only)

`nordic` adds these to the saga names. Every one is drawn only in `nordic`: `neutral`, `NO_COLOR`, `TERM=dumb`
and ASCII-only output draw none of them. Each effect repeats a word that is already on screen, so nothing is
lost when it is off.

- **Bifröst bar**: one line under the header, in the banner's three bands (red, green, blue). Its filled part is
  the share of merged phases of the selected project, with the count at the end (`7/12 crossed`); the rest is
  dotted. A project with no phases shows an unlit bar and no count. Hidden in `neutral`.
- **Header**: from 80 columns, a rune band flanks the title: `ᚠᚢᚦᚨᚱᚲ ᛒ bifrost ᚲᚱᚨᚦᚢᚠ`. Below 80, `ᛒ bifrost`.
- **Panels**: a double border around the projects list and around each tab's content, with a rune before each
  border title: projects ᚱ (raidho, the road), queue ᚾ (naudiz, need), reviews ᛏ (tiwaz, judgement), agents
  ᛉ (algiz, the watch), memory ᛟ (othala, what is kept), events ᚷ (gebo, the exchange), docs ᚨ (ansuz, the word),
  brain ᛗ (mannaz, memory/mind), dash ᛇ (eihwaz, Yggdrasil). The frames need 80×20;
  below that the panels keep their thin borders.
- **Heimdall's watch**: the header counts the connected agents: `ᛉ 3 watching`. `neutral` says `3 agents`.
- **Gjallarhorn**: when a poll brings a review that was not waiting, or a phase that just merged, the bar
  shimmers once, for about 600 ms. No timer runs otherwise, and the owner's own reloads after a write do not
  shimmer.
- **The arc**: above the queue's empty text, a three-band arc of three lines, from 80×24. The text itself does
  not change.

They turn off in four ways. `t` switches to `neutral` at runtime. `--theme neutral` and `theme = "neutral"` in
`tui.toml` choose it at start. `NO_COLOR` (set at all) or `TERM=dumb` force it, with ASCII glyphs. And
`BIFROST_REDUCED_MOTION` (set at all) removes the motion only: the shimmer. The bar, the frames, the arc and the
runes stay, since none of them moves.

Status glyphs always come with a word in the table and the detail view, so the meaning does not depend on
color. Without Unicode, `NO_COLOR` and `TERM=dumb` give the ASCII set: `o` ready, `*` working, `~` in review,
`<` changes requested, `^` approved, `x` blocked, `!` abandoned, `+` merged, `.` dropped.

### Projects

A project is a folder under `~/.local/state/bifrost/` that holds a `state.db`. Its repository is recovered from
the database; a project whose repository cannot be found is still listed, and its git actions are disabled.
To name a repository explicitly, or to list a project that has no database yet, use the registry
`~/.config/bifrost/projects.toml`:

```toml
[projects.sindipay-1a2b3c4d]        # the folder name: sets or overrides the repository path
path = "/home/me/code/sindipay"

[projects.extrator]                 # no folder yet: shown as "not initialized", nothing is created
path = "/home/me/code/extrator"
```

`path` is required and must be a string. A path that does not exist is ignored. An invalid file shows an error
notice with `REGISTRY_INVALID`, and the app starts with no projects listed.

### Terminal requirements

- A terminal on stdin and stdout (a TTY), not a pipe or a script.
- UTF-8, for the glyphs and the rune. Without it, use `NO_COLOR=1`, which switches to the ASCII set.
- At least 60 columns and 16 rows.

Checked in a pseudo-terminal (the smoke run). Other terminal emulators, tmux and SSH are not verified. Wide
characters are cut by display width in the unit tests; they are not checked in a rendered screen.

---

## 14. Development

*Forge new runes.*

```bash
uv sync --all-extras
uv run --all-extras python -m pytest -n auto -q     # every test, including TUI snapshots & MCP stdio
uv run ruff check bifrost tests && uv run --all-extras python -m pyright
```

Python 3.14. The core (`bifrost/core.py`) has no dependencies; only `bifrost/server.py` uses the `mcp==2.3.0`
SDK. Tests run with a temporary `HOME` and `XDG_*`, so no test touches your real client registrations.

Quirks of SDK 2.x:

- The API is `from mcp.server.mcpserver import MCPServer` (1.x called it `FastMCP`).
- An ordinary exception in a tool reaches the client only as "Error executing tool …". That is why
  `server._state` turns `BifrostError` into `ToolError`, which the SDK forwards with its text.

Possible next steps: a merge queue, batch merge, branch stacking, active delivery of
verdicts into agent sessions.

<p align="center"><sub>ᛒ ᛁ ᚠ ᚱ ᛟ ᛊ ᛏ</sub></p>
