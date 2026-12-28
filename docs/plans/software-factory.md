+++
id = "bifrost-software-factory"
title = "From coordination gate to software factory"
kind = "plan"
status = "draft"
owner = "raldney"
area = "factory"
created_at = 2026-12-28
updated_at = 2026-12-28
depends_on = []
+++

# From coordination gate to software factory

## Goal
An approved plan goes in; reviewed, tested phases ready for the owner's merge come out, without the owner opening
sessions and telling each agent to take the next phase. bifrost stays deterministic and calls no LLM: it starts the
commands the owner configured. The merge stays with the owner.

## Current state
Measured on 2026-12-28 in the database of `extrator-calculos` (264 phases, 296 reviews) and in its git history.

- **The queue does not match git.** 48 phases are not merged in the database (47 `OPEN`, `aud-e27` `IN_PROGRESS`). All
  48 have a merge commit on `origin/staging`, dated 2026-12-15 and 2026-12-16. `ready_work` offers finished work
  (`aud-s8`, `aud-t15`, `aud-p23`). How those merges bypassed the database is not known.
- **A claim comes back to life.** `aud-e27` was started on 2026-12-08 by a `claude-2` session that ended that day. A
  new session took the free name `claude-2` on 2026-12-28, and `core.agent_heartbeat` renews every phase claimed by
  that name without checking whether the lease had expired (`core._renew` does check).
- **`mark-merged` cannot repair that phase** while the claim is alive: it refuses `IN_PROGRESS`.
- **Counts disagree.** `status` reports 186/234 and `ready_work` 186/264: the second includes the 30 dropped phases.
- **Rework is common.** 81 of the 174 phases with a review needed more than one round (47%).
- **Nothing starts work.** `wait`, `wait_for` and `watch` report events; none of them starts an agent.
- **Gates are thin in that repository.** `[review_gate]` runs only ruff, and `[merge]` has no `checks`. The gate cannot
  run a plain test command: the config refuses a command without `{files}`.
- **A dead session keeps its phase for up to 30 minutes.** Neither `agent_disconnect` nor `_close_lost` touches the
  lease, and claims store the agent's name, not its session.
- **Names are reused.** `agent_connect_slot` hands out the lowest free number, so an implementer that exits and a
  reviewer of the same family both become `claude-1`, and `claim_review` refuses with `REVIEWER_IS_AUTHOR`.
- **`list_pending` ignores the phase's state.** It would keep offering an open review of a merged or dropped phase. No
  current command leaves that state behind; `reconcile` could.
- **Some merges leave no trace.** `mark-merged` stores the SHA with no event, date or origin.

## Work already on a branch
`origin/feat/pdr3392/communityIdeas` (de233f8, 59 commits by Pedro Correia, 2026-12-01, 33 files, +4180/-225 lines) is
not merged and has no PR. Merging it wholesale into `main` conflicts in `cli.py`, `core.py` and `overview.py`, with 15
files modified on both sides. Checked on 2026-12-28 on the branch alone, not merged with `main`: 1795 tests pass, 5 are
skipped, pyright reports no errors.

Per decision 16, F0 ports **only** the slices this factory uses (with explicit code review), and defers unrelated
features (`plans.py`, `requests.py`, `gc.py`, `returned_expiry_minutes`, `shared_paths`, `review = "human"`, `prime`
stale hints) to a separate follow-up PR.

| Unit | Ported from the branch in F0 | Still missing (delivered by this plan) |
|---|---|---|
| F1 | Handover on `start_phase`; `review_other_family` | Session-bound claims, dead-process immediate expiry, `inbox`/`ack`/`_write_request` after `reassign`, explicit family metadata |
| F2 | Nothing | All of it |
| F3 | `{slot}` and `{phase}` in `[phase_env]`, `stalled` | The runner, phase/role isolation, run token correlation |
| F4 | `verify`, unit `checks`, evidence stored on the review, deleted-test detection, size limits | Client timeout spike, inter-process lock, policy from base, total deadline, gate error apart from failure |
| F5 | `merge --queue` and `--queue --batch`: combined result tested, bisection, conflict return | The gaps listed in F5 |
| F6 | What holds the queue (`core.blocking`), in `bifrost stats` | Flow times and rounds per plan (`flow.flow_stats`) |

Current state and the comparison below describe `main`, without that branch.

## What other tools do
Read on 2026-12-28, source only, nothing executed: `agentrail-co/software-factory` (595c2cd), `gastownhall/gastown`
(c781c12), `gastownhall/beads` (2298d94) and `ludmal/open-factory` (24aa30a). For Agent Mail only the README and a search
of its commit guard were read; its licence has a rider against use by or for Anthropic and OpenAI, so no code comes from
it.

