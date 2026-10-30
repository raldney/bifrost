# Security

## What ponte is (and is not)

ponte is a **coordination gate** for AI coding agents working on the same repository: it hands out
phases, scopes what each agent may touch, routes reviews and verifies merges in git. It is **not a
sandbox** and not an access-control system. It reduces accidents and drift between cooperating
agents; it does not stop a hostile process that runs as your user.

## Threat model

In scope (ponte tries to prevent or surface these):

- An AI agent writing to the repository outside the scope (`touches`) of its phase.
- An agent approving or merging its own work, or touching critical files without a human.
- Prompt injection through text ponte hands to agents (`instructions`, durable memory, plan files):
  treat that text as untrusted input to the agent, not as a security control.

Out of scope (ponte cannot defend against these):

- **An agent with a shell as the same OS user bypasses everything.** It can write the SQLite
  database directly, edit `.ponte/` files, run the CLI, or simulate a terminal.
- **Identity is self-declared.** The agent name comes from `PONTE_AGENT` or `--agent`; there is no
  authentication, so any process can claim any name, including the owner's CLI flags.
- **The SQLite state database is local and unauthenticated** (file permissions only).
- Compromised git remotes, the host machine, or the MCP client itself.

## What ponte guarantees (against cooperating agents)

- **Scope by segment glob:** `touches` is matched with path-segment semantics. `*` and `?` never
  cross `/`; `**` crosses directories (`dir/**` matches everything under `dir/`). No other magic.
- **Criticality:** files matching `criticos` in `.ponte/config.toml` make a review critical. These
  are always critical and cannot be removed by the config: `.ponte/config.toml`,
  `.ponte/estado.jsonl`, `.ponte/memoria.jsonl` and the script named by `integrar`.
- **Reviewer is not the author.**
- **Merges are verified in git**, not taken from the agent's word.
- **Human OK on critical phases:** approving or merging a critical phase requires an interactive
  terminal and the phase id typed by the person. This stops agents that call the CLI without a
  terminal; it does not stop a same-user process that fakes one.
- **Owner-only `ponte merge`:** any phase needs an interactive terminal and the typed phase id
  (`MERGE_NEEDS_OWNER` otherwise), and the script gets `PONTE_MERGE_CONFIRMADO`. This blocks naive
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
