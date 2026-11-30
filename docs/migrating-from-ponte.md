# Migrating from `ponte` and from the Portuguese names

Two renames are covered here. The tool went from `ponte` to `bifrost`, and then its public surface (commands, flags,
config keys, JSON output, files) went from Portuguese to English. Everything the tool keeps outside its own code changed
name with it, so each machine and each target repository needs one migration pass.

| What | Before | After |
|---|---|---|
| CLI and MCP launcher | `bin/ponte`, `bin/ponte-server` | `bin/bifrost`, `bin/bifrost-server` |
| State (per machine) | `~/.local/state/ponte/<repo>-<hash>/` | `~/.local/state/bifrost/<repo>-<hash>/` |
| Config directory (in the target repo) | `.ponte/` | `.bifrost/` |
| Plan-table markers | `<!-- ponte:fila:inicio -->` / `fim` | `<!-- bifrost:queue:start -->` / `end` |
| Pre-commit hook signature | `# ponte-hook:` | `# bifrost-hook:` |
| MCP server name | `ponte` (tools `mcp__ponte__*`) | `bifrost` (tools `mcp__bifrost__*`) |
| Environment variables | `PONTE_*` | `BIFROST_*` |

`bifrost migrate` does the mechanical part. It is idempotent, never overwrites data (when the old and the new both
exist it stops at a warning), and `--dry-run` only reports.

