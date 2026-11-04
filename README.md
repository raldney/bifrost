# ponte

> New here? Read the [quickstart](docs/quickstart.md) (three commands).

Coordinates several coding agents (Gemini, Claude, Codex…) over a git repository. Each agent takes a
**phase** (unit of work) on its own branch and worktree, delivers it with a structured **review**, and ponte
**blocks** whatever must not happen: two phases in the same lane, a file outside the scope, a dirty tree, a merge
that is not actually in git. It calls no LLM: it is a SQLite database plus deterministic rules that answer
"what is unblocked right now".

It was born from the plan `docs/plans/handoff-mcp-server.md` of `extrator-calculos` and adapted to the PJC
compiler refactor (integration branch, lanes, per-phase scope, agent limit).

## Contents

1. [How it works, in one picture](#1-how-it-works-in-one-picture)
2. [Installation](#2-installation)
3. [Registering the phases](#3-registering-the-phases)
4. [Registering the server in the clients](#4-registering-the-server-in-the-clients)
5. [Smoke test](#5-smoke-test)
6. [A phase, step by step, end to end](#6-a-phase-step-by-step-end-to-end)
7. [Day-to-day operation](#7-day-to-day-operation) (includes presence and notifications)
8. [Reference](#8-reference)
9. [Troubleshooting](#9-troubleshooting)
10. [Known limitations](#10-known-limitations)
11. [Development](#11-development)

Also: [Sync: the state database across machines](#sync-the-state-database-across-machines) and
[Docs check](#docs-check-ponte-docs-check).

---

## Quick start: `init`, `guard` and `install-hook`

Short guide: [docs/quickstart.md](docs/quickstart.md).

- **`ponte init`** (inside the target repository, or `--repo`): creates `.ponte/config.toml` with every key
  commented out and the defaults, adds `.claude/worktrees/` to `.gitignore` (without duplicating it) and warns,
  without failing, if there is no `origin`. Idempotent: it does not overwrite an existing config (`--force` redoes
  it). It does not register MCP clients: that is `ponte connect`'s job. It ends by listing the next steps
  (`connect`, `plan sync`, `doctor`).
- **`ponte guard`**: runs in a phase worktree and refuses (exit 1, listing the files and naming the phase) a
  commit with a staged file outside `touches`, with the same pattern matching and the same `touches_vazio` rule as
  `request_review`. A branch that belongs to no phase: exits 0 and does nothing.
- **`ponte install-hook`**: writes the `pre-commit` (in the common git hooks directory, which worktrees share)
  calling `ponte guard`. It is marked with a signature comment; it is idempotent and **refuses** to overwrite a
  `pre-commit` that is not ponte's (call `ponte guard` inside it). The hook points to the `bin/ponte` of this
  installation. `git commit --no-verify` bypasses it: `request_review` remains the final guard.

---

## 1. How it works, in one picture

Four roles. The first two are agents; the other two are you.

| Role | Who | What it does |
|---|---|---|
| **Implementer** | Gemini (`gemini-1`) | `ready_work` → `start_phase` → works → `request_review` → reads the `inbox` |
| **Reviewer** | Claude (`claude-1`) | `list_pending` → `claim_review` → `submit_review` |
| **Owner** | you | **merges** the phase branch into the integration branch and gives `--user-ok` on critical phases |
| **Orchestrator** | you or an agent | registers phases and follows along (`status`) |

```
 Gemini                         ponte (database + git)                     Claude
   │  ready_work ───────────────▶ queue: what is unblocked                   │
   │  start_phase(0.4) ─────────▶ claim + worktree + branch                   │
   │  ...works, commits...                                                    │
   │  request_review ───────────▶ checks: clean tree, commits, scope          │
   │                             review PENDING ───────────────▶ list_pending │
   │                                                            claim_review  │
   │                                                            submit_review │
   │  inbox ◀──────── verdict: approved | merged | changes_requested | blocked ──────────┘
   │  ack
 you: git merge --no-ff feat/pjc-0-4  →  integration branch  →  ponte checks git and marks MERGED
```

The state lives in `~/.local/state/ponte/<name>-<hash>/state.db`, outside any repository. The hash comes from the
common git directory: all the worktrees of a repository use the same database, and two repositories with the same
name in different folders do not get mixed. Each **phase** has: instructions, `base_branch` (the integration
branch, not `staging`), lane (`lane`), scope (`touches`), priority, dependencies. The **status is derived**, never
stored:

```
OPEN → IN_PROGRESS → IN_REVIEW → CHANGES_REQUESTED | BLOCKED | MERGED
                 └─ ABANDONED (the 30-minute claim expired without the agent giving a sign of life)
OPEN | ABANDONED | CHANGES_REQUESTED | BLOCKED → DROPPED (`ponte abandon`: out of the plan for good)
```

### 1.1 The whole flow, in diagrams

**Phase status and the review loop.** The status is derived from the database, never stored. After `max_rodadas`
returns (default 3) `request_review` is refused until the owner runs `ponte liberar-rodada <phase>`.

```mermaid
stateDiagram-v2
    [*] --> OPEN: plan sync registers the phase
    OPEN --> IN_PROGRESS: start_phase
    IN_PROGRESS --> ABANDONED: claim expired, no sign of life
    IN_PROGRESS --> IN_REVIEW: request_review
    IN_REVIEW --> CHANGES_REQUESTED: submit_review changes_requested
    CHANGES_REQUESTED --> IN_REVIEW: request_review, next round
    IN_REVIEW --> BLOCKED: submit_review blocked
    IN_REVIEW --> MERGED: owner merges after approved
    OPEN --> DROPPED: ponte abandon
    ABANDONED --> DROPPED: ponte abandon
    CHANGES_REQUESTED --> DROPPED: ponte abandon
    BLOCKED --> DROPPED: ponte abandon
    MERGED --> [*]
    DROPPED --> [*]
```

**One full cycle, with every actor.** The reviewer never merges: only the owner does, in an interactive terminal.

```mermaid
sequenceDiagram
    participant I as Implementer agent
    participant P as ponte (database and git)
    participant R as Reviewer agent
    participant O as Owner

    I->>P: ready_work
    P-->>I: phases whose dependencies are merged
    I->>P: start_phase
    P-->>I: claim, worktree, branch, touches
    Note over I: works inside touches and commits
    I->>P: request_review (summary, tests)
    Note over P: checks clean tree, commits, scope, review_gate
    P-->>R: list_pending shows the review
    R->>P: claim_review (refused for the phase author)
    R->>P: submit_review (approved, changes_requested, blocked)
    P-->>I: inbox holds the verdict
    I->>P: ack
    alt changes_requested
        I->>P: fixes, then request_review again
        Note over P: after max_rodadas returns the owner must run liberar-rodada
    else approved
        O->>P: ponte merge (interactive terminal, y/N, --user-ok if critical)
        P->>P: runs the integrar script and the [merge].depois hook
        P-->>I: phase MERGED, plan table updated
    end
```

Whoever waits for something does not need to poll: `ponte wait --inbox <agent>` or `ponte wait --reviews` blocks until
it happens, and `ponte watch --notify` prints (and notifies) every event.

**Where the state lives.**

```mermaid
flowchart LR
    subgraph docs[Documents in the repository]
        F[plans, fichas and specs with front matter]
    end
    subgraph local[Your machine]
        DB[(state.db in ~/.local/state/ponte)]
        EJ[.ponte/estado.jsonl]
        MJ[.ponte/memoria.jsonl]
    end
    S3[(S3 snapshots)]

    F -- ponte plan sync --> DB
    DB -- ponte state export --> EJ
    EJ -- ponte state import, additive --> DB
    DB -- remember and prime --> MJ
    DB -- ponte sync push, also automatic from the MCP server --> S3
    S3 -- ponte sync pull, server stopped --> DB
    F -- ponte docs check --> W[errors and warnings]
    DB -- merged phases --> W
```

`ponte docs check` reads the documents and the merged phases from the database. It never writes.

#### Side channels around ponte (a convention of one workspace, not a ponte feature)

ponte only knows the database and git. A real workspace often adds two things around it, and they behave differently:

- **File notes (`.handoff/`).** Plain files outside git, written and read by small scripts. The sender writes a file and the
  receiver **pulls** it by running a script that reads the note and moves it to `arquivo/`. Nothing is pushed to a running
  session, so a note stays unread until the receiver runs the script.
- **Sub-agents.** A sub-agent that reviews or implements has no ponte tools, so the main session does `claim_review` and
  `submit_review` for it, after checking the sub-agent's findings against the files.

```mermaid
flowchart LR
    subgraph ponteBox[ponte, authoritative]
        RV[reviews and verdicts]
        MEM[durable memory]
    end
    subgraph notes[.handoff, outside git, pull based]
        PC[para-claude]
        PG[para-gemini]
        Q[perguntas]
        ANS[respostas]
        ARQ[arquivo]
    end
    IMP[Implementer agent] -- request_review --> RV
    RV -- submit_review --> IMP
    IMP -- handoff script --> PC
    IMP -- ask script --> Q
    REV[Reviewer session] -- writes --> ANS
    ANS -- answers script reads --> IMP
    ANS -. consumed .-> ARQ
    SUB[Sub-agent] -- findings --> REV
    REV -- claim_review and submit_review --> RV
```

Use the database (`request_review`, `submit_review`, `remember`) for anything that must be authoritative and visible to
every agent. Use file notes only as a side channel, and assume the receiver has not read them until they are archived.

---

## 2. Installation

**Prerequisites:** `git`, [`uv`](https://docs.astral.sh/uv/) and Python 3.14 (`uv` downloads it if missing). The
target repository must have `origin` configured and the integration branch created and published.

```bash
cd ~/Projects/ponte
uv sync --extra server          # installs the core and the MCP SDK (mcp==2.3.0)
uv run pytest -q                # all tests passing = healthy installation
```

The `bin/ponte-server` launcher is what the MCP clients run. It works from any directory and needs no activated
virtual environment. Check that it is executable:

```bash
ls -l ~/Projects/ponte/bin/ponte-server    # must have the x
```

---

## 3. Registering the phases

### 3.0 The right way: the plan is the source (`ponte plan sync`)

Each plan unit is a `ut-*.md` **ficha** with the metadata in TOML front matter. There is no separate seed nor
"prompt": the ficha IS the unit (what to do, the scope, what to prove) and `ponte` turns it into the queue.

```markdown
+++
id = "pjc-1.4"
title = "Optional days off of the template"
lane = "C"
priority = 1
depends_on = ["pjc-0.6"]
touches = ["backend/calculation/infrastructure/pjc/builder/build_geral.py"]
+++

# Ficha of UT 1.4
... the unit's text ...
```

The plan has a section with the markers `<!-- ponte:fila:inicio -->` and `<!-- ponte:fila:fim -->`. One command
works in both directions:

```bash
ponte plan sync docs/plans/unidades --plan docs/plans/meu-plano.md --base-branch refactor/minha-integracao
ponte plan show docs/plans/unidades        # only prints the state table
```

- **ficha -> queue:** each ficha becomes (or updates) a phase with dependencies, scope and the instruction
  "execute ficha X". Editing the ficha and running `sync` changes the queue; the phases' state is never touched.
- **state -> plan:** the table between the markers shows each unit as ✅ merged, 🔄 in progress, 👀 in review,
  🔁 being fixed, ⏳ queued or 🔒 waits for <dependencies> (columns: State, UT, Title, Lane, Depends on, Ficha).
  A pending unit with its dependencies ready is already in the agent's queue.

Front matter fields: `id` and `title` (required), `lane`, `priority` (1 first), `depends_on`, `touches` (file
patterns the phase may change), `branch`, `critica`, `plano` (path of the plan file), `absorbs`, plus the
document fields of the [Docs check](#docs-check-ponte-docs-check) (`kind`, `status`, `owner`, `area`,
`created_at`, `updated_at`, `plan`). The keys are canonical in English; the old spellings (`titulo`,
`depende_de`, `absorve`, `toca`, `raia`, `prioridade`, `dono`) are still read as aliases, with the same
behavior. Writing a field in both spellings is an error.

**Specs (`--specs DIR`, or discovered automatically in `docs/specs/<area>/` next to `docs/plans`):** `SPEC-*.md`
with the same front matter. A spec overrides the ficha with the same `id` and, with `absorbs = ["pjc-1.6"]`,
covers other units: the absorbed ones leave the queue and the table (the owner shows up as `1.5 (+1.6)`), and
whoever depended on them now depends on the owner. Two specs that absorb each other are an error.

```bash
ponte plan sync docs/plans/unidades --specs docs/specs/pjc --specs docs/specs/ocr --plan docs/plans/meu-plano.md --base-branch staging
```

`--specs` is repeatable and the `id` prefix defines the plan (`pjc-1.4`, `ocr-2.1`): the table shows the id
without the prefix.

**Cleanup:** `ponte plan sync ... --prune` deletes from the database the phases that left the plan (absorbed,
discarded) in the plans the fichas cover. It never deletes a merged phase, one with a review or a claimed one.

**Index of all the specs:** `ponte plan index docs/specs --out docs/specs/INDEX.md` scans
`docs/specs/<area>/SPEC-*.md` and lists area, title, the spec's `| **Estado** |` row and the phase's state in
ponte. It is generated: do not edit it by hand.

**Checking the fichas and specs:** `ponte specs check [DIR] [--specs DIR ...] [--json]` validates the units
before they reach the queue (`DIR` defaults to the current directory; without `--specs` it uses the specs folders
next to the plan, as `plan sync` does). Generic rules, always on: front matter fields and types (`id` and
`title` required, an unknown field is an error), a repeated `id`, `depends_on` or `absorbs` naming an id that does
not exist, a dependency cycle, a unit that absorbs itself or two that absorb each other. It only **warns** when two
units of the same lane, with no dependency between them (direct or transitive), have overlapping `touches`; units
already merged in ponte's state are left out of that warning. A spec with the same `id` as a ficha replaces it (as
in `plan sync`); repeating an `id` within the same kind is an error. Exit code 1 if there is an error, 0 if there
are only warnings or nothing; `--json` prints the same data.

Rules that belong to one project live in the `specs` table of `.ponte/config.toml` (without it only the generic
rules run):

```toml
[[specs.proibir_padroes]]
padrao = "TODO"                 # regex that must not appear in the text of any unit
motivo = "close before merging"

[specs]
exigir_caminhos_existentes = '`(src/[\w./-]+)`'   # regex with one group: the cited path
```

A cited path must exist in the repo root or match a glob of the unit's own `touches`. Messages quote the key
spelling the author wrote.

### 3.1 Old alternative: JSON seed

The phases come from a JSON. The file is an object `{"fases": [...]}`; there is an example with 2 fictitious
phases in `examples/seed-exemplo.json`.

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos seed meu-seed.json
```

The seed is **idempotent** (it can run again; the phases' state is not lost) and **verifies in git** the phases
that carry `merged_sha`: if the SHA is not an ancestor of the integration branch, the seed refuses. Check it:

```bash
uv run python -m ponte --repo ~/Projects/extrator-calculos status
# "mescladas": "1/2"  → the phases with merged_sha are already in the integration branch
```

Format of a phase in the JSON (optional fields may be missing):

```json
{"id": "pjc-0.4", "plan": "pjc", "phase": "0.4", "slug": "comparador", "title": "UT 0.4: comparador",
 "instructions": "Follow docs/plans/prompts/ut-0-4.md ...",
 "base_branch": "refactor/pjc-compilador",
 "branch": "feat/pjc-0-4", "plan_path": "docs/plans/....md",
 "priority": 1, "critical": false, "lane": "A",
 "touches": ["backend/scripts/pjecalc_local/comparador.py"],
 "blocked_by": ["pjc-0.2"], "merged_sha": "<already merged sha>"}
```

- default `branch`: `feat/<plan>-<phase>` with dots turned into hyphens (`pjc` + `0.4` → `feat/pjc-0-4`).
- `touches`: file patterns (shell style) the phase may change. Empty = no restriction and no file-contention
  detection.
- `blocked_by`: ids of the phases that must be `MERGED` first. Cycles are refused.
- `priority`: 1 first, 3 last.

---

## 4. Registering the server in the clients

### 4.0 The short way: `ponte connect`

Put the `ponte` command on the PATH once:

```bash
ln -s ~/Projects/ponte/bin/ponte ~/.local/bin/ponte
```

Then, from inside the target repository:

```bash
cd ~/Projects/extrator-calculos
ponte connect --dry-run      # shows what it would do, without running
ponte connect                # registers in every installed client (claude, agy, gemini, codex)
ponte doctor --sondar        # checks everything, including starting the server and listing the tools
```

`connect` detects which clients exist on the machine, uses each one's default agent id (`claude-1`, `gemini-1`
for `agy` and `gemini`, `codex-1`) and the git repository of the current directory. It is idempotent: in Claude
Code and Codex it compares with the existing registration and does not redo what is already identical (use
`--force` to redo it). If a client fails, it says which one and whether the old registration was removed.
Options: `--client claude --client agy`, `--agent <id>` (only with one client), `--repo <path>`. `ponte
disconnect` undoes it.

`doctor` shows, line by line, what is up (launcher, `uv`, repository with `origin`, database with phases,
registration in each client) and, for each failure, the command that fixes it. A **disabled** registration
(untrusted folders in Gemini CLI) shows up too.

The manual steps below still hold if you prefer to register by hand.

Each agent gets **its own** registration, with a **different `PONTE_AGENT`**. The id is how ponte knows who
claimed the phase and who can review it.

### 4.1 Claude Code (reviewer)

`local` scope (default): holds only for you in this project and does **not** go into the repository.

```bash
cd ~/Projects/extrator-calculos
claude mcp add ponte \
  -e PONTE_REPO=/home/raldney/Projects/extrator-calculos \
  -e PONTE_AGENT=claude-1 \
  -- /home/raldney/Projects/ponte/bin/ponte-server
claude mcp list                 # ponte must show up connected
```

Inside a Claude Code session, `/mcp` shows the server and the tools (`mcp__ponte__ready_work` etc.). Do not use
`-s project`: it would write your machine's paths into a versioned `.mcp.json`.

### 4.2 Gemini CLI (implementer)

```bash
gemini mcp add ponte /home/raldney/Projects/ponte/bin/ponte-server \
  -s user \
  -e PONTE_REPO=/home/raldney/Projects/extrator-calculos \
  -e PONTE_AGENT=gemini-1
gemini mcp list                 # ponte must show up
```

`-s user` writes to `~/.gemini/settings.json` (Gemini's default, `project`, writes to the current folder). Two
useful options of `gemini mcp add`: `--timeout <ms>` if the first call is slow (`uv` may be syncing
dependencies), and `--trust` so Gemini does not ask for confirmation on every tool (only use it if you want full
autonomy: all the guards still apply, but the human confirmation is gone).

### 4.3 Codex or another MCP client

Any stdio MCP client works: command `/home/raldney/Projects/ponte/bin/ponte-server`, with no arguments, with the
`PONTE_REPO` and `PONTE_AGENT` variables in the environment (and its own `PONTE_AGENT`, for example `codex-1`).

### 4.4 Environment variables

| Variable | What for |
|---|---|
| `PONTE_REPO` | target repository. **Required.** |
| `PONTE_AGENT` | agent id (`gemini-1`, `claude-1`…). **Required.** |
| `PONTE_DB` | database path. Default `~/.local/state/ponte/<repo>/state.db`. |
| `PONTE_ADMIN` | `1` also exposes `upsert_phase`, only for whoever registers phases. Do not enable it for Gemini. |
| `PONTE_CLIENT` | Client name (optional), shown in `agents`: `gemini-cli`, `claude-code`. |
| `PONTE_BATIMENTO_S` | Seconds between presence heartbeats (default 20). |

`PONTE_AGENT=claude-1` names a **family**: every session started with it gets the lowest free number of that family
(`claude-1`, `claude-2`, `claude-3`...), so simultaneous sessions stay distinguishable in phase claims, reviews and
`agents`. Restarting a session reuses its number if the previous one is already dead. Limitation: if the old session
is still alive when the new one starts, the new one takes the next number and does not see the old session's phase
reservation (`PHASE_RESERVED_BY_OTHER_AGENT`) until that session expires. A name with no numeric suffix (`doctor`,
`ci`) is used exactly as it is.

### 4.5 Per-repository configuration (.ponte/config.toml)

What varies from project to project lives in `<repo>/.ponte/config.toml` (the target repository, the same as
`--repo`/`PONTE_REPO`, where ponte already keeps `memoria.jsonl` and `estado.jsonl`). Missing file = defaults. An
unknown key or an invalid value is an error naming the key and the file; ponte never ignores it silently.

| Key | Default | Effect |
|---|---|---|
| `criticos` | `[]` | List of paths; touching one of them makes the review critical (the merge requires `--user-ok`). An item ending in `/` is a **directory prefix** (`"db/migrations/"` matches everything under it); without a trailing `/` it is an **exact file** (`"Dockerfile"` does not match `Dockerfile.dev` nor `sub/Dockerfile`). An empty item is an error. |
| `branches_protegidas` | `["main", "master"]` | Branches `request_review` refuses to ask a review from. |
| `integrar` | absent | Integration script, used by `ponte merge`. Path relative to the repo, without `..` and resolving (symlinks included) inside the repo; absolute or `..` is an error. The command-line `--script` stays free. |
| `fichas_glob` | `"ut-*.md"` | Pattern of the ficha files read by `ponte plan`. |
| `specs_glob` | `"SPEC-*.md"` | Pattern of the spec files. |
| `comum` | `"_comum.md"` | File with the common execution rules, relative to the fichas directory (no `..`); each phase's instruction points to it. |
| `branch_padrao` | `"feat/[a-z0-9]+-(?P<fase>.+)"` | Regex of the phase branch; the `fase` group becomes the suffix passed to the script. |
| `limite_agentes` | `3` | Phases in progress at the same time (integer >= 1). |
| `max_rodadas` | `3` | Returns per phase before calling the owner (integer >= 1). |
| `touches_vazio` | `"recusar"` | What to do when the phase declares no `touches` (`toca` in the ficha) and the review has changed files. `"recusar"` (default, safe): `request_review` is refused, because without a scope any change would pass. `"livre"`: the old behavior, no scope check. Any other value is an error. **Behavior change (default):** before, an empty `touches` allowed everything. |
| `review_gate` | absent | Quality gate of `request_review` (table, see below). Absent = ponte runs nothing. |
| `merge` | `{}` | Native `ponte merge` (table, see §6.3). |
| `sync` | absent | Native backup/sync of the state database (table, see [Sync](#sync-the-state-database-across-machines)). Absent = off. |
| `docs` | `{}` | Table with the globs of `ponte docs check` (all optional): `plans_glob`, `units_glob`, `specs_glob`, `decisions_glob`, `runbooks_glob` (a string or a list, from the repo root) and `path_roots`. See [Docs check](#docs-check-ponte-docs-check). |
| `specs` | `{}` | Table with the project rules of `ponte specs check`: `proibir_padroes` (list of `padrao` + `motivo`) and `exigir_caminhos_existentes` (regex with one group). See section 3.0. |

```toml
# ~/Projects/meu-repo/.ponte/config.toml
criticos = ["db/migrations/", ".github/workflows/", "Dockerfile"]
branches_protegidas = ["main", "master", "develop"]
integrar = "tools/integrar.sh"
fichas_glob = "ficha-*.md"
branch_padrao = "feat/[a-z0-9]+-(?P<fase>.+)"
limite_agentes = 2
max_rodadas = 4
touches_vazio = "recusar"
```

**`[review_gate]`: quality gate before the review.** `request_review` runs each command of `comandos` over the
`.py` files (`extensoes`, default `[".py"]`) the phase changed against its base (`git diff base...HEAD`), existing
and under `cwd` (relative to the worktree; default `.`). `{arquivos}` is replaced by those paths, relative to `cwd`,
as separate arguments (no shell). If any command fails (or does not exist, or exceeds `timeout_s`, default 300),
the request is refused with `REVIEW_GATE_FAILED`, listing each failed command and the last lines of its output;
nothing is stored. With no changed matching file nothing runs. Without the table, ponte runs nothing (it is generic).
Example for a Python backend living in `backend/`:

```toml
[review_gate]
comandos = ["ruff check {arquivos}", "ruff format --check {arquivos}"]
cwd = "backend"
```

**One open review per phase.** A phase never has more than 1 open review (`PENDING` or `CLAIMED`): the database has
a unique partial index on it. A new `request_review` while the previous one is only `PENDING` replaces it in place;
while a reviewer is working on it (live claim) the new request is refused with `REVIEW_IN_PROGRESS` (the reviewer's
work is not discarded). `approved` and `changes_requested` close the review. Asking again also acknowledges the
author's earlier verdicts of that phase (they leave the `inbox`), because the earlier `changes_requested` used to
stay unread beside the next review. Legacy data with duplicates: `ponte doctor` reports the phase (`open reviews`)
and `ponte doctor --reparar` marks the older ones `SUPERSEDED` (status and verdict `superseded`; nothing is deleted).

Expected layout of `ponte plan`: the fichas directory (`fichas_glob`) also holds the `comum` file; the specs
(`specs_glob`) come from `--specs DIR` (repeatable) or, without the flag, are discovered by convention in
`<parent of the parent of the fichas>/specs/<area>/` (e.g. fichas in `docs/plans/unidades` ->
`docs/specs/<area>/`). Outside that layout, pass `--specs` explicitly. The automatic discovery still assumes that
folder convention.

Contract of the `integrar` script (also accepted in `ponte merge --script`): it runs with the repo directory as
cwd and receives three positional arguments: `$1` the phase suffix (the `fase` group of `branch_padrao`), `$2` the
approved review id and `$3` the merge message. An exit code other than 0 makes `ponte merge` fail. Without
`integrar` and without `--script`, `ponte merge` is the native merge (§6.3).

---

## 5. Smoke test

1. **Database and phases (CLI):** `uv run python -m ponte --repo ~/Projects/extrator-calculos status` shows the
   phases.
2. **Server (no client):** the launcher starts and waits on stdin (Ctrl+C exits):
   `PONTE_REPO=~/Projects/extrator-calculos PONTE_AGENT=teste ~/Projects/ponte/bin/ponte-server`
3. **Client:** ask the agent "use ponte's `ready_work` tool". Today it should return:
   `iniciar pjc-0.4`, `iniciar pjc-1.1`, `iniciar pjc-1.2` (one per lane), and the others under `aguardando` with
   the reason.
4. **Guard:** ask for `request_review` while on the integration branch. It should return a readable error:
   *"is a protected or integration branch"*. If it returns just "Error executing tool", something is wrong (see
   §9).

---

## 6. A phase, step by step, end to end

Example with phase `pjc-0.4`.

### 6.1 Implementer (Gemini)

1. **`ready_work`** → receives the queue. Picks `pjc-0.4`.
2. **`start_phase(phase_id="pjc-0.4")`** → ponte claims the phase, creates the worktree
   `<repo>/.claude/worktrees/feat-pjc-0-4` from the integration branch and returns:
   `branch`, `worktree`, `touches` (the scope), `instructions` (the unit's prompt) and `env`
   (`S3_PREFIXO_CHAVES=dev-gemini-1`, so the work does not touch the production S3).
   If the worktree already exists (created by hand), it is reused. If git fails (nonexistent base, for example),
   the claim is **returned** and the phase goes back to its previous state. If only `git fetch` fails, the phase
   goes on, but the return carries an `aviso`: the branch was created from the local ref, which may be behind the
   remote.
3. **Works inside the worktree**, only on the `touches` files, and **commits** (nothing may stay uncommitted).
4. **`request_review(summary, tests, cwd=<worktree>)`** → `summary` summarizes what changed; `tests` carries the
   commands run and the result (e.g. `make check: ok`). ponte refuses if: `summary` or `tests` is missing, there
   are uncommitted files, there is no new commit over the base, the branch is protected or an integration
   branch, or there is a file outside `touches`. Asking again while the review is `PENDING` **replaces** the
   request (same round). If a reviewer has already claimed the review, the new request is **refused** ("is being
   reviewed by …") until the verdict arrives or the reviewer's claim (2 h) expires.
5. **`inbox`** (every so often) → when the verdict arrives, read it. **`ack(review_id)`** confirms. Reading the
   `inbox` does not delete the message; only `ack` does.
   - `changes_requested` → comes with `findings` (file, line, problem, expected). The phase shows up as **P1** in
     `ready_work`. Fix, commit and call `request_review` again.
   - `blocked` → comes with the reason in `notes`. Once the block is resolved, call `request_review` again.
   - `merged` → end of the phase.

### 6.2 Reviewer (Claude)

1. **`list_pending`** → reviews waiting, with summary, files and stat (never the whole diff; use `git diff`).
2. **`claim_review(review_id)`** → claims atomically. Refused if the reviewer is the author.
3. Reviews the branch (`git diff <base>...<branch>`, tests, scope). The claim lasts 2 h; after that
   `submit_review` is refused ("the claim … expired") and it must be claimed again.
4. **`submit_review(review_id, verdict, notes, findings)`**:
   - `changes_requested` requires non-empty `findings`, each with `file`, `line`, `problem`, `expected`;
   - `blocked` requires `notes`;
   - `merged` **is only accepted if the phase's head is already in the integration branch** (ponte checks it in
     git).

   Storing the verdict is atomic: it only happens if the review is still exactly as it was validated (same
   reviewer, claim still valid, same `head_sha`). If it changed midway, nothing is stored ("review … changed since
   it was validated") and the reviewer re-reads with `list_pending` and claims it again.

### 6.3 Owner (you): the merge

ponte **never** merges. After the reviewer approves, you merge into the integration branch and only then does the
reviewer record `merged`:

```bash
cd ~/Projects/extrator-calculos
git checkout refactor/pjc-compilador && git pull
git merge --no-ff feat/pjc-0-4 -m "merge: UT 0.4 ..."
git push origin refactor/pjc-compilador
```

Then the reviewer calls `submit_review(..., verdict="merged")`. ponte runs `git fetch` and checks that the
phase's head is an ancestor of `origin/refactor/pjc-compilador`. If it is not, it refuses, and the phase does not
unblock the following ones. If the `fetch` fails, ponte **also refuses** (it does not confirm a merge against a
local ref that may be stale). Without network, and only if the local ref is trustworthy, the CLI accepts
`submit ... --sem-fetch`.

#### Merging with `ponte merge <phase>` (native)

With neither `integrar` nor `--script`, `ponte merge <phase>` does the whole merge itself, after the owner's
confirmation (below): (1) the phase branch's HEAD must equal the approved review's `head_sha`, else
`MERGE_HEAD_DIVERGED`; (2) each `[merge].checks` command runs in the phase's worktree (under `cwd`; empty = nothing;
failure = `MERGE_CHECK_FAILED` with the output); (3) in the integration checkout (`[merge].worktree`, or the repo's
own checkout) which must be clean and on **the phase's `base_branch` from the database** (`MERGE_WRONG_BASE`
otherwise), ponte fetches and fast-forwards the base, runs `git merge --no-ff` of the approved sha (conflict:
aborted, `MERGE_CONFLICT`) and pushes with 3 attempts (`MERGE_PUSH_FAILED`); (4) git must confirm the sha is an
ancestor of `origin/<base>`, then the phase is MERGED; (5) each `[merge].depois` command runs in the integration
checkout with `PONTE_FASE`, `PONTE_BRANCH`, `PONTE_BASE_BRANCH` and `PONTE_REVIEW` in the environment. The branch
need not match `branch_padrao`.

```toml
[merge]
worktree = "../integracao"          # checkout of the base (staging, say); relative to the repo
checks = ["make check"]             # run in the phase's worktree
cwd = "backend"                     # optional, relative to the worktree
depois = ["./tools/notificar.sh"]   # optional hooks

[merge.worktrees]                   # optional: one checkout per base; wins over `worktree` and the repo
staging = "."
"refactor/pjc-compilador" = ".claude/worktrees/integ-pjc"
```

`integrar`/`--script` is now **legacy**: if set, ponte keeps the old behavior (the script does the whole merge,
receiving `$1` suffix, `$2` review, `$3` message, plus `PONTE_FASE`, `PONTE_BRANCH`, `PONTE_BASE_BRANCH`).

#### Owner's confirmation

**Agents do not merge; the owner commands it.** `ponte merge <phase>` refuses unless stdin and stdout are an
interactive terminal and the person answers `y` to the prompt. Without a terminal it fails with `MERGE_NEEDS_OWNER`: run
the command yourself in your own terminal. This applies to every phase; a critical one additionally requires
`--user-ok`.

Contract with the integration script (`integrar` or `--script`): after the confirmation, `ponte merge` runs it with
the environment variable `PONTE_MERGE_CONFIRMADO=<phase_id>:<review_id>` (for example `pjc-3.5:60`), besides the
usual arguments. The script should refuse to run without a value consistent with its own arguments. It also records
a `merge_confirmed` event (shown by `ponte watch` as `<system user> owner confirmed merge of <phase>`).

This is an obstacle against naive automation, **not a security boundary**: every agent runs as the same system user
and can set the variable by hand (see §10 and SECURITY.md).

### 6.4 Critical phase

If the phase touches `backend/migrations/`, `.github/workflows/`, `Dockerfile` or `backend/server.py` (or has
`critical: true`), `merged` requires your go-ahead. This parameter does not exist in MCP; the go-ahead comes from
the CLI, which requires an **interactive terminal** (stdin and stdout) and that you answer **y** to
confirm:

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos claim <review_id> --agent claude-1
uv run python -m ponte --repo ~/Projects/extrator-calculos submit <review_id> --agent claude-1 \
  --verdict merged --user-ok
# Authorize the critical merge of review 7 (phase pjc-1.4)? [y/N]: y
```

This stops an agent that calls the CLI from a shell with no terminal, but it is **not a security boundary**: see
§10.

### 6.5 What unblocks afterwards

When `pjc-0.4` becomes `MERGED`, the phases that depended only on it start showing up in `ready_work`. Its lane
also becomes free for the next phase of the same lane.

---

## 7. Day-to-day operation

```bash
cd ~/Projects/ponte && R=~/Projects/extrator-calculos
uv run python -m ponte --repo $R status          # all the phases and their status
uv run python -m ponte --repo $R pending         # reviews waiting for a reviewer
uv run python -m ponte --repo $R export --out grafo.jsonl                       # human reading (never read back)
```

### Presence and notifications

Each MCP server registers an agent **session** on startup, beats every 20 s (and every tool call also counts as a
sign of life) and unregisters on exit. If the process dies without saying goodbye, the session is considered
**lost**: the pid died or 90 s passed without a signal.

```bash
uv run python -m ponte --repo $R agents                  # who is connected right now
uv run python -m ponte --repo $R watch                   # follows events in real time (Ctrl+C exits)
uv run python -m ponte --repo $R watch --notify          # same, with a desktop notification (notify-send)
```

`watch` shows connections, disconnections, lost sessions, phase started, review requested, claimed and decided,
one line per event, in the form `HH:MM:SS  <agent> <verb> ...` (`connected`, `disconnected`, `lost session`,
`started <phase>`, `requested review of <phase>`, `claimed review of <phase>`, `decided <phase>: <verdict>`).
Without `--desde`, only what happens from now on. Leave it running in a separate terminal (or start it in your
graphical environment's session) to be told when Gemini connects, delivers or decides.

### Waking whoever waits (`ponte wait`)

MCP is *pull*: whoever wants to know, asks. So the **reviewer** does not have to keep polling, there is `wait`,
which **blocks until there is something to wait for and then ends**. Running in the background, whoever launched
it is reactivated when it ends (this is how Claude Code is woken up):

```bash
uv run python -m ponte --repo $R wait --reviews                  # until a pending review arrives
uv run python -m ponte --repo $R wait --inbox gemini-1           # until a verdict arrives for gemini-1
uv run python -m ponte --repo $R wait --reviews --timeout 1800   # with a limit (exit 2 if nothing arrives)
uv run python -m ponte --repo $R wait --ready gemini-1               # until new work appears in the agent's queue
```

It prints what it found (JSON) and exits 0; with `--timeout`, it exits 2 if nothing arrives. Read-only: it does
not claim a review, nor renew anyone's claim. The agent can also use `wait --inbox <itself>` instead of calling
`inbox` at intervals.

In MCP, the **`agents`** tool returns the same list (useful for Claude to know whether Gemini is up before
waiting for a delivery). Important: MCP **cannot reliably push a notification into** Claude Code or Gemini; the
active notification is `watch`'s, in your terminal and on your desktop.

**Adding or changing phases:** edit the JSON and run `seed` again (idempotent; it does not touch state). Or, with
`PONTE_ADMIN=1`, use the `upsert_phase` tool.

**An agent vanished in the middle of a phase:** the claim (30 min) is renewed on every tool call **and on every
heartbeat of its MCP server** (every 20 s); so whoever spends hours implementing without calling `ponte` is still
the phase's owner. When the session drops the heartbeats stop, and 30 minutes later the phase becomes
`ABANDONED` and reappears in another agent's `ready_work` as `assumir`. The existing worktree and branch are
reused.

**A phase does not show up in `ready_work`:** look at the `aguardando` field, which carries the reason
(`waits for pjc-1.1`, `same lane B as pjc-1.1`, `no slot`, `files contested with …`).

**A phase leaves the plan for good:** `ponte abandon <fase> --reason "<text>"` marks it `DROPPED` (no review, no
merge). It is allowed from `OPEN`, `ABANDONED` (expired claim), `CHANGES_REQUESTED` and `BLOCKED`. It is refused
while someone works on it (`IN_PROGRESS`, `IN_REVIEW`, `APPROVED`: wait for the decision and the return) and while a
live phase still depends on it (remove that dependency from the plan first). A dropped phase leaves `ready_work`,
does not hold its lane or its files and cannot be started; `plan sync` does not bring it back, and `plan sync
--prune` does not delete it. It is not counted in the `mescladas` total of `status`.

**Starting over from scratch:** delete the directory `~/.local/state/ponte/<name>-<hash>/` of the repository and
run `seed`. git branches and worktrees are not touched; remove them by hand (`git worktree remove`,
`git branch -D`).

---

## 8. Reference

### MCP tools

| Tool | Who uses it | What it does |
|---|---|---|
| `ready_work` | implementer | Queue: P1 fix what came back; P2 start an unblocked phase (one per lane, only the free slots of the 3-agent limit). `aguardando` carries the rest, with the reason |
| `start_phase(phase_id)` | implementer | Claims the phase and creates the worktree from its base |
| `request_review(summary, tests, cwd?)` | implementer | Opens or replaces the review of the phase of the `cwd` branch |
| `inbox` / `ack(review_id)` | implementer | Verdicts not yet acknowledged / acknowledges the reading |
| `list_pending` | reviewer | Reviews waiting for a reviewer |
| `agents` | everyone | Agents connected right now, with client, connection time and last signal |
| `claim_review(review_id)` | reviewer | Claims atomically (never the author; the reviewer's claim lasts 2 h) |
| `submit_review(review_id, verdict, notes?, findings?)` | reviewer | `approved` \| `merged` \| `changes_requested` \| `blocked` |
| `status` | everyone | Phases, status and agents |
| `upsert_phase(...)` | admin (`PONTE_ADMIN=1`) | Registers or updates a phase and its dependencies; does not touch state |

### MCP contract (what the client sees beyond the tool names)

Everything below only adds: tool names and return fields are the same as ever.

- **Annotations** (hints to the client): `status`, `agents`, `list_pending`, `whoami` and `wait_for` are
  read-only. `ready_work`, `inbox` and `prime` are not: they renew the agent's claim or sync the memory
  (idempotent, non-destructive). `ack` and `remember` are idempotent; `claim_review` and `request_review` create
  new state on every call; `start_phase` and `submit_review` also talk to the git remote (`fetch`,
  `openWorldHint`); `upsert_phase` overwrites the phase (`destructiveHint`).
- **Closed values in the JSON Schema**: `verdict` (`approved`, `blocked`, `changes_requested`, `merged`), `what`
  of `wait_for` (`fila`, `inbox`, `reviews`) and the findings' `severity` (`BLOQUEANTE`, `IMPORTANTE`, `MENOR`).
  They enter as `enum` in the schema, without `Literal`: an invalid value still reaches the core and gets the
  same message as ever.
- **Errors with a stable code**: a refused tool returns `isError` and the text `[CODE] message` (SDK 2.3.0
  prepends `Error executing tool <name>: ` and does not let a structured field be attached to the error, so the
  code travels in the text). In Python, `ErroPonte.codigo` (default `PONTE_ERROR`).
- **Read-only prompt and resources**: prompt `prime`; resources `ponte://status`, `ponte://queue` (the queue
  without renewing or claiming) and `ponte://phase/{phase_id}` (the phase card). The equivalent tools remain.
- **outputSchema**: `ack`, `claim_review`, `remember`, `inbox`, `agents`, `list_pending`, `wait_for` and `status`
  publish a schema with the keys; the others (variable shape) keep an open object. The returned dict is the same.

| Code | When |
|---|---|
| `PHASE_NOT_FOUND` | the phase is not registered |
| `PHASE_STATUS_INVALID` | `start_phase` on a phase that is not OPEN/ABANDONED |
| `PHASE_BLOCKED` | open dependency or lane/file conflict |
| `AGENT_LIMIT` | there are already `limite_agentes` agents in parallel |
| `PHASE_RESERVED_BY_OTHER_AGENT` | `request_review` on a phase claimed by another agent |
| `BRANCH_WITHOUT_PHASE` / `BRANCH_PROTECTED` | the `cwd` branch is not a phase's / is protected or an integration branch |
| `REVIEW_DATA_REQUIRED` | empty `summary` or `tests` |
| `TOUCHES_EMPTY` / `SCOPE_VIOLATION` | phase without `touches` / files outside `touches` |
| `RETURN_LIMIT_REACHED` / `REVIEW_IN_PROGRESS` | return limit reached / review already being reviewed |
| `REVIEW_NOT_FOUND` / `REVIEW_UNAVAILABLE` | review does not exist / already claimed or decided |
| `REVIEWER_IS_AUTHOR` | the reviewer is the phase's author |
| `REVIEW_NOT_CLAIMED` / `CLAIM_EXPIRED` / `REVIEW_CHANGED` | `submit_review` without claiming / claim expired / changed since validation |
| `VERDICT_INVALID` | `verdict` outside the set |
| `FINDINGS_REQUIRED` / `FINDING_INCOMPLETE` / `SEVERITY_INVALID` | findings missing, missing a required field or with an invalid severity |
| `APPROVED_WITH_SEVERE_FINDING` / `BLOCKED_WITHOUT_NOTES` | `approved` with a severe finding / `blocked` without `notes` |
| `CRITICAL_PHASE_WITHOUT_USER_OK` | critical-phase merge without the owner's go-ahead |
| `MERGE_NEEDS_OWNER` | `ponte merge` without an interactive terminal (only the owner merges) |
| `MERGE_NOT_VERIFIED` | the head is not in the base or the fetch failed |
| `NO_VERDICT_TO_ACK` | `ack` without a verdict |
| `PHASE_CYCLE` | circular dependency in `upsert_phase` |
| `DROP_REASON_REQUIRED` | `abandon` without a reason (empty or only spaces) |
| `PHASE_ALREADY_MERGED` | `abandon` on a merged phase |
| `PHASE_ALREADY_DROPPED` | `abandon` on a phase that is already DROPPED |
| `PHASE_DROPPED` | `request_review` on a phase that was dropped from the plan |
| `PHASE_IN_USE` | `abandon` while the phase is IN_PROGRESS, IN_REVIEW or APPROVED |
| `PHASE_HAS_DEPENDENTS` | `abandon` on a phase that a live (not merged, not dropped) phase depends on |
| `CONFIG_INVALID` | invalid `.ponte/config.toml` |
| `ENVIRONMENT_NOT_CONFIGURED` | `PONTE_REPO`/`PONTE_AGENT` missing |
| `PARAMETER_INVALID` | `what` of `wait_for` outside the set |
| `PONTE_ERROR` | any other refusal (no specific code) |

### CLI

`uv run python -m ponte [--repo R] [--db D] <command>` (or `PONTE_REPO` / `PONTE_DB`):
`connect [--client C] [--agent ID] [--dry-run] [--force]`, `disconnect`, `doctor [--sondar]`,
`specs check [DIR] [--specs DIR ...] [--json]`, `docs check [PATH ...] [--strict] [--json]`, `sync status|push|pull [--forcar]`,
`status`, `pending`, `agents`, `abandon <fase> --reason TEXTO`, `watch [--notify] [--desde N] [--intervalo S]`, `wait [--reviews] [--inbox A] [--ready A] [--timeout S]`, `seed <json> [--sem-fetch]`, `export [--out file]`, `claim <review> --agent A`,
`submit <review> --agent A --verdict V [--notes N] [--findings JSON] [--user-ok] [--sem-fetch]`.

### Guards

| Guard | Where |
|---|---|
| Two phases in the same lane, or with overlapping `touches`, do not run together; at most 3 agents at a time | `ready_work`, `start_phase` |
| Dirty tree, 0 commits over the base, protected/integration branch, file outside `touches`, phase claimed by another agent, review already in progress with a reviewer | `request_review` |
| `merged` only if the phase's head is already an ancestor of `origin/<the phase's base_branch>`, with a successful `fetch` (fail closed) | `submit_review`, `mark_merged`, `seed` |
| The verdict is only stored if the review did not change (reviewer, claim, `head_sha`); the reviewer's claim also holds at submission | `submit_review` |
| A failure creating the worktree returns the phase's claim | `start_phase` |
| A critical path requires `user_ok`, only through the CLI, with an interactive terminal and a typed confirmation | `submit_review`, CLI |
| The reviewer cannot be the author | `claim_review` |
| The reviewer's message only goes away after `ack` | `inbox` / `ack` |

Protected branches: `main`, `master`, `staging` and any registered `base_branch`.

### Layout

```
ponte/core.py     rules and state (no MCP SDK): phases, edges, reviews, guards, seed, export
ponte/server.py   MCP server (stdio), a thin shell over the core
ponte/cli.py      CLI
ponte/sync.py     snapshot, `dir:`/`s3://` destinations and the single-writer guards of `[sync]`
bin/ponte-server  launcher used by the MCP clients
examples/         example seed (2 fictitious phases)
tests/            real git, the CLI and the server over stdio with an MCP client
```

---

## 9. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `set PONTE_REPO and PONTE_AGENT in the MCP client configuration` | The client's registration did not pass the variables. Redo the `mcp add` with both `-e`. |
| `request_review` says the branch does not belong to any registered phase | Without the phase's `cwd`, it uses the server's directory (where the client was opened). Pass `cwd=<the phase's worktree>`. |
| The client shows only *"Error executing tool …"*, without the message | It should not happen: the server converts refusals into `ToolError`. If it does, it is a bug; run the equivalent CLI command to see the real error. |
| `ModuleNotFoundError: mcp` | The server was started without the extra. Use `bin/ponte-server` (it already uses `--extra server`) or `uv sync --extra server`. |
| Client does not connect / timeout on the first call | `uv` may be syncing dependencies. Run `uv sync --extra server` once beforehand; in Gemini, `--timeout 30000`. |
| `base 'X' does not exist (nor origin/X) in this repository` | The integration branch does not exist or was not published. `git push -u origin X` and run again. |
| `0 commits in origin/X..HEAD: nothing to review` | Nothing committed on the phase branch. |
| `there are uncommitted files` | Commit on the phase branch before the review. |
| `files outside the phase's scope (touches)` | The phase touched a file it did not declare. Revert the file, or adjust `touches` in the seed and run `seed`. |
| `… is not an ancestor of origin/X: the merge was not verified` | The branch was not merged into the integration branch yet (or the push was not done). Merge, push and record `merged` again. |
| `could not update origin/X (…)` | `git fetch` failed (network, credential, remote). Fix it and try again. Only use `--sem-fetch` if the local ref is trustworthy. |
| `review N changed since it was validated` | Between the git check and the write, the review was swapped (new request, another reviewer or expired claim). Nothing was stored: `list_pending`, `claim_review` and decide again. |
| `review N is being reviewed by X` | A reviewer has the review. Wait for the verdict (or for their claim to expire, 2 h) before asking again. |
| `the claim on review N expired` | 2 h passed since `claim_review`. Claim it again. |
| `the user go-ahead requires an interactive terminal` | `--user-ok` must be run by you in a terminal, not by an agent. |
| `lane B occupied by pjc-1.1` | Another phase of the same lane is in progress. Wait for it to be merged. |
| `critical phase: the merge requires user_ok=true` | Use the CLI with `--user-ok` (§6.4). |
| `phase 'X' is reserved for gemini-1, not for …` | Two agents with different ids on the same phase. Use the same `PONTE_AGENT` as whoever started it. |

- **`plan sync` without `--base-branch` goes back to verifying the merge against `origin/main`.** With an
  integration branch (e.g. `refactor/pjc-compilador`), always repeat `--base-branch` and `--plan`; otherwise
  `submit merged` fails with "is not an ancestor of origin/main".
- **`submit merged` and `merge` of a critical phase ask for an interactive terminal** (`--user-ok`). An agent
  cannot; run it yourself with `! ponte --repo <repo> submit <review> --agent claude-1 --verdict merged --user-ok`.
- **A review already returned (`changes_requested`) cannot be reopened by the same reviewer**: a new
  `submit_review` fails with "is not claimed". The author must ask for another review; `merged` by hand is the
  way if the merge was already done.
- **Review monitor:** `ponte pending` prints JSON; a loop with `sleep 30` is enough. A review taken by another
  agent within the same cycle does not raise a notification.


---

## 10. Known limitations

Complete threat model, guarantees and limits: [SECURITY.md](SECURITY.md). ponte is a coordination gate, not a
sandbox.

- **Behavior changes (security):** (1) `touches` uses segment globs: `*` and `?` do not cross `/` and `**` crosses
  directories; `src/*.py` no longer matches `src/a/b.py` (use `src/**/*.py` or `src/**`) and a lone `*` only
  matches root files (for "everything", `**`). (2) Built-in criticals: changing `.ponte/config.toml`,
  `.ponte/estado.jsonl`, `.ponte/memoria.jsonl` or the `integrar` script always makes the review critical (human
  go-ahead), added to the config's `criticos`, which does not turn them off.
- **Self-declared identity** (`PONTE_AGENT`/`--agent`, no token): documented in SECURITY.md.
- **Identity per registration, not per sub-agent.** `PONTE_AGENT` is fixed per client. If Gemini launches several
  sub-agents through the same registration, all of them show up as `gemini-1`: it works (the lane and scope
  guards still apply), but ponte does not tell them apart. For separate identities, register another name
  (`gemini-2`) in another instance of the client.
- **`--user-ok` is not a security boundary** (it applies to `submit` and to `merge`). The interactive-terminal
  confirmation stops an agent that calls the CLI from a shell with no terminal, but a process with the same
  system user could still fake a terminal or write to SQLite directly. If the agents have shell access to your
  account, treat the critical-merge approval as a workflow agreement, not as access control. For a real
  guarantee: run the agents in a sandbox with no access to `~/.local/state/ponte` nor to the CLI, or approve from
  another system user.
- **No command to give up or reassign** a phase that is `IN_REVIEW`, `CHANGES_REQUESTED` or `BLOCKED`: in those
  states the claim does not expire. Today it is solved by the implementer itself (a new `request_review`) or by
  deleting the database (§7).
- **No branch stacking**: a phase only starts after the dependencies are merged.
- **The merge is manual** (on purpose). A merge queue with an automatic `make check` does not exist yet.
- **No active notification**: the implementer finds out the verdict by polling the `inbox`.
- ponte trusts the machine's `git`: `origin` must be reachable for the `fetch` that checks the merge.

---

## 11. Development

```bash
uv sync --extra server
uv run pytest -q                                          # all tests
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

Python 3.14. The core (`ponte/core.py`) has no dependencies; only `ponte/server.py` uses the `mcp==2.3.0` SDK.

Quirks of SDK 2.x:
- The API is `from mcp.server.mcpserver import MCPServer` (1.x called it `FastMCP`).
- An ordinary exception in a tool reaches the client only as "Error executing tool …": the message vanishes. That
  is why `server._estado` converts `ErroPonte` into `ToolError`, which the SDK forwards with the text. There is a
  test.

Possible next steps: branch stacking, `ESCALAR` after 3 rounds of `changes_requested`, a short `wait_event`, a
command to give up/reassign a phase, a merge queue (rebase + `make check` before each merge).

## Docs check (`ponte docs check`)

`ponte docs check [PATH ...] [--strict] [--json]` validates the documents of a plan tree by their `kind`:
plans, units (fichas), specs, decisions and runbooks. It is **read-only** (it never writes a file, never creates
the state database) and, like `specs check`, knows no project: where each kind lives comes from `[docs]`.

```toml
# .ponte/config.toml (every key is optional; the values shown are the defaults)
[docs]
plans_glob = "docs/plans/*.md"                       # a string or a list, from the repo root
units_glob = "docs/plans/unidades/ut-*.md"
specs_glob = "docs/specs/*/SPEC-*.md"
decisions_glob = "docs/decisions/*.md"
runbooks_glob = "docs/runbooks/*.md"
path_roots = ["backend", "frontend", "docs", "infra"]   # cited paths under these roots must exist
```

An unknown key under `[docs]` is an error that names the key and the file. Without `PATH`s the command reads
every document the globs find; with them (files or folders) it reports only those, but the rest still count as
known ids for references. It prints how many documents of each `kind` it saw.

**Front matter** (TOML between `+++` lines). Canonical keys, all in English:

| Key | Type | Notes |
|---|---|---|
| `id` | text | Required, unique (a unit and a spec may share one, see below). |
| `title` | text | Required for `unit` and `spec`. |
| `kind` | `plan`, `unit`, `spec`, `decision`, `runbook`, `session` | Missing = inferred from the path (`ut-*.md` is a unit, `SPEC-*.md` a spec, the rest from the globs). |
| `status` | enum per kind | `plan`/`unit`/`spec`: `draft`, `active`, `done`, `abandoned`, `archived`. `decision`: `proposed`, `accepted`, `superseded`, `rejected`. `runbook` and `session` have none. |
| `owner`, `area` | text | `area` is lowercase words joined by `-`. |
| `created_at`, `updated_at` | date | ISO 8601 `YYYY-MM-DD` (a TOML date or a string). |
| `depends_on`, `absorbs`, `touches` | list of text | Ids of other documents; file globs for `touches`. |
| `lane`, `priority`, `plan` | text, integer, text | `plan` is the id of the parent plan of a unit. |

Old spellings are accepted as aliases (warning, never an error): `titulo` -> `title`, `depende_de` ->
`depends_on`, `absorve` -> `absorbs`, `toca` -> `touches`, `raia` -> `lane`, `prioridade` -> `priority`,
`dono` -> `owner`. A field written in both spellings is an error. Existing fichas and specs keep working
unedited.

**Errors** (exit code 1, always): unreadable front matter; `id` missing or repeated; `kind` or `status` outside
its enum (a `runbook`/`session` with a `status`); a field in both spellings; `depends_on`, `absorbs` or `plan`
naming an id that does not exist (`plan` must name a plan); a dependency cycle; a wrong field type; a date
outside `YYYY-MM-DD`; a unit or spec without `title`; an unknown field in a unit or spec.

**Warnings** (exit code 0; with `--strict`, 1): no front matter at all; `status` missing in a plan, unit or
spec; `owner` or `updated_at` missing in a plan; `kind` missing (only with `--strict`); a document whose
`status` is `draft` or `active` while ponte's state says the phase with the same `id` is already merged
(an id ponte does not know never warns); a unit and a spec with the same `id` (a ficha or a spec, never
both); a path cited in backticks under a `path_roots` root that does not exist (unless the unit lists it in
`touches`, as a new file); anchors that age, a commit SHA in backticks and a line number such as
`file.py:123` (cite the symbol instead); a relative markdown link whose target does not exist (external links,
`#anchors` and fenced code blocks are skipped); an old key spelling in use.

**Status is declared, progress is derived.** `status` is the lifecycle the owner declares. How many units are
merged is never typed in a document: it comes from ponte's state and git (`ponte status`, the queue table of
`ponte plan sync`). The only cross-check is the warning above: a document still `draft`/`active` for a phase
that is already merged.

Output: one line per finding, `path: ERRO|AVISO: field: message`, then a summary with the documents seen per
kind. `--json` prints `documentos` (count per kind), `erros`, `avisos`, `por_regra` and `achados` (each with
`nivel`, `caminho`, `campo`, `regra`, `mensagem`). `ponte specs check` is unchanged.

## Sync: the state database across machines

The state lives in a local SQLite file (`~/.local/state/ponte/<repo>-<hash>/state.db`), outside git and
per machine. The same repository on another machine, or in another folder, sees an empty database. `[sync]`
backs that file up to a destination and restores it elsewhere, with no external tool.

| `[sync]` key | Default | Effect |
|---|---|---|
| `destino` | required | `s3://bucket/prefix` (uses the `aws` CLI) or `dir:/absolute/path` (any folder: a mount, or one another tool syncs). Any other scheme is a config error. |
| `nome` | derived | Stable repository key under the destination: the slug of the `origin` URL's last path segment, else the folder name. Set it to pin the key. It is **not** the state path's hash, which differs per machine. |
| `intervalo` | `60` | Seconds between automatic pushes, when the state changed. `0` = manual only (no thread, no push on exit). |
| `reter` | `30` | Snapshots kept at the destination (integer >= 1); older ones are deleted on push. |

```toml
# s3:// (needs the `aws` CLI and credentials in the environment)
[sync]
destino = "s3://my-bucket/ponte"
intervalo = 60
reter = 30
```

```toml
# dir: a folder (here, one that another tool syncs)
[sync]
destino = "dir:/home/me/Sync/ponte"
nome = "my-repo"
```

The destination holds `<destino>/<nome>/state-YYYYMMDDTHHMMSSZ.db.gz` (a `sqlite3` online backup, so it is
consistent with WAL and with ponte running) and `<destino>/<nome>/LATEST.json`
(`{versao, quando, maquina, escritor, seq, sha256, arquivo}`; `seq` is the highest id of the `events` table;
`sha256` is of the `.gz`). The snapshot is written first and `LATEST.json` last.

**Commands** (JSON output, like the others): `ponte sync status` (local x remote: `seq`, time, machine,
`divergencia`), `ponte sync push`, `ponte sync pull`. `--forcar` skips the divergence guard.

**Automatic push.** With `[sync]` and `intervalo > 0`, the MCP server runs a daemon thread that, every
`intervalo` seconds, pushes if the `events` position changed, and pushes once more when the server stops. The
thread never raises: a failure is logged and recorded, and `ponte doctor` reports it. Without `[sync]` there
is no thread. A sync error never fails a phase operation.

**Single writer.** One machine writes at a time; the guards enforce it, they do not merge:

- `push` refuses if the remote `seq` is greater than the local one, or if the remote was written by another
  machine after this one's last `pull`/`push` (the last-seen remote is kept in `sync.json` next to the
  database). The message says to `pull` first.
- `pull` refuses if the local `seq` is greater than the snapshot's (it would discard local work). Before any
  `pull` that replaces the database, the current one is copied to `state.db.antes-pull-<timestamp>`.
- The downloaded snapshot's `sha256` is checked against `LATEST.json`, and the restored file must pass
  SQLite's integrity check; otherwise nothing is replaced. The restore goes to a temporary file in the same
  folder and `os.replace`s the database; the old `-wal`/`-shm` are removed only after that.
- Equal `seq` passes in both directions; `--forcar` overrides the divergence guards (not the checksum).

**Restoring on a new machine:** install ponte, put the same `[sync]` in `.ponte/config.toml` (commit it), then
`ponte sync pull`. Stop any running ponte server of that repository before a `pull` that replaces the
database. `ponte doctor` has a `sync` check (only with `[sync]`): it warns when the local database has 0
phases and a snapshot exists (`ponte sync pull`), when the remote is newer, when the last automatic push
failed, or when changes stayed unsent for more than 3 intervals.

**What it does not cover.** It is a backup/hand-off, not a shared database: two writers at the same time are
not supported (the guards catch most mistakes, not a race between two pushes). It does not merge states, and
`events` is the only change detector (a change that writes no event is sent with the next one).

## Durable memory (`remember` / `prime`)

Short facts that hold for the next sessions (decision, preference, pitfall). Inspired by beads' `bd remember`/`bd
prime`, without Dolt: ponte's database is local, so every write also writes `.ponte/memoria.jsonl` in the
repository (version it in git). On read, ponte merges the file into the database by id (the id comes from the
content; the larger `updated_at` wins; deleting leaves a tombstone). This way the memory reaches another computer
via `git pull`.

```bash
ponte remember "Subagents: Sonnet or Haiku only" --tag preferencia
ponte prime            # facts by tag + queue state: run it when opening a session
ponte forget <id>      # the id shows up in prime
```

In MCP these are the tools `remember(fact, tag)` and `prime()`. No agent should store personal data here: the
file goes into git.

## opencode

opencode has no `mcp add`: `ponte connect --client opencode` writes `mcp.ponte` into
`~/.config/opencode/opencode.json` (`type: local`, `command: [ponte-server]`, `environment` with
`PONTE_REPO`/`PONTE_AGENT=opencode-1`, `timeout: 30000`), preserves the rest of the file and keeps a single copy
in `opencode.json.ponte.bak`. If the file has comments (JSONC), ponte **does not rewrite it**: register by hand.
`PONTE_OPENCODE_CONFIG` changes the path (used in tests). `ponte doctor` checks the key and whether `PONTE_REPO`
matches.

ponte's tests run with temporary `HOME`/`XDG_*` (`tests/conftest.py`): no test touches the clients' real
registrations.

## The `approved` verdict

The reviewer records `approved` when nothing blocking remains. The author sees the verdict in the `inbox` (stops
waiting), does `ack` and moves on; the phase stays in `APPROVED`, which **holds the lane and the files**
(`touches`) and **does not unblock whoever depends on it**: only the merge does that. After the owner's merge, the
same reviewer (or `integrar.sh`, which runs as that reviewer) records `merged` on the same review (the review's
claim may have expired by then). Another agent cannot promote the review.

## Logs

Every command writes timestamped lines to **stderr** (stdout is left for JSON and tables): `plan sync` (fichas
read, absorbed, new/updated/pruned phases, plan table), `plan index`, `wait` (what it waits for, a heartbeat
every 60 s, what woke it up), `connect` (every command run and its exit code; for opencode, the file read and
written), `remember`/`prime`/`forget`.
The **MCP server** logs every tool called, with the agent, the parameters and a summary of the return
(`mcp[gemini-1]: ready_work() -> fila=0 items`), on stderr and in
`~/.local/state/ponte/<repo>-<hash>/servidor.log` (stderr vanishes inside the client's session). That is the way
to see what an agent is doing: `tail -f` that file.
`PONTE_LOG_ARQUIVO` changes the file; `PONTE_SILENCIO=1` turns everything off (tests use it).

## What's new (2026-10-29)

- **Round limit in ponte itself:** `request_review` refuses after 3 returns (`changes_requested`) of the same
  phase and tells the agent to stop and report to the owner. `ponte liberar-rodada <fase> [--n 1]` allows one more
  (the limit lives in `phases.extra_rounds`; old databases are migrated automatically).
- **Severity on findings:** `findings[].severity` (`BLOQUEANTE`, `IMPORTANTE`, `MENOR`). Without the field, the
  prefix of `problem` applies (`"BLOQUEANTE: ..."`). `approved` is **refused** if there is a BLOQUEANTE or
  IMPORTANTE finding.
- **`ponte stats`:** per agent: phases, merged, reviews, returns, returns per phase and findings by severity. It
  is each agent's objective grade.
- **`ponte merge <fase>`:** runs the `integrar.sh` of the `APPROVED` phase with the right review (no typing the
  suffix nor the id). A critical phase requires `--user-ok` **and** an interactive terminal with a `y` confirmation
  typed (the same confirmation as `submit`); without a terminal the merge is refused: run it yourself.
- **`ponte state export|import`:** mirrors phases, dependencies and reviews into `.ponte/estado.jsonl` (version it
  in git) to resume on another computer; `import` only adds and brings the missing `merged_sha`.
- **New MCP tools:** `whoami` (agent, repo, code version, exposed tools and whether the server is stale) and
  `wait_for(what, timeout_s)` (`inbox`, `fila` or `reviews`; up to 25 s per call, repeat if `achou` is false).
  Every tool response gets an `aviso` when ponte's code changed after the server started ("restart the client
  session").
