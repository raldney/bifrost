+++
id = "runbook-mcp-client-limits"
title = "MCP tool-call timeouts and environment passing per client"
kind = "runbook"
owner = "raldney"
area = "factory"
plan = "bifrost-software-factory"
created_at = "2026-12-28"
updated_at = "2026-12-28"
+++

# MCP tool-call timeouts and environment passing per client

Unit factory-4a: the measurement behind decision 11 of `docs/plans/software-factory.md`, and the input for the
runner (F3) and for `connect`/`doctor` (factory-4f).

## Summary

| Client | Version | Default tool timeout | Setting (unit, where) | Raised, 660 s call | Maximum |
|---|---|---|---|---|---|
| `claude` | 2.1.357 | not reached: 660 s survived | `MCP_TOOL_TIMEOUT` (ms, client process env) | returned | not measured |
| `codex` | 0.179.0 | 300 s | `mcp_servers.<name>.tool_timeout_sec` (s, per server) | returned | not measured |
| `agy` | 1.6.4 | 180 s | `mcpServers.<name>.timeoutSeconds` (s, per server) | returned | not measured |
| `gemini` | 0.66.0 | not measured (source: 600 s) | `mcpServers.<name>.timeout` (ms, per server; not measured) | not measured | not measured |
| `opencode` | 2.6.7 | not reached: 660 s survived | `mcp.servers.<name>.timeout.execution` (ms, per server) | returned | not measured |

Which of the five variables of F3 reach the server when they are only in the client's process environment:

| Client | `AGENT` | `FAMILY` | `ONLY_PHASE` | `ROLE` | `RUN_TOKEN` | Fixed `env` entry versus process value |
|---|---|---|---|---|---|---|
| `claude` | yes | yes | yes | yes | yes | entry wins |
| `codex` | **no** | **no** | **no** | **no** | **no** | entry wins |
| `codex` with `env_vars` | yes | yes | yes | yes | yes | entry wins |
| `agy` (`--no-server`) | yes | yes | yes | yes | yes | entry wins |
| `gemini` | yes | yes | yes | yes | **no** | entry wins |
| `opencode` (`--standalone`) | yes | yes | yes | yes | yes | entry wins |

(Column names are without the `BIFROST_` prefix.)

## Consequences for F3 and factory-4f

1. **`bifrost connect` writes a fixed `BIFROST_AGENT`, and it wins over the runner's value on every client.** The
   registration has to forward the variable instead:
   - `claude`: `"${BIFROST_AGENT:-claude-1}"` expands (measured, with and without the variable set).
   - `codex`: list the names in `env_vars` and write no `env` entry for them. An interactive session then needs
     another source for its default agent (not measured).
   - `gemini`: `"$BIFROST_RUN_TOKEN"` expands (measured). A fallback syntax was not measured.
   - `opencode`: `"{env:BIFROST_ROLE}"` expands (measured).
   - `agy`: `"${VAR}"` and `"${VAR:-fallback}"` both arrive as literal text; other syntaxes were not measured. Write
     no `BIFROST_AGENT` entry and let it be inherited.
2. **`codex` needs `env_vars`** for all five names, or the fail-closed boundary of F3 stops every run.
3. **`gemini` drops `BIFROST_RUN_TOKEN`** unless the registration names it. Presumably it filters names containing
   `TOKEN`; the filter itself was not inspected.
4. **Timeouts.** `codex` (300 s) and `agy` (180 s) need the per-server setting for any gate longer than that.
5. **Unattended approval.** `codex exec` cancels MCP calls unless
   `mcp_servers.<name>.default_tools_approval_mode="approve"`. `claude -p` was run with `--allowedTools`, and `agy -p`
   with a `permissions.allow` entry `mcp(<server>/<tool>)`.

## Method

- Probe: `tests/manual/slow_mcp_server.py` (`mcp` 2.3.0, Python 3.14.8, Linux 7.3.10). One synchronous tool with no
  progress notification, like `request_review`. It logs its own timestamps and only the five variables.
- Every client ran with the sentinels `BIFROST_AGENT=env-agent`, `BIFROST_FAMILY=env-family`,
  `BIFROST_ONLY_PHASE=env-phase`, `BIFROST_ROLE=env-role`, `BIFROST_RUN_TOKEN=env-token`, a temporary `BIFROST_DB`,
  from an empty scratch directory, with inherited `CLAUDE*`, `MCP_*` and `BIFROST_*` variables unset.
- `<py>` is the venv interpreter with the `server` extra, `<probe>` the probe, `<log>` its log file, and `<prompt>`
  asks for one `probe_sleep` call, no retry, and the raw result or error.
