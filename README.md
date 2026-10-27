# ponte

Coordena vários agentes de código (Gemini, Claude, Codex…) sobre um repositório git: um **grafo de fases**
(unidades de trabalho com dependências), **reviews** com veredito estruturado e **travas de git** que
impedem entregas erradas. Não chama LLM nenhum: é um banco SQLite mais regras determinísticas que
respondem "o que está destravado agora".

Nasceu do plano `docs/plans/handoff-mcp-server.md` do projeto `extrator-calculos` e foi adaptado ao
fluxo do refactor do compilador PJC (branch de integração, raias, `touches`, limite de agentes).

## Estado

**M1 (núcleo): pronto.** `ponte/core.py`, sem dependência do SDK MCP. Faltam M2 (servidor MCP e CLI) e M3
(seed e registro nos clientes); ver "Próximos passos".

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

## Desenvolvimento

```bash
uv sync
uv run pytest -q            # 26 testes, com repositórios git de verdade em diretório temporário
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

Python 3.14. O núcleo não tem dependências; o servidor MCP usará `mcp==2.3.0` (extra `server`). A API do SDK
mudou na 2.x (`FastMCP` virou `MCPServer`, em `mcp.server.mcpserver`): ler o pacote instalado antes de
escrever a camada do servidor.

## Próximos passos

1. **M2:** servidor MCP (stdio) como casca fina sobre `core`, mais a CLI (`ponte status`, `ponte export`).
2. **M3:** seed das fases do refactor PJC (UT 0.1 e 0.2 como `MERGED`, verificado contra
   `origin/refactor/pjc-compilador`) e registro nos clientes MCP (Claude Code, Gemini).
3. **Depois:** empilhamento de branch, `ESCALAR` após 3 rodadas, `wait_event` curto, perguntas não bloqueantes.
