# Security

## What bifrost is (and is not)

bifrost is a **coordination gate** for AI coding agents working on the same repository: it hands out
phases, scopes what each agent may touch, routes reviews and verifies merges in git. It is **not a
sandbox** and not an access-control system. It reduces accidents and drift between cooperating
agents; it does not stop a hostile process that runs as your user.

## Threat model

In scope (bifrost tries to prevent or surface these):

- An AI agent writing to the repository outside the scope (`touches`) of its phase.
- An agent approving or merging its own work, or merging critical files without a human.
- Prompt injection through text bifrost hands to agents (`instructions`, durable memory, plan files):
  treat that text as untrusted input to the agent, not as a security control.

Out of scope (bifrost cannot defend against these):

- **An agent with a shell as the same OS user bypasses everything.** It can write the SQLite
  database directly, edit `.bifrost/` files, run the CLI, or simulate a terminal.
- **Identity is self-declared.** The agent name comes from `BIFROST_AGENT` or `--agent`; there is no
  authentication, so any process can claim any name, including the owner's CLI flags.
- **The SQLite state database is local and unauthenticated** (file permissions only).
- Compromised git remotes, the host machine, or the MCP client itself.

## What bifrost guarantees (against cooperating agents)

- **Scope by segment glob:** `touches` is matched with path-segment semantics. `*` and `?` never
  cross `/`; `**` crosses directories (`dir/**` matches everything under `dir/`). No other magic.
- **Criticality:** files matching `critical_paths` in `.bifrost/config.toml` make a review critical. These
  are always critical and cannot be removed by the config: `.bifrost/config.toml`,
  `.bifrost/state.jsonl`, `.bifrost/memory.jsonl` and the script named by `integration_script`.
- **Reviewer is not the author** of any round of the phase.
- **The phase cannot change its own checks:** the review gate, `critical_paths` and the merge checks are read
  from the base branch of the repository the server was started for, never from another clone.
- **A limited run stays in its phase and role** (`BIFROST_ONLY_PHASE`, `BIFROST_ROLE`), in the MCP server only:
  an agent with a shell can still call the CLI.
- **Merges are verified in git**, not taken from the agent's word.
- **Human OK on critical phases:** merging a critical phase, or recording its merge, requires an interactive
  terminal and a `y` answered by the person at the prompt. An agent may still approve its review. This stops agents that call the CLI without a
  terminal; it does not stop a same-user process that fakes one.
- **Owner-only `bifrost merge`:** any phase needs an interactive terminal and a `y` at the prompt
  (`MERGE_NEEDS_OWNER` otherwise), and a legacy integration script gets `BIFROST_MERGE_CONFIRMED`. This blocks naive
  automation, not a same-user process that sets the variable or runs `git merge` itself.

## Known limit: self-declared identity

Because identity is self-declared, "reviewer is not the author" only holds for honest agents. A
future hardening would issue one secret token per agent, stored outside the agents' reach and
checked by the server on every call, so a name cannot be claimed without its token. Even then, an
agent with a same-user shell could read the token; real isolation needs a sandbox or a separate OS
user for the agents.

## Reporting a vulnerability

Please open a private security advisory on the repository. Do not file public issues for
vulnerabilities.

## Supported versions

Only the latest release receives security fixes.
