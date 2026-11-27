# Field issues: multi-agent audit queue (2026-11-26)

Problems found while three Claude Code agents (two implementers, one reviewer) ran the `aud-*` queue
of the extrator-calculos repository through the bifrost MCP server. Each item has the symptom, the
root cause found in the code, and a proposed fix.

## 1. `request_review` without `cwd` reads the branch of the server's directory

- **Symptom:** an implementer got `BRANCH_PROTECTED` on every `request_review`, even after restarting
  the session. Its commit was on the phase branch, in a clean worktree.
- **Cause:** `server.request_review` uses `Path(cwd or os.getcwd())`. The MCP server always starts at
  the repository root (on `main`), so with no `cwd` the branch read is `main`, which is protected.
  Restarting does not help.
- **Workaround:** pass `cwd=<phase worktree>` in `request_review`.
- **Fixed:** `core.review_cwd` makes the default `cwd` the worktree of the one phase the agent is
  working on (not approved, not someone else's, worktree still on disk); with zero or several, it
  falls back to the repository and the `BRANCH_PROTECTED` message says to pass `cwd`. Tests in
  `tests/test_review_cwd.py`.

## 2. `plan sync` applies a single base to every unit of the directory

- **Symptom:** after a while, every `request_review` of an `aud-*` phase was refused with
  `SCOPE_VIOLATION`, listing hundreds of files from other phases (frontend, `api/`, migrations).
  The local diff against `origin/staging` had 4 files.
- **Cause:** the 129 `aud-*` phases had `base_branch='main'` in the state DB, while their real base is
  `staging`. One hour earlier the same phases reported `staging`. `plan.synchronize` writes the
  `--base-branch` argument (default `main`) into every unit of the directory, and the directory mixes
  plans with different bases (`aud-*` on `staging`, `pjc-*` on `refactor/pjc-compilador`). A sync
  without the flag, or with the wrong one, silently rewrites the base of every open phase. Nothing in
  `events` records that a sync ran, so the change could not be traced.
- **Workaround used:** a direct SQL update of `phases.base_branch` for `aud-*` (with a DB backup),
  run by the owner.
- **Proposed fix:**
  - read the base from the unit's front matter (`base = "staging"`), with `--base-branch` as the
    fallback only;
  - make `sync` refuse to change the base of a phase that is claimed or has a review, unless forced;
  - record a `plan_sync` event with the phases whose base or touches changed;
  - make `request_review` show the base ref it diffed against and the file count, so a wrong base is
    obvious (`diffed against origin/main: 217 files`).

## 3. Editing `touches` in the unit file has no effect until a sync

- **Symptom:** after `touches` was extended in the unit file, the implementer resent the review and
  got the same refusal.
- **Cause:** the server reads `touches` from the DB. The unit file is only read by `plan sync`, and
  because of item 2 the sync could not be run safely for a single unit.
- **Proposed fix:**
  - add `bifrost plan sync --only <id>` (or a glob) to resync one unit without touching the others;
  - or let `request_review` warn when the unit file's `touches` differs from the DB.

## 4. A phase refused before its review exists cannot be abandoned or restarted

- **Symptom:** a phase stuck in `IN_PROGRESS` after `SCOPE_VIOLATION`. The agent wanted to restart
  it: `abandon` was refused and `grant-round` does not apply (it only lifts the return limit). The
  agent correctly refused to work around the rule and saw no way out.
- **Cause:** `core.abandon` refuses `IN_PROGRESS`, `IN_REVIEW` and `APPROVED`, and it drops the
  phase from the plan for good, so it is not a restart anyway. A refusal at `request_review` creates
  no review, so the phase stays `IN_PROGRESS` until the claim expires. In this case nothing needed a
  restart: once the base was fixed (item 2), a new `request_review` was enough.
- **Proposed fix:**
  - in the `SCOPE_VIOLATION` message, say that the fix is in the scope or base and that the phase
    only needs a new `request_review`;
  - offer an explicit `release` for the claiming agent (back to `OPEN` without dropping the phase).
- **Related:** another agent could not take the phase over either. The holder's session heartbeats
  renew the 30-minute claim for as long as the session is open, so the claim never expires and
  `start_phase` keeps refusing `IN_PROGRESS`. There is no owner command to hand a claim to another
  agent; `release` (or an owner `reassign <phase> <agent>`) would cover it.

## 5. Implementers pull fixes of other phases into their branch

- **Symptom:** an implementer committed a test-timing fix of an already merged phase
  (`aud-e5`) inside the branch of `aud-e11`, which then failed the scope check.
- **Cause:** the agent found a flaky test while running the whole suite and fixed it where it stood.
- **Proposed fix:** when `SCOPE_VIOLATION` lists a file owned by another phase (it appears in that
  phase's `touches`), name that phase in the message and suggest a separate branch for the fix.

## 6. Reviewer findings that would have been missed without mutation

These are not bifrost bugs, but they back the rule of running mutations in a throwaway copy before
`approved`:

- three alternatives of a regex (`não consta`, `sem demissão`, `vigente`) had no test: removing any
  one of them left the suite green;
- a swallowed `TimeoutError` cost 2 s per token, and the "proof" test used a double instead of a real
  catastrophic regex. The pattern named in the unit, `(a+)+$`, does not even backtrack in the `regex`
  module; `(a|aa)+$` does.

## 7. Approval does not say whether the phase is critical

- **Symptom:** the owner allowed the reviewer to merge non-critical phases. The units mark their
  findings as "crítico" in the text, while `criticality` in the review payload said `normal`.
- **Cause:** `critical` is set only from the `criticos` paths of the config and from the
  `critical` field of the unit's front matter, which the audit units did not fill.
- **Proposed fix:** have `specs check` warn when a unit's text says "crítico" or "critical" and its
  front matter does not set `critical = true`.