| Topic | What they do | What bifrost does today | Unit |
|---|---|---|---|
| Lost claims | Beads issues a new revision on reclaim, so the former holder's guarded write fails | Compares the agent's name only | F1 |
| Who may review | AgentRail compares accounts, so one account cannot return under another kind | Blocks only the author of the current round | F1 |
| Repeated failure | Gas Town stops after 3 dispatch failures; AgentRail fingerprints a failure to spot a repeat | No runner yet | F3 |
| Gate policy | AgentRail reads it from the base commit | Reads the file in the main checkout, uncommitted edits included | F4, F5 |
| Broken gate | AgentRail separates `fail` (the change is wrong) from `error` (the gate broke) | A timeout and a failed test look the same | F4, F5 |
| Tampering | open-factory's reviewer looks for skipped tests and relaxed lint | Nothing beyond `critical_paths` | F4 |
| Change size | AgentRail limits files and lines, waivable by a person | Nothing | F4 |
| Merge | Gas Town tests the stacked result before the push | Tests the phase before the merge, never the result | F5 |

Weak points seen there, to avoid: Gas Town blames every change of a batch when rebuilding the stack fails, passes a batch
when no gate is configured, and starts agents with permission prompts turned off by default; open-factory's rules are
instructions to an LLM, with no code that enforces them.

Measured in our own database:
- **Size goes with rework.** Split by lines in the first review, the phases sent back were 28%, 30%, 56% and 66% from the
  smallest quarter to the largest (173 phases; the last two start at 167 and 322 lines). This is a correlation.
- **Running the tests would have caught little.** In a random sample of 24 findings of returned reviews, sorted by hand: 11
  were claims in documents or commits without proof, 6 wrong behaviour, 5 tests that do not detect a change in the code,
  and 2 a failing test.
- **A former author can review.** `aud-p3` was reviewed by `claude-1`, a name that had implemented an earlier round.

## Decisions taken
1. **Truth before automation.** The runner (F3) is not built until F1, F2 and F4 are merged. On today's queue it would
   spend tokens redoing 48 phases.
2. **The owner merges.** No automatic merge, for any phase.
3. **No LLM inside bifrost.** The runner starts configured commands and reads exit codes and the database.
4. **The runner is off by default** and only the owner starts it, at a terminal.
5. **Permissions are explicit.** bifrost never adds a flag that skips a client's permission prompts. If the owner wants
   one, it is written in the configured command.
6. **`APPROVED` keeps counting towards `max_agents`.** It is the work-in-progress brake: when the owner does not merge,
   the runner stops starting phases.
7. **Phase ids are `factory-<n>`, plus a letter when a unit is split** (`factory-0a`, `factory-0b`). F0 to F6 are labels
   of this document only; `bifrost-fix-units` uses the same labels for its own units. The split is in "Execution".
8. **`bifrost-fix-units` is a sibling plan**, not a unit of this one.
9. **A dead session frees its phase at once**, with no grace period: `start_phase` refuses `IN_PROGRESS`, so a grace
   period would block the very client that wants to resume.
10. **The runner's commands live in the user config**, never in the repository, and v1 runs one process at a time.
11. **The review gate stays synchronous, gated on a pre-F4 client timeout spike.** A 15–30 min spike verifies the real
    MCP tool-call timeout and config mechanism of each client F3 will run (`claude`, `codex`, `agy`, plus `gemini` and
    `opencode`). If every target client supports a timeout above the gate's total deadline, the gate stays synchronous
    inside `request_review`; otherwise F4 splits into a short synchronous gate + full suite in F5, or an async
    `VERIFYING` state.
12. **Flow numbers are grouped by `phases.plan`.** `plan_path` holds the literal text `plan` in 228 of the 264 phases, so
    grouping by it would merge five plans into one.
13. **Our edge is enforcement without an LLM.** Rules that others leave to a prompt are checked in code here: scope,
    authorship, cross-family review, phase isolation, evidence and the owner's merge.
14. **The claiming session is the claim's token.** No separate revision number: a claim taken by another session already
    has another `claimed_session`, so the former holder's write fails.
15. **`reconcile` does not require `--first-parent`.** On `extrator-calculos` it would lose 136 of the 155 recorded phases
    whose base is `staging`: their merge commits are reachable from the base, but not on its first-parent line.
16. **Selective F0 from `communityIdeas`.** F0 ports only the slices this factory depends on (review gate/evidence/size
    limits, `review_other_family`, `[phase_env]` `{slot}`/`{phase}`, handover, `stalled`, unified stacking,
    `merge --queue --batch`, `core.blocking`), with explicit code review. Unrelated features (`plans.py`, `requests.py`,
    `gc.py`, `returned_expiry_minutes`, `shared_paths`, `review = "human"`, `prime` stale hints) stay out of F0 for a
    separate PR. Command names stay: `merge --queue --batch`, not a new `--all-approved`.
17. **One unified stacking model.** `phases.base_branch` always remains the root target base and is never overwritten by
    `start_phase`. A single `stacked_on` column records the parent phase, populated either by a unit's `stack_on`
    declaration (`APPROVED` parent) or automatically by `start_phase` (single `PR_OPEN` dependency). Diff comparison
    resolves `compare_with` dynamically from `stacked_on`. `start_phase` keeps `"stacked_on": "<phase_id>"` (string,
    compatible with `main`) and adds `"stacked_branch": "<branch>"`.

