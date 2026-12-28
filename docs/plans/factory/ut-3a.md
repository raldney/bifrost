+++
id = "factory-3a"
title = "The [factory] table in the user config"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 2
branch = "feat/factory-3a-factory-config"
depends_on = ["factory-1b", "factory-2d", "factory-4f"]
touches = [
  "bifrost/config.py",
  "bifrost/connect.py",
  "bifrost/factory_config.py",
  "tests/test_factory_config.py",
  "tests/test_config.py",
  "tests/test_connect.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-3a: The [factory] table in the user config

Read `docs/plans/factory/_common.md` first, then F3 in `docs/plans/software-factory.md`.

## Goal
The owner declares, outside any repository, what may run unattended.

## What to build
1. New module `bifrost/factory_config.py` that reads `[factory]`, per repository root, from the file `brain.config.user_config_path()` points to. Keys as listed in F3 "Configuration".
2. Commands are lists of arguments with `{phase}`, `{review}`, `{worktree}` and `{agent}`; an unknown placeholder is an error.
3. A `[factory]` table in `.bifrost/config.toml` is refused with a message that says where it goes. `doctor` warns when the user file can be read by group or others.

## Acceptance criteria
- [ ] No `[factory]` table means the runner is off.
- [ ] A repository cannot set or change any of these keys.
- [ ] A command written as one string is refused.
- [ ] No default command adds a flag that skips permission prompts.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `python-patterns`, `senior-security`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
