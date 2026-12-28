+++
id = "factory-4c"
title = "Read the policy from the base commit"
kind = "unit"
status = "active"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
priority = 2
branch = "feat/factory-4c-base-policy"
depends_on = ["factory-0b"]
touches = [
  "bifrost/config.py",
  "bifrost/policy.py",
  "tests/test_policy.py",
  "tests/test_config.py",
]
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# Unit factory-4c: Read the policy from the base commit

Read `docs/plans/factory/_common.md` first, then F4 "Policy from the base" in `docs/plans/software-factory.md`.

## Goal
A phase, or an uncommitted edit, cannot loosen the rules it is judged by.

## What to build
1. `config.load` splits into reading the file and parsing the text, with the same errors and aliases.
2. New module `bifrost/policy.py`: the config of `origin/<base>`, else of the local `<base>`, else of the main checkout, together with where it came from.
3. Only the reader: factory-4e uses it in the gate and factory-5a in the merge.

## Acceptance criteria
- [ ] An uncommitted edit in the main checkout does not change the result when the base has the file.
- [ ] A base without the file falls back to the main checkout and says so.
- [ ] An invalid file on the base is an error, never a silent default.
- [ ] `config.load` behaves the same for every existing test.
- [ ] The gates of `_common.md` pass, with their output in `request_review(tests=...)`.

## Skills
- Implementer: `tdd-guide`, `safe-refactor`, `python-patterns`.
- Reviewer: `code-reviewer`, `adversarial-reviewer`, `senior-security`.