## Out of scope
- Writing plans or units with an LLM, deploying, and running agents on other machines.
- A real sandbox. The limits in `SECURITY.md` still apply.
- Non-factory features from `communityIdeas` (`plans.py`, `requests.py`, `gc.py`, `returned_expiry_minutes`,
  `shared_paths`, `review = "human"`, `prime` stale hints): tracked in a separate follow-up PR.

## Units

| Unit | What it delivers | Depends on |
|---|---|---|
| F0 | Selective `communityIdeas` port + unified stacking model | none |
| F1 | Claims tied to the session, fixed `reassign`/`inbox`, explicit family check, one merged count | F0 |
| F2 | `bifrost reconcile`, and an event for every merge | F1 |
| F3 | `bifrost run`: the runner (with phase isolation and run-token tracking) | F1, F2, F4 |
| F4 | Client timeout spike + what the review gate still lacks | F0 |
| F5 | Merge gaps closed: nothing untested reaches the base | F0, and F4's process helper and base policy |
| F6 | Flow numbers in `bifrost stats` | F2 |

### Execution
The units live in `docs/plans/factory/`, one file per phase. Two phases that touch the same file never run together
(`core._overlaps`, whatever their lane), and most of this plan changes `bifrost/core.py`. So the `core.py` work is one
chain, and everything that fits in a new module left it: the process helper, the base policy, the evidence scanners, the
git proof, the flow numbers and the runner's parts. F5 does not wait for F2: it touches `merge.py`, and F2 adds the
`phase_merged` event there afterwards.

`APPROVED` phases keep their slot (decision 6), so the queue only moves as fast as the owner merges.

<!-- bifrost:queue:start -->
| State | UT | Title | Lane | Depends on | Unit |
|---|---|---|---|---|---|
| ⏳ queued | 0a | Port the review gate: verify, unit checks, evidence, size limits | core | - | `docs/plans/factory/ut-0a.md` |
| 🔒 waits for 0a | 0b | Port reviewer family, slot env, handover and stalled | core | 0a | `docs/plans/factory/ut-0b.md` |
| 🔒 waits for 0b | 0c | One stacking model: base_branch is always the root base | core | 0b | `docs/plans/factory/ut-0c.md` |
| 🔒 waits for 0c | 0d | Port merge --queue and --batch, conflict return and blocking | core | 0c | `docs/plans/factory/ut-0d.md` |
| 🔒 waits for 0b | 0e | Show evidence and status notes in the phase detail | - | 0b | `docs/plans/factory/ut-0e.md` |
| 🔒 waits for 0d | 1a | Claims belong to the session that took them | core | 0d | `docs/plans/factory/ut-1a.md` |
| 🔒 waits for 1a | 1b | Reviewer identity: any round, explicit family, reassigned inbox | core | 1a | `docs/plans/factory/ut-1b.md` |
| ⏳ queued | 2a | Git proof that a phase is already on its base | - | - | `docs/plans/factory/ut-2a.md` |
| 🔒 waits for 4e, 5b | 2b | One phase_merged event from every merge path | core | 4e, 5b | `docs/plans/factory/ut-2b.md` |
| 🔒 waits for 2a, 2b | 2c | Reconcile engine: classify, then record what git proves | - | 2a, 2b | `docs/plans/factory/ut-2c.md` |
| 🔒 waits for 2c, 4f | 2d | bifrost reconcile and the queue-versus-git check in doctor | - | 2c, 4f | `docs/plans/factory/ut-2d.md` |
| 🔒 waits for 1b, 2d, 4f | 3a | The [factory] table in the user config | - | 1b, 2d, 4f | `docs/plans/factory/ut-3a.md` |
| 🔒 waits for 1b, 2d, 4f | 3b | The server enforces the phase, role and run token of a run | core | 1b, 2d, 4f | `docs/plans/factory/ut-3b.md` |
| 🔒 waits for 1b, 2d, 4f | 3c | What the runner would start next, and why not the rest | - | 1b, 2d, 4f | `docs/plans/factory/ut-3c.md` |
| 🔒 waits for 3a, 3b, 3c | 3d | bifrost run: start, watch and stop the configured clients | - | 3a, 3b, 3c | `docs/plans/factory/ut-3d.md` |
| ⏳ queued | 4a | Measure MCP timeouts and environment passing per client | - | - | `docs/plans/factory/ut-4a.md` |
| ⏳ queued | 4b | Shared helper that runs a command and leaves no orphan | - | - | `docs/plans/factory/ut-4b.md` |
| 🔒 waits for 0b | 4c | Read the policy from the base commit | - | 0b | `docs/plans/factory/ut-4c.md` |
| ⏳ queued | 4d | Detect skipped tests and loosened checks in a diff | - | - | `docs/plans/factory/ut-4d.md` |
| 🔒 waits for 1b, 4a, 4b, 4c, 4d | 4e | Gate with a deadline, one run at a time, errors apart from failures | core | 1b, 4a, 4b, 4c, 4d | `docs/plans/factory/ut-4e.md` |
| 🔒 waits for 4a, 4e | 4f | connect and doctor set and check the client timeout | - | 4a, 4e | `docs/plans/factory/ut-4f.md` |
| 🔒 waits for 0d, 4b, 4c | 5a | Test what will be pushed, not the phase alone | - | 0d, 4b, 4c | `docs/plans/factory/ut-5a.md` |
| 🔒 waits for 5a | 5b | Merge exactly what the owner confirmed | - | 5a | `docs/plans/factory/ut-5b.md` |
| 🔒 waits for 2b | 6 | Flow numbers per plan in bifrost stats | - | 2b | `docs/plans/factory/ut-6.md` |
| 🔒 waits for 0e, 2d, 4f, 5b, 6 | 7 | Documentation of what F0 to F6 changed | - | 0e, 2d, 4f, 5b, 6 | `docs/plans/factory/ut-7.md` |

