# bifrost: instructions for agents

- Asked to take, continue or review a phase? Follow `docs/agent-howto.md`, starting with `whoami()`, `prime()` and
  `inbox()`. Otherwise, do not take work from the queue.
- Never merge or push. No AI attribution in commits or pull requests.
- Run bifrost from the repository root (`bin/bifrost ...`). From a phase worktree, set `BIFROST_DB` to a temporary file:
  the default is the live queue.
- Checks: the commands under `[merge].checks` in `.bifrost/config.toml`.
- Units: `docs/plans/factory/`. Their common rules: `docs/plans/factory/_common.md`.
