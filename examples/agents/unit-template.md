+++
id = "app-1.1"
title = "Short imperative title of the unit"
kind = "unit"
status = "draft"
lane = "A"
priority = 1
depends_on = []
touches = ["src/module/**", "tests/test_module.py"]
# critical = false
# checks = ["pytest tests/test_module.py -q"]   # run by request_review for this phase
# stack_on = "app-1.0"                          # start from that phase once it is APPROVED
+++

# Unit app-1.1 — <Title>

## Objective
State in 1–2 sentences what problem this unit solves and what the end state looks like.

## Implementation Notes
- Cite exact symbol names (e.g. `OrderHandler.create`), not line numbers.
- Note any edge cases or invariants that must hold.

## Acceptance Criteria
- [ ] Criterion 1
- [ ] Criterion 2

## Verification
```bash
pytest tests/test_module.py -q
```