_0 of 25 units merged._
<!-- bifrost:queue:end -->

### F0: selective integration and unified stacking
- Port only the factory slices of `origin/feat/pdr3392/communityIdeas`:
  - review gate `verify`, unit `checks`, stored review evidence, deleted-test detection, size limits, TUI evidence view;
  - `review_other_family` (with `wait --reviews` awareness);
  - `{slot}` and `{phase}` in `[phase_env]`, handover on `start_phase`, `stalled` status;
  - `merge --queue`, `merge --queue --batch`, conflict return, `core.blocking`;
  - `stack_on` unit declaration, unified into the single `stacked_on` model (decision 17).
- **Unified stacking migration:** keep `phases.base_branch` as the root base; populate `stacked_on` from unit `stack_on`
  or `PR_OPEN` dependency; update `merge._without` and `request_review`/`list_pending` (`compare_with`) to read the
  single `stacked_on` column. Preserve compatibility when opening a `main` database whose legacy `stacked_on` row had
  `base_branch` overwritten to its parent's branch.
- **Readers of the overwritten base.** `pr.open_pr` passes `phases.base_branch` to `gh pr create --base`, and today that
  is the parent's branch only because `start_phase` overwrote it. With decision 17 a stacked PR would open against the
  root base and show the parent's commits. `pr.py`, the `pr open` preview and the `BIFROST_BASE_BRANCH` of its hooks take
  the PR base from `stacked_on` while the parent is `PR_OPEN`. `pr sync` must not record a phase as merged when its PR
  was merged into the parent's branch and not into the root base.
- `review_other_family` and the size limits stay off by default.
- Tests to add: a database from `main` with `pr_url` and legacy `stacked_on` opens and migrates cleanly; a phase stacked
  on a `PR_OPEN` dependency and one declared with `stack_on` on an `APPROVED` parent both preserve root `base_branch`,
  start from the parent's branch, diff against `compare_with`, and return `"stacked_on"` (string) + `"stacked_branch"`.
- Done when the full suite, ruff, pyright **and** an explicit code review of the ported modules (`merge.py`, gate and
  evidence, stacking) pass on the merged result.

### F1: honest claims
- `phases` gains `claimed_session`. Heartbeats and tool calls renew only the claims of their own session, and never an
  expired one. The server passes the session to the tools, which today receive only the name; `agent_touch` updates by
  session. `agent_heartbeat` runs in one transaction, so a session closed meanwhile renews nothing and **never reopens a
  closed session**.
- **Dead process, or a session that disconnects:** its `IN_PROGRESS` claims expire at once and the phase becomes
  `ABANDONED`. `ready_work` and `start_phase` look for dead processes first; today only `agents` and a new connection do.
  Linux PID reuse on `os.kill(pid, 0)` is mitigated via `/proc/<pid>/stat` starttime when available (or documented as a
  known limit on non-procfs hosts).
- **Live process that went silent** (a suspended laptop): `_lost` distinguishes a dead PID from a silent live process so
  the silent live process keeps its normal 30-minute lease. While its session is closed after 90 s, a new session taking
  the freed slot name **cannot** touch or submit reviews for that `IN_PROGRESS` phase (its `claimed_session` differs).
- A new session with a reused name does not inherit the claim. It resumes an `ABANDONED` phase with `start_phase`, which
  keeps the branch, the worktree and the commits.
- **A live process that wakes up** (the laptop resumes) finds its session closed. It never reopens it: the server opens a
  new session and, in the same transaction, moves to it the unexpired claims whose `claimed_session` is its old session
  id, which only that process holds. If the slot name was taken meanwhile, it gets the next free one and `claimed_by`
  follows. A claim whose lease ran out is not moved: the phase is `ABANDONED` and is resumed with `start_phase`.
- **`start_phase` atomicity:** both the rollback on `_prepare_worktree` failure and the final `SET worktree=?` run inside
  `transaction(con)` guarded by `claimed_session=?`, not `claimed_by=?`.
- `request_review` needs the same agent name and one of these; anything else is refused:
  - the claim belongs to the caller's session;
  - `claimed_session` is empty, after a `reassign` or in a migrated database;
  - **only when the phase is `CHANGES_REQUESTED`:** the claiming session has ended and nobody has taken the phase since
    (never allowed for `IN_PROGRESS`, closing the silent-session + name-reuse hijack path).
