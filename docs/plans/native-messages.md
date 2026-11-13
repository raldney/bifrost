+++
id = "bifrost-native-messages"
title = "Replace the file-based handoff note with native bifrost messages"
kind = "plan"
status = "draft"
owner = "raldney"
area = "messages"
created_at = 2026-11-04
updated_at = 2026-11-04
depends_on = []
+++

# Replace the file-based handoff note with native bifrost messages

## Goal
Agents and the owner exchange messages (question, answer, note, ready notice, correction and authorization) inside
bifrost's `state.db`, with the sender's identity taken from the session, read state confirmed by `ack`, and an
unread-count warning in every tool answer. The `.handoff/` file protocol of the extrator-calculos workspace stops being
necessary. The panel starts showing pending messages per project.

## Current state
- The handoff note is a file protocol outside bifrost and outside git: the `.handoff/` folder (`para-claude`, `para-gemini`,
  `perguntas`, `respostas`, `arquivo`), scripts in `.agent/scripts/` (`handoff.sh`, `perguntar.sh`, `respostas.sh`,
  `aguardar_review.sh`) and rules in `.agent/rules/HANDOFF.md`.
- It is pull-based. `aguardar_review.sh` and `respostas.sh` print the file and move it to `.handoff/arquivo/` at once, with no
  ack. The report `docs/relatorios/2026-10-26-relatorio-execucao-e-colaboracao-claude.md` already flags this as
  "Destructive consumption (no ACK / transaction)".
- `handoff.sh` writes the ready-notice JSON with `id, de, para, tipo, titulo, notas, testes, branch, head, base,
  commits_da_branch, criticidade, arquivos_alterados, criado_em`. The question format (`id, de, tipo, titulo, pergunta,
  assuncao, branch, head, criado_em`) comes from the brief; the script `perguntar.sh` was not read.
- Answers live in `.handoff/respostas/*.md`, written by each agent. The workspace's `GEMINI.md` requires "authorization
  recorded in `.handoff/respostas/`" for `git push`, merge, `UPDATE_GOLDEN`, `--regerar`, database, S3, STG and PRD.
- In bifrost, the verdict lives in the database: `submit_review`, `inbox` (returns `{"messages": [...]}` of verdicts) and
  `ack`. Reading does not delete; only `ack` marks. There is nowhere to attach a note or a correction to a closed review.
- The schema is in `bifrost/core.py`, with `CREATE TABLE IF NOT EXISTS` for `phases, edges, reviews, agents, events`. New
  columns go through the migration helper (it probes `PRAGMA table_info` and runs `ALTER TABLE`). `memories` is created
  separately in `bifrost/memory.py`.
- `bifrost/state_mirror.py` exports `phases`, `edges` and `reviews` to `.bifrost/state.jsonl` and imports with
  `INSERT OR IGNORE` (additive). `bifrost/memory.py` mirrors the memory to `.bifrost/memory.jsonl`, with a content-based id
  and tombstones.
- Sync (`bifrost/sync.py`) sends a snapshot of the whole database, so a new table travels with no change.
- The MCP server (`bifrost/server.py`) reads `BIFROST_REPO` and `BIFROST_AGENT` from the environment. Every tool goes
  through a wrapper (`_with_log`) that, when the code has changed, applies `_warn`: a dict gains the key `warning`, a text
  answer gains a note.
- The CLI has `bifrost wait --reviews|--inbox AGENT|--ready AGENT` (polling, exit 0 when found, 2 on timeout),
  `bifrost watch --notify` (events from the `events` table), `bifrost grant-round` and `bifrost merge`.
  `_interactive_terminal` requires stdin and stdout to be a TTY and a `y` at the prompt; its text says it is not a security
  boundary against someone running as the same OS user.

## Proposed decisions

### D1. `messages` table in `state.db`
Fields:
- `id` TEXT primary key, generated (time plus randomness).
- `sender` TEXT: always `BIFROST_AGENT`, or `owner` only from an interactive terminal.
- `recipient` TEXT: an agent id (`claude-1`), a role (`reviewer`, `implementer`) or `owner`.
- `kind` with CHECK: `question`, `answer`, `note`, `ready`, `correction`, `authorization`.
- `subject` (up to 200 characters) and `body` (up to 8 KiB).
- `phase_id` and `review_id`, optional and with foreign keys. If only `review_id` is given, the phase is derived from it.
- `reply_to`, optional.
- `assumption` TEXT and `blocking` INTEGER, for a question that does not block.
- `payload` TEXT JSON (the fields of an imported `ready`: branch, head, tests, files).
- `scope` TEXT JSON and `expires_at` REAL, only for `authorization`.
- `origin` with CHECK: `session`, `terminal` or `import`. `origin_ref` TEXT UNIQUE when `origin = import`.
- `status` with CHECK: `unread`, `read`, `acked`.
- `created_at`, `read_at`, `acked_at`.