- Times are local, 2026-12-28.

### claude

```bash
claude -p "<prompt>" --model haiku --mcp-config mcp.json --strict-mcp-config \
  --allowedTools mcp__probe__probe_sleep --output-format stream-json --verbose
```

| Case | Setting | Sleep | Observed |
|---|---|---|---|
| default | unset (no `env` in user settings) | 660 s | received 12:35:16.995, finished 12:46:16.995, result returned inline |
| low | `MCP_TOOL_TIMEOUT=10000` | 30 s | `MCP server "probe" tool "probe_sleep" timed out after 10s` |
| raised | `MCP_TOOL_TIMEOUT=1800000` | 660 s | `{"slept": 660.0, ...}` |
| process env only | | 1 s | all five `env-*` values |
| `env: {"BIFROST_AGENT": "reg-agent"}` | | 1 s | `"BIFROST_AGENT": "reg-agent"` |
| `env: {"BIFROST_AGENT": "${BIFROST_AGENT:-claude-1}"}` | | 1 s | `"BIFROST_AGENT": "env-agent"` |
| `env: {"BIFROST_AGENT": "${BIFROST_UNSET_XYZ:-claude-1}"}` | | 1 s | `"BIFROST_AGENT": "claude-1"` |

The long call was not moved to a background task in print mode. Interactive sessions were not measured.

### codex

```bash
codex exec --skip-git-repo-check --json \
  -c 'mcp_servers.probe.command="<py>"' -c 'mcp_servers.probe.args=["<probe>","<log>"]' \
  -c 'mcp_servers.probe.default_tools_approval_mode="approve"' [-c mcp_servers.probe.<key>=<value>] "<prompt>"
```

| Case | `<key>=<value>` | Sleep | Observed |
|---|---|---|---|
| default | none | 660 s | `timed out awaiting tools/call after 300s` |
| low | `tool_timeout_sec=10` | 30 s | `timed out awaiting tools/call after 10s` |
| raised | `tool_timeout_sec=1800` | 660 s | `{"slept": 660.0, ...}`, finished 12:46:19 |
| process env only | none | 660 s | all five `null` in the returned result |
| fixed | `env={BIFROST_AGENT="reg-agent"}` | 1 s | `reg-agent`, the other four `null` |
| forwarded | `env_vars=[<the five names>]` | 1 s | all five `env-*` values |
| both | the fixed entry and `env_vars=["BIFROST_AGENT","BIFROST_ROLE"]` | 1 s | `reg-agent`, `ROLE=env-role`, the rest `null` |
| no approval mode | (the approval `-c` removed) | 2 s | `MCP tool call cancelled: interactive approval is unavailable in exec mode` |

`-c` is marked deprecated in `codex exec --help` and still took effect. The user's `config.toml` was not written.

### agy

`agy` has no per-run server list, so temporary `probe_*` entries were added to `~/.gemini/config/mcp_config.json`
(one per case), and the file was restored afterwards. sha256 before and after:
`73d6e80ce077a0a155e87942334014021474104836f8d6e14992a56e2b667f61`.

```bash
agy --no-server --output-format json --settings '{"permissions":{"allow":["mcp(<server>/probe_sleep)"]}}' -p "<prompt>"
```

| Case | Entry | Sleep | Observed |
|---|---|---|---|
| default | no `timeoutSeconds` | 660 s | `MCP tool call to server "probe_default" timed out after 3m0s: context deadline exceeded` |
| low | `timeoutSeconds: 10` | 30 s | `... "probe_low" timed out after 10s: context deadline exceeded` |
| raised | `timeoutSeconds: 1800` | 660 s | `{"slept": 660.0, ...}`, finished 12:47:37 |
| process env only | | 1 s | all five `env-*` values |
| `env: {"BIFROST_AGENT": "reg-agent"}` | | 1 s | `"BIFROST_AGENT": "reg-agent"` |
| `env: {"BIFROST_AGENT": "${BIFROST_AGENT}"}` | | 1 s | `"BIFROST_AGENT": "${BIFROST_AGENT}"` |
| `env: {"BIFROST_ROLE": "${BIFROST_UNSET_XYZ:-fallback}"}` | | 1 s | `"BIFROST_ROLE": "${BIFROST_UNSET_XYZ:-fallback}"` |

The default shared-server mode (without `--no-server`) was not measured: a running server may hand the MCP
server its own environment instead of the caller's. A runner should pass `--no-server`.

### gemini