- An accepted request binds the claim to the caller's session. The phase is read before the gate, which can take minutes,
  so the write checks again, in its transaction, that the claim (`claimed_session`), the state and the head are the same.
- `reassign` clears `claimed_session`, and the new holder's first call binds it. `inbox` and `ack` filter by the phase's
  current `claimed_by` (not `reviews.implemented_by`), and `_write_request` marks prior verdicts `acked=1` by `phase_id`
  alone (dropping `AND implemented_by=?`) so stale findings from the previous author do not stay stuck in the new
  holder's inbox.
- `claim_review` refuses anyone who implemented **any** round of the phase, not only the last one.
- **Explicit family metadata for `review_other_family`:** `agents` and `reviews` record the resolved family (from
  `BIFROST_FAMILY`, `client`, or numeric suffix fallback). When `review_other_family = true`, `claim_review` checks the
  reviewer's family against **every** prior round's author family and **fails closed** (`REVIEWER_FAMILY_UNKNOWN`) if
  either family cannot be determined.
- `ready_work` leaves dropped phases out of the merged count, as `status` does.
- `state_mirror` leaves `claimed_session` out, as it does with `worktree`: a session means nothing on another machine.
- Red tests first: (a) the lease expired and a new session with the same name beats: the phase stays `ABANDONED`;
  (b) the session disconnects with the lease still in the future: the phase is `ABANDONED` at once and the same client
  resumes it with `start_phase`; (c) the same with a killed process, while a silent live one keeps its phase and a second
  session reusing the same name is refused `request_review` on that `IN_PROGRESS` phase; (d) a live session implementing
  for more than 30 minutes keeps its phase; (e) `reassign`, then `inbox`, `ack` and `request_review` by the new holder
  clears the old round's verdict from `inbox`; (f) the claim changes hands while the gate runs: the review is not
  written; (g) `review_other_family` blocks non-numeric agent IDs of the same family and fails closed when family is
  unknown; (h) an older database is migrated; (i) a session closed for silence wakes up inside the lease and keeps its
  phase under a new session, and after the lease it does not.

### F2: reconcile
- `bifrost reconcile` lists the phases whose work is already on their own base; `--apply` records them after the owner
  confirms at a terminal. Without `--apply` it writes nothing.
- **Proof**, among all merge commits reachable from the base (decision 15), in this order:
  1. the second parent is the `head_sha` of the phase's last review, and that review is approved;
  2. the subject ends with exactly ` (<branch> -> <base>)`, the suffix `bifrost merge` writes. The parentheses keep
     `feat/aud-1` from matching `feat/aud-10`. This one proves the 48 phases, none of which has a review.
- Not proven: more than one merge commit matches by subject, or the base has a commit whose **full body (`%B`)**
  contains `This reverts commit <full_40_char_sha>` for that merge. Squash, rebase and custom messages without an
  approved review are not proven either. These are listed and recorded only with an explicit SHA through `mark-merged`.
  PRs stay with `bifrost pr sync`.
- The branch head being an ancestor of the base is not proof: a branch just created passes that test with no work in it.
- For legacy `stacked_on` phases whose `base_branch` was overwritten before F0, `reconcile` follows `stacked_on` to the
  root base with cycle protection (`visited` set) and a safe fallback if a parent was dropped; with F0's unified model,
  `phases.base_branch` is already the root base.
- `IN_PROGRESS` is refused when the claiming session is alive, **or** when the branch has commits outside the base. With
  F1, `aud-e27` has no claiming session and its lease runs out, so it can be recorded.
- It closes the open reviews of the phases it records. `list_pending` skips merged and dropped phases, and
  `request_review` and `claim_review` refuse them: today only `request_review` checks, and only for dropped ones.
- **One `phase_merged` event per phase**, with `via`, from every path that sets `merged_sha`: `merge`, batch, `pr`,
  `mark-merged`, `submit_review`, `reconcile`, `seed` and `state_mirror.import_jsonl` (both fresh `INSERT` of an
  already-merged phase and conditional `UPDATE ... WHERE merged_sha IS NULL`). Re-running `seed` or `state import` adds
  no duplicate event.
- **The event carries the date of the merge**, not of `merged_sha`: `merge` and `submit_review` store the reviewed head
  there, which is older than the review. `merge` reads the merge commit it made, `submit_review` looks it up as in
  proof 1, and `pr sync` asks `gh` for `mergedAt`. When the date is unknown, the event says so.
- Panel: `_PENDING_PHASE_COLUMNS` gains `merged_sha` and `dropped_at`; `_KIND_TABS` and `KNOWN_KINDS` gain
  `phase_merged`, or `test_every_kind_core_emits_is_mapped_to_tabs` fails.
- `doctor` warns when queue and git disagree, using local refs only, and says how old the last fetch is.