Indexes: `(recipient, status)` partial, `WHERE status <> 'acked'`, and `(review_id)`.

Schema evolution: the new table enters the schema with `CREATE TABLE IF NOT EXISTS`, which does not alter an existing
database. Future columns follow the migration helper's pattern. An old bifrost that opens a new database ignores the table.
- Rejected: `PRAGMA user_version` with numbered migrations (it breaks the current pattern for one table).
- Rejected: reusing `events` as the message inbox (it is an audit trail with no read state).

### D2. No `.bifrost/messages.jsonl` in the first version
- The S3 sync already carries messages, because it sends the whole database.
- `bifrost state export/import` does not carry messages in v1. Whoever resumes from `state.jsonl` loses only the conversation
  history.
- Rejected: versioned JSONL. A message is an ephemeral conversation, has no content-based id; versioning it in git exposes
  the body (possibly a secret), causes merge conflicts over `unread`/`acked`, and opens a path to forging `authorization` by
  editing the file.
- Open: a read-only `bifrost messages export`, outside git and without `authorization`.

### D3. Delivery and visibility
New MCP tools, without changing `inbox`:
- `send_message(to, kind, subject, body, phase?, review?, reply_to?, assumption?, blocking?)`. Refuses `kind =
  authorization` and sender `owner`.
- `read_messages(status?, phase?, review?)`. Returns the body, marks `unread` as `read`, and returns `untrusted: true`.
- `ack_message(id)`.

`inbox` stays intact: changing its shape would break `tests/test_contrato_mcp.py` and the `outputSchema` (tests not run).
Two inboxes with different `ack` semantics is an accepted cost; unifying them stays open.

Unread warning:
- A second step in the `_with_log` wrapper, next to `_warn`, adds `unread_messages` (count, id and age of the oldest) to every
  dict return, and a note line to every text return, for the session's `BIFROST_AGENT`.
- The warning carries only the count, ids, sender, `kind` and age. Never subject or body (third-party text).
- Returns that are neither dict nor text do not carry the warning (which ones: to be confirmed).
- The warning is read through a read-only connection and an indexed query, without renewing any claim.
- `prime` gains a "Pending messages" section, with id, `kind`, sender and age; the subject appears between "untrusted text"
  markers.
- `core.status` gains, additively, the unread count per agent and the age of the oldest.
- `bifrost wait` gains `--messages AGENT`, modelled on `--inbox`. `bifrost watch --notify` starts notifying `message` events.

Honest limit:
- MCP is request and response. No MCP mechanism wakes an idle agent.
- What it does give: the agent sees the message on its next call to any bifrost tool, in `prime` when it opens the session,
  and through a background `bifrost wait --messages` (works for Claude Code; not confirmed for Antigravity).
- What it does not give: delivery to an agent that calls no tool and has no pending `wait`. The message stays `unread`, the
  panel shows its age, and `watch --notify` alerts the owner.

### D4. Owner authorization
- `bifrost authorize` only works with an interactive TTY (it reuses `_interactive_terminal`), shows the text and asks `y/N`.
- It writes `kind = authorization`, `sender = owner`, `origin = terminal`, with `scope` and `expires_at`.
- `scope` is `{action, phase?, target?, uses}`; `action` from a closed list: `regen`, `push`, `merge`, `golden`, `database`,
  `s3`, `stg`, `prd`, `grant-round`, `other`.
- Default validity 24 h, maximum 7 days; `uses` defaults to 1.
- No MCP tool creates an authorization. Agents query it with `authorizations(action, phase?)`, read-only. Use is recorded
  with `ack_message`, which decrements the uses and writes an event. Without an active authorization, it fails closed.
- Honest limit: the same OS user can still write to SQLite directly; this is not a security boundary (like `--user-ok`). The
  gain is removing the accidental path and the MCP path, and making `origin` and `sender` auditable.
- Rejected: HMAC (the key would sit in a file the agent can also read).
- An imported answer (`origin = import`) never counts as an authorization.