The English renames are listed in [Renamed in English](#renamed-in-english) below. Most of them need no action: old
names keep working as input.

## Before you start

- **Close every agent session** that uses the tool on this machine (Claude Code, Gemini, Codex, opencode). A running MCP
  server keeps the state database open, and it is still the old launcher.
- Nothing has to be approved or merged first: phases, reviews and claims travel inside the state database and come back
  exactly as they were.

## Step by step (run on every machine)

### 1. Update the tool

```bash
cd ~/Projects/ponte            # wherever the tool is cloned on this machine
git remote set-url origin git@github.com:raldney/bifrost.git   # the GitHub repo was renamed
git pull                       # brings the rename
uv sync --extra server
```

GitHub redirects the old URL for now, but the redirect breaks if a new repository named `ponte` is ever created under
the same account, so update the remote anyway.

### 2. Fix the command on your PATH

The old symlink points to `bin/ponte`, which no longer exists.

```bash
rm -f ~/.local/bin/ponte ~/.local/bin/ponte-server
ln -s ~/Projects/ponte/bin/bifrost ~/.local/bin/bifrost
bifrost --help                 # confirms the new command answers
```

### 3. Update the target repository first (second machine onwards)

The `.ponte/` → `.bifrost/` rename and the plan markers are committed **once**, from the first machine (step 5). On
every other machine, pull that commit **before** migrating, so the migration does not redo the rename locally:

```bash
cd <target-repo>
git pull
```

On the first machine, skip this step.

**Several machines:** update bifrost on every machine before the next `bifrost sync push`. Snapshots written by the new
version use new `LATEST.json` keys (`version`, `when`, `machine`, `writer`, `file`) that the old version cannot read. The
new version reads old snapshots without problems, so only the older machines are affected, and only until they are
updated.

### 4. Migrate

```bash
cd <target-repo>               # the main checkout, not a phase worktree
bifrost migrate --dry-run      # shows each step, changes nothing
bifrost migrate
```

What each line of the output means:

| Line | What it did |
|---|---|
| `state` | Moved `~/.local/state/ponte/<repo>-<hash>/` to `~/.local/state/bifrost/` (database, sync metadata, server log). An empty new state directory created by accident is kept aside as `<repo>-<hash>.empty-<timestamp>`. |
| `config directory` | Renamed `.ponte/` to `.bifrost/` with `git mv` (staged, not committed). |
| `state.jsonl`, `memory.jsonl` | Renamed the versioned mirror files to their English names (`git mv` when they are tracked). See [Renamed in English](#renamed-in-english) for the exact names. |
| `server log` | Renamed the server log to its English name. |
| `plan markers` | Rewrote the old plan-table markers in tracked files (not staged). |
| `pre-commit hook` | Rewrote a hook that carried the old signature. A hook that is not the tool's is left alone. |
| `<client>: registration` | Registered `bifrost` with the same repository and agent id, then removed `ponte`. If registering fails, the old one is kept. |
| `mentions`, `environment` | Warnings only: see step 6. |

`bifrost migrate` never rewrites config keys in `.bifrost/config.toml`; see step 6.

Markers: `ok` migrated, `--` nothing to do, `!!` warning (read it), `XX` failed (exit code 1).

### 5. Commit the repository changes (first machine only)

```bash
git status                     # .ponte/ -> .bifrost/ staged; plan files modified
git add -A .bifrost docs       # adjust the paths to where your plans live
git commit -m "chore: rename ponte to bifrost"
git push
```

Phase branches already in progress still carry `.ponte/`. They pick up the rename when they take the base branch (merge
or rebase); git follows the directory rename.

### 6. Rewrite what the migration only points at

`bifrost migrate` does not edit your documents, settings or config keys. Go through the files listed under `mentions`
and fix what refers to the tool:

- **Tool names in permissions and prompts**: `mcp__ponte__*` → `mcp__bifrost__*` (`.claude/settings.json`,
  `.claude/settings.local.json`, `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, agent definitions in `.claude/agents/` and
  `~/.claude/agents/`).
- **Commands in docs and scripts**: `ponte status` → `bifrost status`, and so on. Old Portuguese command names and flags
  still work, but scripts should use the new ones (see [Renamed in English](#renamed-in-english)).
- **Environment variables** exported in your shell profile or CI: `PONTE_REPO`, `PONTE_AGENT`, `PONTE_DB`, ... →
  `BIFROST_REPO`, `BIFROST_AGENT`, `BIFROST_DB`, ...
- **Config keys** in `.bifrost/config.toml`: the old keys still read, but `bifrost doctor` warns about each one. Rename
  them by hand, using the table in [Renamed in English](#renamed-in-english). Writing both spellings of one key is an
  error.
- **Comments inside `.bifrost/config.toml`**: cosmetic.

Do **not** change the `destination` value of `[sync]` just because it contains the word `ponte` (for example
`s3://bucket/ponte`). It is the address where the snapshots already live; renaming it without moving the remote data
makes `sync pull` find nothing.

The word also matches unrelated text (it is Portuguese for "bridge"), so some listed files need no change.

### 7. Check

```bash
bifrost doctor                 # no "old names" line, no "config keys" warning; registrations ok
bifrost status                 # the same phases as before
```

Then reopen the agent sessions. Each client must show the `bifrost` server and no `ponte` one.

## Renamed in English

Every name a user, a config file, an agent or a script sees is now English. Each old name is still **accepted as input**
(CLI, config, front matter, seed files, severities, environment variables, file names), so existing documents and
scripts keep working, and `bifrost doctor` warns about the old config keys.

**Exception: JSON output keys.** Output uses only the new names. Agents and scripts that read the JSON from the CLI or
the MCP tools must switch to the new keys.

### CLI

| Old | New |
|---|---|
| `liberar-rodada` | `grant-round` |
| `--forcar` | `--force` (`sync push`/`pull`) |
| `--sem-fetch` | `--no-fetch` (`seed`, `submit`) |
| `--mensagem` | `--message` (`merge`) |
| `--intervalo` | `--interval` (`wait`, `watch`) |
| `--arquivo` | `--file` (`state`) |
| `--reparar` | `--repair` (`doctor`) |
| `--sondar` | `--probe` (`doctor`) |
| `--desde` | `--since` (`watch`) |
| `--uma-vez` | `--once` (`watch`) |
| positional `fase` / `texto` / `caminhos` / `arquivo` | `phase` / `text` / `paths` / `file` (`seed`) |

### Config (`.bifrost/config.toml`)

Old keys are read; `bifrost doctor` warns about them.

| Old key | New key |
|---|---|
| `criticos` | `critical_paths` |
| `branches_protegidas` | `protected_branches` |
| `integrar` | `integration_script` |
| `fichas_glob` | `units_glob` |
| `comum` | `common_rules` |
| `branch_padrao` (group `(?P<fase>...)`) | `branch_pattern` (group `(?P<phase>...)`) |
| `limite_agentes` | `max_agents` |
| `max_rodadas` | `max_rounds` |
| `touches_vazio`: `"recusar"` / `"livre"` | `empty_touches`: `"refuse"` / `"allow"` |
| `[review_gate]` `comandos` / `extensoes` / `{arquivos}` | `commands` / `extensions` / `{files}` |
| `[merge]` `depois` | `after` |
| `[sync]` `destino` / `nome` / `intervalo` / `reter` | `destination` / `name` / `interval` / `keep` |
| `[[specs.proibir_padroes]]` `padrao` / `motivo` | `[[specs.forbidden_patterns]]` `pattern` / `reason` |
| `[specs]` `exigir_caminhos_existentes` | `required_existing_paths` |

### Front matter (plan, unit and spec files)

Old keys are read as aliases; writing a field in both spellings is an error.

| Old | New |
|---|---|
| `titulo` | `title` |
| `depende_de` | `depends_on` |
| `absorve` | `absorbs` |
| `toca` | `touches` |
| `raia` | `lane` |
| `prioridade` | `priority` |
| `dono` | `owner` |
| `critica` | `critical` |
| `plano` | `plan_file` |
| `\| **Estado** \|` row label in spec files | `\| **State** \|` |

Seed JSON (`bifrost seed`): the top-level key `fases` is now `phases` (the old key is still accepted).

### JSON output keys (must be switched)

| Old | New |
|---|---|
| `fila` / `aguardando` / `ativas` / `mescladas` | `queue` / `waiting` / `active` / `merged` |
| `prioridade` / `acao` / `fase` / `achados` / `titulo` / `motivo` | `priority` / `action` / `phase` / `findings` / `title` / `reason` |
| actions `iniciar` / `assumir` / `corrigir` | `start` / `take_over` / `fix` |
| `reaproveitado` / `aviso` | `reused` / `warning` |
| `arquivos` / `criticidade` / `veredito` / `implementado_por` | `files` / `criticality` / `verdict` / `implemented_by` |
| `mensagens` / `confirmado` | `messages` / `confirmed` |
| `assumido_por` | `claimed_by` |
| `achou` / `dados` | `found` / `data` |
| `reviews_pendentes` | `pending_reviews` |
| `agente` / `versao` / `iniciado_em` / `codigo_mudou` / `ferramentas` | `agent` / `version` / `started_at` / `code_changed` / `tools` |
| `conectado_ha_s` / `ultimo_sinal_ha_s` | `connected_for_s` / `last_seen_ago_s` |
| `aprovados` / `devolvidos` / `bloqueados` / `fases` / `mescladas` / `achados` | `approved` / `returned` / `blocked` / `phases` / `merged` / `findings` |
| `devolucoes_por_fase` | `returns_per_phase` |
| `exportadas` / `linhas` | `exported` / `rows` |
| `teto` / `motivo` | `cap` / `reason` |
| `novas` / `atualizadas` / `podadas` / `plano_atualizado` / `indice` | `new` / `updated` / `pruned` / `plan_updated` / `index` |
| `existe` / `remoto` / `divergencia` / `erro` / `ultimo_envio_automatico` | `exists` / `remote` / `divergence` / `error` / `last_automatic_push` |
| `quando` / `apagados` / `aviso` | `when` / `deleted` / `warning` |
| `documentos` / `erros` / `avisos` / `por_regra` | `documents` / `errors` / `warnings` / `by_rule` |
| `nivel` / `caminho` / `campo` / `regra` / `mensagem` | `level` / `path` / `field` / `rule` / `message` |
| `problemas` / `autor` / `bloqueada_por` | `problems` / `author` / `blocked_by` |
| `sem_remoto`, `remoto_mais_novo`, `outra_maquina`, `local_mais_novo`, `iguais`, `remoto_inacessivel` (sync status values) | `no_remote`, `remote_newer`, `other_machine`, `local_newer`, `equal`, `remote_unreachable` |
| `erro` / `aviso` (levels), `ERRO` / `AVISO` (printed) | `error` / `warning`, `ERROR` / `WARNING` |
| `what="fila"` in `wait_for` | `what="queue"` (`fila` is still accepted) |

The `doctor` label `old name (ponte)` is now `old names`. A new `config keys` line lists old config keys.

### Severities

| Old | New |
|---|---|
| `BLOQUEANTE` | `BLOCKER` |
| `IMPORTANTE` | `MAJOR` |
| `MENOR` | `MINOR` |

Input accepts both, including the `"BLOQUEANTE: ..."` prefix of `problem`. Stored rows are not rewritten; they are
normalized when read.

### Environment variables

| Old | New |
|---|---|
| `BIFROST_BATIMENTO_S` | `BIFROST_HEARTBEAT_S` |
| `BIFROST_LOG_ARQUIVO` | `BIFROST_LOG_FILE` |
| `BIFROST_SILENCIO` | `BIFROST_QUIET` |
| `BIFROST_FASE` | `BIFROST_PHASE` (merge hooks) |
| `BIFROST_MERGE_CONFIRMADO` | `BIFROST_MERGE_CONFIRMED` (merge script) |
| `PONTE_*` | `BIFROST_*` |

The old `BIFROST_*` names are read as a fallback. The merge hooks and the legacy integration script receive both spellings.

### Files, markers and snapshot keys

| Old | New |
|---|---|
| `.bifrost/estado.jsonl` | `.bifrost/state.jsonl` |
| `.bifrost/memoria.jsonl` | `.bifrost/memory.jsonl` |
| `servidor.log` | `server.log` |
| `<!-- bifrost:fila:inicio -->` / `<!-- bifrost:fila:fim -->` | `<!-- bifrost:queue:start -->` / `<!-- bifrost:queue:end -->` |
| `<!-- ponte:fila:inicio -->` / `<!-- ponte:fila:fim -->` | `<!-- bifrost:queue:start -->` / `<!-- bifrost:queue:end -->` |
| `state.db.antes-pull-<ts>` | `state.db.before-pull-<ts>` |
| `state.db.vazio-<ts>` | `state.db.empty-<ts>` (written by `bifrost migrate`) |
| `LATEST.json`: `versao`, `quando`, `maquina`, `escritor`, `arquivo` | `version`, `when`, `machine`, `writer`, `file` (readers accept both; old versions cannot read new snapshots) |
| `sync.json` marker: `remoto`, `ultimo_ok`, `tentativa{quando, ok, erro}` | `remote`, `last_ok`, `attempt{when, ok, error}` |

The built-in list of critical files contains both the old and the new `.bifrost/` names, so either one is protected.

### Later cleanups

| Old | New |
|---|---|
| `_comum.md` as the default of `common_rules` | `_common.md`. A units directory that only has `_comum.md` keeps using it; rename the file when convenient. |
| `S3_PREFIXO_CHAVES=dev-<agent>` always in the `env` of `start_phase` | Nothing by default. A repository that needs it writes `[phase_env]` in `.bifrost/config.toml`: `S3_PREFIXO_CHAVES = "dev-{agent}"`. |
| Indexes `idx_reviews_fase`, `idx_edges_destino`, `idx_agents_abertas`, `idx_reviews_um_aberto` | `idx_reviews_phase`, `idx_edges_target`, `idx_agents_open`, `idx_reviews_one_open`. The old ones are dropped the first time the database is opened; nothing to run. |
| State only in `~/.local/state/bifrost` | `$XDG_STATE_HOME/bifrost` when the variable is set. An existing database in `~/.local/state/bifrost` keeps being used until the XDG root has one for the repository. |

`bifrost migrate` renames the mirror files (`state.jsonl`, `memory.jsonl`), the server log and the plan markers. It does
not rewrite config keys: the aliases cover them, and `bifrost doctor` warns about them.

## If something goes off script

| Symptom | Cause | Fix |
|---|---|---|
| `state` says both directories hold phases | A new database was populated before migrating. | Decide which one is right and remove or rename the other directory by hand, then run `bifrost migrate` again. |
| `config directory` says both exist | `.bifrost/` was created (by `git pull` or `bifrost init`) while local files remained in `.ponte/`. | Move what you still need from `.ponte/` into `.bifrost/` and delete `.ponte/`. |
| `<client>: registration` points to another repository | That client keeps one global registration, made for a different repo. | Run `bifrost migrate` in that repository, or `bifrost connect --client <client>` here. |
| `bifrost status` is empty after migrating | The state was not on this machine under the old name. | `bifrost sync pull` (if `[sync]` is configured) or `bifrost state import`. |
| A commit fails with `ponte: not found` | The hook still calls the old launcher. | `bifrost install-hook` (it recognizes and rewrites the old hook). |
| `doctor` shows an `old names` line | Something is still under the old name. | `bifrost migrate`. |
| `doctor` shows a `config keys` warning | `.bifrost/config.toml` still has old keys. | Rename them by hand (see the config table in [Renamed in English](#renamed-in-english)); the old ones keep working meanwhile. |
| `sync pull` or `sync status` fails after a newer machine pushed | An old version cannot read the new `LATEST.json` keys. | Update bifrost on that machine (step 1), then retry. |

## Later, if you also rename the tool's own folder

The hook and the MCP registrations store the absolute path of the launcher. After moving the clone (for example
`~/Projects/ponte` → `~/Projects/bifrost`):

```bash
ln -sf ~/Projects/bifrost/bin/bifrost ~/.local/bin/bifrost
cd <target-repo>
bifrost install-hook           # rewrites the launcher path in the hook
bifrost connect --force        # rewrites the launcher path in the registrations
```

`connect --force` registers the default agent id of each client; pass `--client X --agent ID` for a custom one. The
state does not move: its directory is named after the target repository, not after the tool's folder.