### F3: the runner
- **Configuration.** A `[factory]` table per repository root in the user config that the Second Brain already uses
  (`$XDG_CONFIG_HOME/bifrost/config.toml`): one command per role (`impl`, `fix`, `rev`), explicit `family` per role
  (propagated as `BIFROST_FAMILY`), `timeout_s`, `max_attempts`, `max_runs`, `log_keep` (retention cap for per-run logs),
  and optional `client_error_patterns` / `client_error_exit_codes`. A `[factory]` table in `.bifrost/config.toml` is an
  error: a branch must not choose what runs unattended on the owner's machine. `doctor` warns if the user config file is
  group/world-readable (not `0600`).
- **Command placeholders & env contract.** Commands are argument lists without a shell, with `{phase}`, `{review}`,
  `{worktree}` and `{agent}`; the same values go in the environment:
  - `impl` (`OPEN`): `{review}` is `""`, `{worktree}` is the repository root (the worktree does not exist until
    `start_phase`);
  - `impl` (resuming `ABANDONED`) and `fix` (`CHANGES_REQUESTED`): `{worktree}` is the phase's existing worktree (or
    repo root if absent), `{review}` is the returned review id (or `""` for `ABANDONED`);
  - `rev` (`IN_REVIEW`): `{review}` is the pending review id, `{worktree}` is the phase's worktree.
- **Identity, phase isolation and run correlation.**
  - The runner gives each process an exact id: `factory-<phase>-impl` (same across fix rounds) and `factory-<phase>-rev`.
    The role comes last so `agent_family` never treats a trailing `-<digits>` phase id as a numbered slot.
  - Because `review_other_family` checks explicit family metadata (F1), the runner sets `BIFROST_FAMILY` from the role's
    configured `family` (or `BIFROST_CLIENT`), preserving cross-family enforcement even with non-numeric IDs.
  - **Phase/role boundary in `server.py`:** the runner sets `BIFROST_ONLY_PHASE=<phase>` and `BIFROST_ROLE=impl|rev`.
    When set, `server.py` refuses mutating calls (`start_phase`, `request_review`, `claim_review`, `submit_review`,
    `ack`) targeting any other phase or wrong role, enforcing the dispatch boundary in code (decision 13).
  - **Deterministic session correlation:** because `bifrost-server` is a grandchild/great-grandchild of the CLI process,
    the runner generates a unique `BIFROST_RUN_TOKEN` per run; `server.py` records it on the `agents` row. The runner
    verifies the registered `agent` id via that token (not PID) and kills the process group if it differs.
  - This needs client registrations that honour `BIFROST_AGENT` from the environment (e.g. `${BIFROST_AGENT:-claude-1}`,
    already used in `extrator-calculos`). `bifrost connect` writes a fixed `BIFROST_AGENT`, and a client may not pass its
    own environment to an MCP server. The F4 spike checks, per client, that `BIFROST_AGENT`, `BIFROST_FAMILY`,
    `BIFROST_ONLY_PHASE`, `BIFROST_ROLE` and `BIFROST_RUN_TOKEN` reach `bifrost-server`.
  - **Fail closed:** the boundary above only exists if those variables arrive. When no session registers the run token
    within a start deadline, the runner kills the process group and stops, as a client failure.
- **Queue and excluded states.** Pending reviews first, then phases sent back (`CHANGES_REQUESTED`), then `ABANDONED`
  owned by the runner, then `OPEN`. One process at a time in v1.
  - Always skipped and listed for the owner: `BLOCKED`, `PR_OPEN`, phases at the return limit (`RETURN_LIMIT_REACHED`),
    and (forward-compatible with the deferred PR) `review = "human"`, open `ask_owner`, or pending `plan_review`.
- **Take-over.** The runner resumes only `ABANDONED` and `CHANGES_REQUESTED` phases whose `claimed_by` is one of its own
  `factory-*` ids (including conflict returns created by `merge --batch` on a runner-owned phase). Phases held by a
  person's session are listed and left alone.
- **Dead reviewer.** A review claim lasts 2 hours. When its own reviewer ends without a verdict, the runner puts that
  review back to `PENDING`, and only that one.
- **Progress, fingerprinting and client failures.** After each process the runner compares the database state. Exit 0
  with no DB state progress counts as a failed attempt.
  - Each failed attempt records a concrete fingerprint `(role, exit_code, db_state_digest, last_event_id, last_error_code)`.
    After `max_attempts`, or after the same fingerprint twice in a row, the phase is parked until
    `bifrost run --reset <phase>`.
  - Client-infrastructure failures (no login, no network, HTTP 429/rate limit, quota exhaustion) matched by configured
    `client_error_exit_codes` / `client_error_patterns` on stderr/log stop the runner immediately and do **not** count
    against the phase.
- **Processes.** One runner per repository (file lock). Each process starts in its own session (`start_new_session=True`)
  and the whole process group is killed on timeout, stop file or Ctrl+C. One log per run under the state directory,
  pruned to `log_keep`.
- `--dry-run` prints what would start (and what is skipped with reason) and starts nothing.
- Token spend is limited by `max_runs`, not measured: bifrost does not see the client's usage.
- Red tests use a fake client: does nothing and exits 0, hangs, leaves a child process, registers the wrong id, attempts
  to call `start_phase` on another phase, hits a client-infra error pattern, or claims a review and dies.

