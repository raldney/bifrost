# ponte

Coordena vários agentes de código (Gemini, Claude, Codex…) sobre um repositório git: um **grafo de fases**
(unidades de trabalho com dependências), **reviews** com veredito estruturado e **travas de git** que
impedem entregas erradas. Não chama LLM nenhum: é um banco SQLite mais regras determinísticas que
respondem "o que está destravado agora".

Nasceu do plano `docs/plans/handoff-mcp-server.md` do projeto `extrator-calculos` e foi adaptado ao
fluxo do refactor do compilador PJC (branch de integração, raias, `touches`, limite de agentes).

## Estado

**M1 (núcleo) e M2 (servidor MCP e CLI): prontos.** O seed do refactor PJC existe em
`seeds/pjc-refactor.json` (22 fases) e já foi aplicado ao banco local. Falta só registrar o servidor nos clientes
(M3, depende do OK do dono da configuração); ver "Registro".

## Modelo

- **Fase** (`phases`): id, instruções, `base_branch` (a branch de integração, não a `staging`), `lane`
  (raia), `touches` (arquivos permitidos), prioridade, `critical`. O **status é derivado**, nunca gravado:
  `OPEN → IN_PROGRESS → IN_REVIEW → (CHANGES_REQUESTED | BLOCKED) → MERGED`, e `ABANDONED` quando a
  reserva (30 min, renovada a cada chamada do agente) vence.
- **Aresta**: `from_id` bloqueia `to_id`. Uma fase só destrava quando todas as dependências estão `MERGED`.
  Ciclos são recusados.
- **Review**: o autor pede (`request_review`), outro agente assume (`claim_review`, atômico, nunca o autor)
  e decide (`submit_review`): `merged`, `changes_requested` (com `findings` estruturados) ou `blocked`.
- Estado em `~/.local/state/ponte/<repo>/state.db`, fora do repositório.

## Travas

| Trava | Onde |
|---|---|
| Duas fases da mesma raia, ou com `touches` sobrepostos, não rodam juntas; no máximo 3 agentes ao mesmo tempo | `ready_work`, `start_phase` |
| Árvore suja, 0 commits sobre a base, branch protegido/de integração, arquivo fora de `touches` | `request_review` |
| `merged` só se o head da fase já for ancestral de `origin/<base_branch da fase>` | `submit_review` |
| Caminho crítico (`backend/migrations/`, `.github/workflows/`, `Dockerfile`, `backend/server.py`) exige `user_ok` | `submit_review` |
| O revisor não pode ser o autor | `claim_review` |
| A mensagem do revisor só some após o `ack` | `inbox` / `ack` |

`start_phase` cria o worktree em `<repo>/.claude/worktrees/<branch>` a partir da base da fase e devolve as
variáveis de isolamento (`PONTE_AGENT`, `S3_PREFIXO_CHAVES=dev-<agente>`).

## Uso

**Servidor MCP** (`python -m ponte.server`, stdio). Configuração pelo ambiente do cliente, uma por agente:

| Variável | Para quê |
|---|---|
| `PONTE_REPO` | repositório alvo (obrigatória) |
| `PONTE_AGENT` | id do agente, por exemplo `gemini-1`, `claude-1` (obrigatória) |
| `PONTE_DB` | banco (padrão `~/.local/state/ponte/<repo>/state.db`) |
| `PONTE_ADMIN` | `1` expõe também `upsert_phase`, para quem cadastra fases |

Ferramentas: `ready_work`, `start_phase`, `request_review`, `list_pending`, `claim_review`,
`submit_review`, `inbox`, `ack`, `status`. O `user_ok` do merge de fase crítica **não** é um parâmetro MCP: um
agente não pode se autorizar. Quem dá o ok é o usuário, pela CLI.

**CLI** (`uv run python -m ponte --repo <repo> ...`): `status`, `pending`, `seed <json>`, `export [--out]`,
`claim`, `submit [--user-ok]`.

`ready_work` entrega só o que cabe agora: uma fase por raia e no máximo as vagas que sobram do limite de 3
agentes; o resto aparece em `aguardando`, com o motivo.

## Registro nos clientes (ainda não aplicado)

Claude Code (`.mcp.json` do projeto alvo, ou `claude mcp add`):

```json
{"mcpServers": {"ponte": {
  "command": "uv",
  "args": ["--directory", "/home/raldney/Projects/ponte", "run", "--extra", "server",
           "python", "-m", "ponte.server"],
  "env": {"PONTE_REPO": "/home/raldney/Projects/extrator-calculos", "PONTE_AGENT": "claude-1"}
}}}
```

Gemini CLI (`~/.gemini/settings.json`): o mesmo bloco `mcpServers`, com `PONTE_AGENT` próprio (`gemini-1`).

## Particularidades do SDK 2.x

- A API é `from mcp.server.mcpserver import MCPServer` (a 1.x chamava `FastMCP`).
- Uma exceção comum numa ferramenta chega ao cliente só como "Error executing tool ...": a mensagem some.
  Por isso `server._estado` converte `ErroPonte` em `ToolError`, que o SDK repassa com o texto. Há teste.

## Desenvolvimento

```bash
uv sync --extra server
uv run pytest -q            # 46 testes: git de verdade, CLI e o servidor por stdio com cliente MCP
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

Python 3.14. O núcleo não tem dependências; o servidor MCP usará `mcp==2.3.0` (extra `server`). A API do SDK
mudou na 2.x (`FastMCP` virou `MCPServer`, em `mcp.server.mcpserver`): ler o pacote instalado antes de
escrever a camada do servidor.

## Próximos passos

1. **M3:** registrar o servidor no Claude Code e no Gemini (depende do OK do dono da configuração) e rodar a
   onda 1 do refactor PJC por aqui.
2. **Depois:** empilhamento de branch, `ESCALAR` após 3 rodadas, `wait_event` curto, perguntas não
   bloqueantes, fila de merge (rebase + `make check` antes de cada merge).
