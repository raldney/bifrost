# Orchestrator & Documentation Guide (`bifrost`)

Use this guide when planning phases, writing unit specs, and syncing the queue.

---

## 1. Writing Units & Specs (`ut-*.md` / `SPEC-*.md`)

- **Front matter**: Use TOML between `+++` lines (see `unit-template.md`).
- **Disjoint `touches` per lane**: Two phases in different lanes can run in parallel **only if** their `touches` globs do not overlap. Keep `touches` tight and explicit.
- **Use `**` for subtrees**: `*` does not cross `/`. Write `src/api/**`, not `src/api/*`, if subdirectories are included.
- **Concrete verification**: Every unit must end with the exact test/lint/typecheck commands that prove it works.
- **Avoid aging anchors**: Do not cite `file.py:123` line numbers or commit SHAs in docs — cite symbol names (`bifrost docs check` warns on stale line anchors and SHAs).
- **Unit checks (`checks`)**: commands `request_review` runs for that phase; their output is stored as evidence.
- **Stacking (`stack_on`)**: names the dependency the phase may start from once it is `APPROVED`.
- **Common rules (`_common.md`)**: Place shared repo rules (test commands, style, git hygiene) in `_common.md` inside the units folder; `plan sync` automatically points every phase's instructions to it.

## 2. Validating & Syncing

```bash
bifrost specs check docs/plans/units                      # cycles, duplicate ids, lane overlaps
bifrost docs check                                        # front matter, broken links, stale anchors
bifrost plan sync docs/plans/units \
  --plan docs/plans/my-plan.md \
  --base-branch main                                      # ALWAYS pass --base-branch if not main
```

> **Warning:** `--base-branch` defaults to `main` and overwrites every phase on each sync. If your integration branch is `develop` or `integration/v2`, always pass `--base-branch`.

## 3. Monitoring & Owner Actions

- **Dashboard & Queue**: Run `bifrost tui` (`d` for Dashboard, `v` for all-projects pulse, `h` to toggle merged/dropped history in Queue).
- **Live event stream**: `bifrost watch --notify` for desktop notifications.
- **Owner-only CLI actions**:
  - `bifrost merge <phase>` (add `--user-ok` for critical phases)
  - `bifrost merge --queue` (every approved non-critical phase; `--batch` checks them together and needs `[merge].checks`)
  - `bifrost reconcile` (phases merged in git and open in the queue; `--apply` records them)
  - `bifrost grant-round <phase> --n 1` (when an implementer hits `max_rounds`)
  - `bifrost reassign <phase> <agent>` (hand a claimed phase to another agent)
  - `bifrost abandon <phase> --reason "..."` (permanently mark `DROPPED`)