```bash
GEMINI_CLI_TRUST_WORKSPACE=true mise x gemini@0.66.0 -- gemini mcp list   # .gemini/settings.json in the scratch dir
```

`gemini -p` stopped with `Please set an Auth method ...`, so **no tool call and no timeout were measured**.
`gemini mcp list` connects to the server, which is how the environment was read:

- no `env` entry: four `env-*` values and `"BIFROST_RUN_TOKEN": null`;
- `env: {"BIFROST_AGENT": "reg-agent", "BIFROST_RUN_TOKEN": "$BIFROST_RUN_TOKEN"}`: `reg-agent` and `env-token`.

The 600 s default is read from the bundle (`MCP_DEFAULT_TIMEOUT_MSEC = 10 * 60 * 1e3`), not observed.

### opencode

```bash
opencode run --standalone --auto --model stub/stub --format json "<prompt>"    # opencode.json in the scratch dir
```

The configured local model was not running, and hosted `opencode/*-free` models were not used, so that no
instruction file of this machine would be sent to a third party. `stub/stub` is a small OpenAI-compatible server on
127.0.0.1 that answers with one call of the `execute` tool, through which `opencode` exposes MCP tools:
`return await tools.probe_env.probe_sleep({seconds: N})`. The tool call, the timeout and the MCP server are real;
only the model is fake.

| Case | `timeout` of the server entry | Sleep | Observed |
|---|---|---|---|
| default | none | 660 s | received 12:59:52.897, finished 13:10:52.900, `{"slept": 660.0, ...}` |
| low | `{"execution": 10000}` | 30 s | `MCP tool "probe_sleep" on server "probe_env" failed: Request timed out`, run ended 13 s after it started |
| raised | `{"execution": 1800000}` | 660 s | `{"slept": 660.0, ...}`, finished 13:10:52.917 |

The timeout cases use the `mcp.servers.<name>` shape. In the flat `mcp.<name>` shape, the same object dropped the
server without a message (`Unknown tool 'probe_env.probe_sleep'`, no probe log).

The environment was read with the flat shape and no model call needed:
`opencode run --standalone --model llamacpp/qwen4-35b-a3b hi` (and `--auto` with the same model for the first
case). The model was unreachable (`provider.transport: ECONNREFUSED`) and the MCP server still started. The
background-service mode (without `--standalone`) was not measured.

## Raw environment received

The `env` object of the probe's `server_started` log line, per case:

```text
# claude, no `env` entry
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# claude, `AGENT=reg-agent` entry
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# claude, `${BIFROST_AGENT:-claude-1}`
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# claude, `${BIFROST_UNSET_XYZ:-claude-1}`
{"BIFROST_AGENT": "claude-1", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# codex, no `env` entry
{"BIFROST_AGENT": null, "BIFROST_FAMILY": null, "BIFROST_ONLY_PHASE": null, "BIFROST_ROLE": null, "BIFROST_RUN_TOKEN": null}
# codex, fixed entry
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": null, "BIFROST_ONLY_PHASE": null, "BIFROST_ROLE": null, "BIFROST_RUN_TOKEN": null}
# codex, `env_vars`
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# codex, fixed entry and `env_vars`
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": null, "BIFROST_ONLY_PHASE": null, "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": null}
# agy, no `env` entry
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# agy, `AGENT=reg-agent` entry
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# agy, expansion attempt
{"BIFROST_AGENT": "${BIFROST_AGENT}", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "${BIFROST_UNSET_XYZ:-fallback}", "BIFROST_RUN_TOKEN": "env-token"}
# gemini, no `env` entry
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": null}
# gemini, explicit entries
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# opencode, no `environment` entry
{"BIFROST_AGENT": "env-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
# opencode, `environment` entries
{"BIFROST_AGENT": "reg-agent", "BIFROST_FAMILY": "env-family", "BIFROST_ONLY_PHASE": "env-phase", "BIFROST_ROLE": "env-role", "BIFROST_RUN_TOKEN": "env-token"}
```

## Verdict on decision 11

The plan sets no number for the gate's total deadline. The reference assumed here is **600 s**: the three checks of
this repository took about 16 s in total on this machine; gates of other repositories were not timed. Every required
client returned a 660 s call, `codex` and `agy` only with their timeout raised. `opencode` returned it too.
`gemini` has no measured timeout, so this verdict does not cover it.

**Verdict: the synchronous gate holds, up to a 600 s deadline, for `claude`, `codex`, `agy` and `opencode`, provided `codex` sets `tool_timeout_sec` and `agy` sets `timeoutSeconds` above it; not measured for `gemini`.**