### D5. Attaching to a closed review and granting a round
- `correction`, `question` and `note` carry a `review_id`. The `reviews` row is immutable.
- `correction` only from the reviewer of that review (`claimed_by`) or the owner; `question` and `note` from any agent.
- `grant-round`: the agent sends a `question` with `phase_id`; the owner answers with `bifrost answer <id> --grant N`, which in
  one transaction calls `core.grant_round` and writes the `answer` and an `authorization` (`action = grant-round`). The
  command `bifrost grant-round` stays and also writes the message.
- Whether `bifrost grant-round` requires a TTY today: not confirmed. The proposal is to require it.

### D6. Migrating the handoff notes
- `bifrost messages import-handoff <.handoff folder>`: read-only on the source, `--apply` to write (the default is a dry run).
  Idempotent by `origin_ref` (the file name).
- Mappings: `perguntas/*.json` becomes `question`; `para-claude/*.json` becomes `ready` (the rest goes into `payload`);
  `respostas/*.md` becomes `answer`. Nothing imported becomes `authorization`. The formats of `perguntar.sh` and of
  `respostas/*.md` are to be confirmed in M6.
- The sender `gemini`/`claude` in the JSON versus `BIFROST_AGENT` (`gemini-1`/`claude-1`): a configurable map.
- Coexistence for 2 to 3 working days; then the scripts become wrappers around the CLI and `.handoff/` is frozen; removal
  the following week.
- Workspace edits: `GEMINI.md` and `.agent/rules/HANDOFF.md` tell agents to use `send_message`, `read_messages`,
  `ack_message` and `authorizations`; `docs/agentes-por-etapa.md` gets one line.

### D7. Security and abuse
- The sender comes from `BIFROST_AGENT`; no parameter chooses `sender`. `owner` is reserved.
- `body` up to 8 KiB, `subject` up to 200; control characters removed; `kind` and `recipient` validated. Limits: 50 unread
  messages per sender-recipient pair and 200 in total.
- Nothing in the body is executed or used as a path or command. A message is data, never an instruction: every read returns
  `untrusted: true`. The rule goes into the workspace's `GEMINI.md` and `CLAUDE.md`.
- The panel escapes all HTML from bodies and subjects.

### D8. Panel
- The `overview` (U4 of the panel) carries, per project, `messages: {unread, oldest_s, per_recipient,
  active_authorizations}`.
- Pending badge, age of the oldest, and a link to the review or phase; the body only in the detail view, escaped.
- Read-only: to reply, it shows the `bifrost answer` command with a copy button.
- Database opened read-only; a project without `.bifrost/` shows "no messages" and does not create a database.

## Out of scope
- Real-time chat, streaming, "typing".
- Notifications outside the machine (e-mail, Slack, push).
- Encryption of bodies or of the database.
- Delivery to an idle agent (an MCP limit).
- Messages versioned in git.
- Strong authentication of the owner against the same OS user.
- Replying to messages from the panel.

## Units

| Unit | What it delivers | Files | Depends on | Estimate |
|---|---|---|---|---|
| M1 | `messages` table, core (`send`, `read`, `ack`, validations, limits) | `bifrost/core.py`, new `bifrost/messages.py`, `tests/test_messages.py` | none | 0.5 to 1 day |
| M2 | `send_message`, `read_messages`, `ack_message` and the warning in every answer | `bifrost/server.py`, `tests/test_server.py`, `tests/test_contrato_mcp.py` | M1 | 1 day |
| M3 | `prime` with pending messages, `status` with a count, `wait --messages`, an event and `watch --notify` | `bifrost/memory.py`, `bifrost/core.py`, `bifrost/cli.py` | M1 | 0.5 day |
| M4 | `bifrost authorize` (TTY), `authorizations`, use through `ack_message` | `bifrost/cli.py`, `bifrost/messages.py`, `bifrost/server.py` | M1, M2 | 1 day |
| M5 | Attachment to a closed review and `grant-round` as a message | `bifrost/core.py`, `bifrost/cli.py`, `bifrost/messages.py` | M1, M4 | 1 day |
| M6 | `import-handoff` importer | `bifrost/messages.py`, `bifrost/cli.py` | M1 | 0.5 to 1 day |
| M7 | Workspace migration: wrappers, `GEMINI.md`, `HANDOFF.md`, `docs/agentes-por-etapa.md` | extrator-calculos workspace | M2, M4, M5, M6 | 0.5 day |
| M8 | Panel shows messages | `bifrost/panel/`, `overview` | M1, M3, U1 and U4 of the panel | 0.5 to 1 day |
| M9 | bifrost README (messages section) | `README.md` | M2 to M5 | 0.25 day |