### F4: client timeout spike and what the review gate still lacks
Already ported in F0 and not repeated here: commands without `{files}` (`verify` and the unit's `checks`), their exit
code, duration and output stored on the review, deleted-test detection, and size limits (refusal, off by default).

- **Prerequisite spike (decision 11).** Before implementing F4, verify the real MCP tool-call timeout and configuration
  mechanism for each client F3 will run (`claude` via `MCP_TOOL_TIMEOUT`, `codex` via `tool_timeout_sec` in
  `~/.codex/config.toml`, `agy`, plus `gemini` `--timeout` and `opencode` `timeout` — note `claude`/`codex`/`agy` do not
  expose `--timeout` on `mcp add`). Update `connect` to configure a timeout above the gate's total deadline wherever the
  client supports it, and make `doctor` flag registrations whose timeout is below the gate deadline.
- **Synchronous execution + inter-process single-flight.** The gate runs inside `request_review` (the MCP SDK runs sync
  tools on a worker thread via `anyio.to_thread.run_sync`, so heartbeats continue). Because each client runs a separate
  `bifrost-server` process, acquire a **per-phase inter-process lock** (file lock under the state directory, never a long
  SQLite write transaction) before running the gate:
  - a concurrent `request_review` for the same phase fails fast (`REVIEW_GATE_BUSY`) or waits without starting a second
    gate;
  - a repeated `request_review` for the **same `(phase_id, head_sha)`** after the first completed returns the existing
    open review idempotently instead of re-running the gate. Only a review with no verdict counts; the new `summary` and
    `tests` replace the stored ones, as today.
- `timeout_s` applies to each command. The gate (`commands`, `verify` and unit `checks`) gains a total deadline. Each
  command runs via a shared process-group helper (`start_new_session=True`, group killed on timeout) reused by F5.
- **Policy from the base.** `[review_gate]`, `critical_paths` and `empty_touches` are read from `origin/<base>` (the
  phase's root base; with F0's unified model, `phases.base_branch` is already the root base). If `origin/<base>` is not
  present locally (offline/no remote), fall back to local `<base>` and record that in the review.
- When the base commit has no `.bifrost/config.toml`, the file in the main checkout is used, the review records that, and
  `doctor` warns that the config is not committed. When the base commit has the file, it wins, even without a
  `[review_gate]`; `doctor` warns when the two differ.
- A command that could not run (missing binary, invalid syntax, timed out) is reported as a gate error
  (`REVIEW_GATE_ERROR`), distinct from a test/lint failure of the change (`REVIEW_GATE_FAILED`).
- The evidence also lists tests marked as skipped and changes in lint, type or test settings, not only deleted tests.
- Do not expect this unit alone to lower the 47%: in the sample, 2 of 24 findings were failing tests. Weak tests (5) need
  a mutation check on the changed lines, and unproven claims (11) need the stored evidence. The mutation check is a later
  unit, after measuring its cost.

### F5: nothing untested reaches the base
Already ported in F0 and not repeated here: `merge --queue`, and `--queue --batch`, which merges locally, runs the checks
once on the combined result, finds the phase that breaks it by bisection, checks the base alone before blaming anyone,
returns that phase to its author and undoes its own merges when interrupted. The gaps below were read in the code, not
reproduced; each one starts with a red test.

- **A refused push sends an untested result.** `_push` currently merges the new `origin/<base>` and pushes again without
  running the checks. Instead, reset the checkout to the updated `origin/<base>`, re-merge the batch and re-run the
  checks before retrying the push. If the new `origin/<base>` causes a merge conflict or check failure on retry, either
  re-enter `_settle` (bounded by retry attempts) or abort cleanly with the checkout reset to `origin/<base>`. After the
  last failed attempt, reset the checkout back to `origin/<base>` instead of leaving an unpushed merge commit behind.
- **A `--batch` with no `[merge].checks` passes without testing anything**, which is the case of `extrator-calculos`.
  Refuse `--batch` with an error naming the missing `[merge].checks` setting.
- **A single-phase merge without `--batch` tests the phase's branch, not the merged result.** Reuse the same post-merge
  check path (merge locally -> run `[merge].checks` -> push -> mark merged) when `[merge].checks` is configured, while
  still allowing single-phase `bifrost merge <phase>` on repositories that have not configured `[merge].checks` yet.
  The checks then run in the integration checkout, not in the phase's worktree, so that checkout needs the project's
  dependencies installed.
- **Policy from the base & process-group timeouts.** Read `[merge].checks` and `[merge].after` from `origin/<base>` (same
  rule as F4) so uncommitted edits in the main checkout cannot alter merge checks, and use F4's shared process-group
  subprocess helper in `_run_command` so timed-out test runners leave no orphan children.
- **One answer covers every critical phase** under `--queue --user-ok`. The queue skips critical phases and lists them
  apart; each needs its own `bifrost merge <phase> --user-ok`.
- **A local base with commits that `origin` does not have is refused at the start.** Otherwise a merge left by a killed
  run goes out with the next push.
- **The merge uses what the owner confirmed — without creating post-push DB divergence.** Pass `(phase, review_id, head_sha)`
  from the confirmation prompt into the merge, and guard with a per-repo merge lock. Re-verify that each phase is still
  `APPROVED` with that exact `review_id` and `head_sha` **before `git merge`** and **immediately before `git push`**.
  Once `git push` succeeds, always record `merged_sha` in SQLite (adding a `warning` to the `review_decided` event if
  anything shifted during the push) so git and the database never diverge.
- A check that could not run (missing binary, timed out) stops the batch as a gate error (`MERGE_CHECK_ERROR`) and
  returns no phase to its author.

### F6: flow numbers
- `core.blocking`, from F0, already shows what holds the queue and stays as it is.
- A new `flow.flow_stats`, in its own module. `core.stats` keeps its exact shape: the panel's `overview.agent_stats` reads every key of it
  as an agent.
- Per plan (`phases.plan`): time from start to first review, rounds per phase, time from approval to merge, phases per
  week, and returns by size of the first review.
- **Line counts:** `reviews` currently stores only `stat TEXT` (`git diff --shortstat`, which is locale-sensitive). Run
  `git diff --shortstat` with `LC_ALL=C`, add an optional `changed_lines INTEGER` column populated for new reviews, and
  parse historical `stat` rows tolerantly (bucketing unparseable/empty rows separately).
- Read from the events, `phase_merged` included. Phases recorded by `reconcile` or `mark-merged` have no stage times and
  are counted apart, and so are those whose merge date is unknown. Merges older than F2 keep what was recorded at the time.

## Acceptance criteria for the plan
- [ ] **F0:** Full suite, ruff, pyright and explicit code review pass on the selective port; a legacy `main` database
  with `pr_url` and `stacked_on` opens and migrates; `PR_OPEN` stacking and unit `stack_on` both preserve root
  `base_branch` and return `"stacked_on"` (string) + `"stacked_branch"`.
- [ ] **F1:** Killing an agent frees its phase at the next `ready_work`, not after 30 minutes; a second session reusing
  the name of a silent live session cannot submit a review on its `IN_PROGRESS` phase; `reassign` → `inbox`/`ack`/
  `request_review` clears the old author's verdict; `review_other_family` blocks same-family non-numeric IDs and fails
  closed when family is unknown.
- [ ] **F2:** `bifrost reconcile` on `extrator-calculos` reports the 48 phases and, after `--apply`, `ready_work` offers
  none of them; every merge path (including `state_mirror.import_jsonl` insert and update) emits exactly one
  `phase_merged` event.
- [ ] **F4:** Pre-F4 client timeout spike is documented and `connect`/`doctor` enforce timeouts above the gate deadline;
  `[review_gate]` policy is read from `origin/<base>` (ignoring uncommitted edits in the main checkout); a missing/timed-out
  command fails as `REVIEW_GATE_ERROR` (not `REVIEW_GATE_FAILED`); concurrent `request_review` calls never run two gates
  simultaneously and retrying the same `head_sha` returns the existing review.
- [ ] **F5:** Two phases that pass alone and break together do not both reach the base, and the integration checkout ends
  clean at the last good commit; when the push is refused, the checks run again on the updated base before the next push;
  `--batch` without `[merge].checks` is refused while single-phase merge still works; no path merges without the owner's
  confirmation.
- [ ] **F3:** `--dry-run` lists pending reviews, returned phases and `ready_work` phases in run order (plus skipped items
  and reasons); a client that exits 0 without progress stops after `max_attempts`, cannot touch another phase, and no
  process outlives the runner; one low-risk phase goes from `OPEN` to `APPROVED` with no human message in between.
- [ ] **F6:** `bifrost stats` reports per-plan flow metrics via `flow.flow_stats` while `core.stats` keeps its exact
  contract for `overview.agent_stats`.

## Risks, rollout and open decisions
- **Pre-migration backup (`extrator-calculos`):** Back up the live SQLite database (264 phases, 296 reviews) before
  running F0/F1 schema migrations, and verify `[sync]` snapshot compatibility if another machine runs an older bifrost
  binary.
- **Pre-F4 spike (decision 11):** Verify MCP tool-call timeouts for `claude`, `codex` and `agy` before starting F4. If a
  required client has a hard cap below the gate deadline, revisit decision 11 before writing code.
- **Pre-F3 queue hygiene (`extrator-calculos`):** Run `bifrost reconcile --apply` and audit the 25 units on
  `origin/staging` missing from the queue (some may be done or absorbed) before running `plan sync` or the first
  `bifrost run`.
- **Unattended spend and permissions:** The owner chooses clients, models, `max_runs`, `max_attempts` and permission
  flags in `$XDG_CONFIG_HOME/bifrost/config.toml` before F3.
- **Deferred `communityIdeas` features:** `plans.py`, `requests.py`, `gc.py`, `returned_expiry_minutes`, `shared_paths`,
  `review = "human"` and `prime` stale hints remain on `origin/feat/pdr3392/communityIdeas` for a separate follow-up PR.