Total: about 5.5 to 7.5 agent-days (an unmeasured estimate).

Order across the tracks:
- M1 and U1 of the panel run in parallel (different files).
- `bifrost/cli.py` and `bifrost/server.py` are touched by M2 to M6 and by U1, U4 and U5 of the panel: serialize per file.
- M8 waits for `overview` (U4 of the panel) and M1. U2, U3 and U6 of the panel do not depend on messages.

Acceptance criteria per unit:
- M1: opening an existing database creates `messages` without touching the other tables; a body over 8 KiB and an invalid
  `kind` are refused; the 51st unread message from the same sender to the same recipient is refused; reading changes `unread`
  to `read` without deleting; only `ack` marks `acked`.
- M2: the sender is always `BIFROST_AGENT`; `kind = authorization` and sender `owner` fail; every dict and text answer gets
  the warning when there is an unread message and does not when there is none; the warning contains no subject or body;
  `read_messages` returns `untrusted: true`; `pyright` strict and `ruff` clean.
- M3: `prime` lists pending messages without bodies; `status` carries the additive count; `wait --messages A` exits 0 when a
  message arrives and 2 on timeout, without changing `read`; `watch --notify` notifies a `message` event.
- M4: without a TTY, `bifrost authorize` fails with the same message as `merge`; `authorizations` does not return an expired
  one and does not spend it; no MCP tool creates an `authorization`; an imported answer never appears in `authorizations`.
- M5: a `correction` from someone other than the reviewer is refused; the `reviews` row does not change; `bifrost answer
  --grant 1` raises the cap and writes `answer` and `authorization` in the same transaction, and a failure undoes both.
- M6: running it twice imports once; the dry run writes nothing; the source does not change (the folder hash stays the same).
- M7: `GEMINI.md` and `HANDOFF.md` no longer cite `.handoff/` as a channel; each wrapper calls the CLI and announces the
  deprecation.
- M8: `overview` shows messages per project; a body with `<script>` appears escaped; a project without `.bifrost/` does not
  create a database.

Smallest useful first step: M1 plus M2. An agent can already send and read messages and see the warning in every answer,
without touching the CLI.

## Acceptance criteria
1. Agent A sends a question to B; the next answer of any tool from B carries the warning (test of M2).
2. Reading does not delete: the message stays pending until `ack_message` (test of M1).
3. An `authorization` is only created from an interactive terminal and disappears after its validity (tests of M4).
4. A correction to a closed review appears linked to the review without changing the verdict (test of M5).
5. The importer reproduces the workspace's current notes without touching the source (test of M6).
6. The panel shows pending messages per project and the age of the oldest (test of M8).
7. A message body is never executed nor rendered as HTML (tests of M2 and M8).

## Risks and open decisions

| Item | Impact | Mitigation or question |
|---|---|---|
| An idle agent sees nothing | high | Document the limit; `wait --messages` in the background; `watch --notify` for the owner. Confirm on Antigravity |
| The warning in every answer becomes noise | medium | Only count, id and age; no body |
| The same OS user forges an `authorization` in SQLite | medium | Same limit as `--user-ok`; audit by `origin` and `sender` |
| Does `bifrost grant-round` require a TTY today? | medium | Not confirmed; the owner decides whether to require it |
| Two inboxes (verdict `inbox` and `read_messages`) | low | Accepted in v1; unify with a stable contract |
| Messages outside `state.jsonl` | medium | History is lost when resuming from the file; the owner decides on `messages export` |
| Sender `gemini` in the note versus `gemini-1` | low | Configurable map in the importer |
| Prompt injection through the body | high | `untrusted: true`, fixed text, no execution, size limit |
| Conflicts in `cli.py` and `server.py` with the panel | medium | Serialize per file |

## Not verified by the planning
- `tests/test_contrato_mcp.py`, `tests/test_contrato_json.py` and `tests/test_server.py` were not read (the keys of `status`,
  extra key in the returns).
- Which MCP tools return neither a dict nor text.
- Whether `bifrost grant-round` requires a TTY today.
- The content of `perguntar.sh`, `respostas.sh` and the format of `respostas/*.md`.
- Whether Antigravity wakes the session when a background command ends.

## How to resume
1. Create the worktree: `git worktree add ../bifrost-messages -b feat/messages main`.
2. Start with M1, with a red test first in `tests/test_messages.py`.
3. Run `uv run pytest -q`, `uv run pyright` and `uv run ruff check bifrost tests`.
4. Before M2, read `tests/test_contrato_mcp.py` to see what fixes the shape of the returns.
