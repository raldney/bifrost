# ponte

Coordena vários agentes de código (Gemini, Claude, Codex…) sobre um repositório git. Cada agente pega uma
**fase** (unidade de trabalho) num branch e worktree próprios, entrega com **review** estruturado, e o ponte
**trava** o que não pode acontecer: duas fases na mesma raia, arquivo fora do escopo, árvore suja, merge que
não está de fato no git. Não chama LLM nenhum: é um banco SQLite mais regras determinísticas que respondem
"o que está destravado agora".

Nasceu do plano `docs/plans/handoff-mcp-server.md` do `extrator-calculos` e foi adaptado ao refactor do
compilador PJC (branch de integração, raias, escopo por fase, limite de agentes).

## Sumário

1. [Como funciona, em uma figura](#1-como-funciona-em-uma-figura)
2. [Instalação](#2-instalação)
3. [Cadastrar as fases (seed)](#3-cadastrar-as-fases-seed)
4. [Registrar o servidor nos clientes](#4-registrar-o-servidor-nos-clientes)
5. [Teste de fumaça](#5-teste-de-fumaça)
6. [Passo a passo de uma fase, de ponta a ponta](#6-passo-a-passo-de-uma-fase-de-ponta-a-ponta)
7. [Operação do dia a dia](#7-operação-do-dia-a-dia)
8. [Referência](#8-referência)
9. [Solução de problemas](#9-solução-de-problemas)
10. [Limitações conhecidas](#10-limitações-conhecidas)
11. [Desenvolvimento](#11-desenvolvimento)

---

## 1. Como funciona, em uma figura

Quatro papéis. Os dois primeiros são agentes; os outros dois são você.

| Papel | Quem | O que faz |
|---|---|---|
| **Implementador** | Gemini (`gemini-1`) | `ready_work` → `start_phase` → trabalha → `request_review` → lê o `inbox` |
| **Revisor** | Claude (`claude-1`) | `list_pending` → `claim_review` → `submit_review` |
| **Dono** | você | faz o **merge** do branch da fase na branch de integração e dá o `--user-ok` em fase crítica |
| **Orquestrador** | você ou um agente | cadastra fases (seed) e acompanha (`status`) |

```
 Gemini                         ponte (banco + git)                        Claude
   │  ready_work ───────────────▶ fila: o que está destravado                │
   │  start_phase(0.4) ─────────▶ reserva + worktree + branch                 │
   │  ...trabalha, commita...                                                 │
   │  request_review ───────────▶ confere: árvore limpa, commits, escopo      │
   │                             review PENDING ───────────────▶ list_pending │
   │                                                            claim_review  │
   │                                                            submit_review │
   │  inbox ◀──────── veredito: merged | changes_requested | blocked ─────────┘
   │  ack
 você: git merge --no-ff feat/pjc-0-4  →  branch de integração  →  o ponte confere no git e marca MERGED
```

O estado fica em `~/.local/state/ponte/<nome-do-repo>/state.db`, fora de qualquer repositório, igual para todos
os worktrees. Cada **fase** tem: instruções, `base_branch` (a branch de integração, não a `staging`), raia
(`lane`), escopo (`touches`), prioridade, dependências. O **status é derivado**, nunca gravado:

```
OPEN → IN_PROGRESS → IN_REVIEW → CHANGES_REQUESTED | BLOCKED | MERGED
                 └─ ABANDONED (a reserva de 30 min venceu sem o agente dar sinal)
```

---

## 2. Instalação

**Pré-requisitos:** `git`, [`uv`](https://docs.astral.sh/uv/) e Python 3.14 (o `uv` baixa se faltar). O
repositório alvo precisa ter `origin` configurado e a branch de integração criada e publicada.

```bash
cd ~/Projects/ponte
uv sync --extra server          # instala o núcleo e o SDK MCP (mcp==2.3.0)
uv run pytest -q                # 46 passando = instalação saudável
```

O lançador `bin/ponte-server` é o que os clientes MCP executam. Ele roda de qualquer diretório e não precisa de
ambiente virtual ativado. Confira que é executável:

```bash
ls -l ~/Projects/ponte/bin/ponte-server    # deve ter o x
```

---

## 3. Cadastrar as fases (seed)

As fases vêm de um JSON. O do refactor PJC está em `seeds/pjc-refactor.json` (22 fases).

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos seed seeds/pjc-refactor.json
```

O seed é **idempotente** (pode rodar de novo; o estado das fases não é perdido) e **verifica no git** as fases que
trazem `merged_sha`: se o SHA não for ancestral da branch de integração, o seed recusa. Confira:

```bash
uv run python -m ponte --repo ~/Projects/extrator-calculos status
# "mescladas": "3/22"  → 0.1, 0.2 e 0.5 já estão na branch de integração
```

Formato de uma fase no JSON (os campos opcionais podem faltar):

```json
{"id": "pjc-0.4", "plan": "pjc", "phase": "0.4", "slug": "comparador", "title": "UT 0.4: comparador",
 "instructions": "Siga docs/plans/prompts/ut-0-4.md ...",
 "base_branch": "refactor/pjc-compilador",
 "branch": "feat/pjc-0-4", "plan_path": "docs/plans/....md",
 "priority": 1, "critical": false, "lane": "A",
 "touches": ["backend/scripts/pjecalc_local/comparador.py"],
 "blocked_by": ["pjc-0.2"], "merged_sha": "<sha já mesclado>"}
```

- `branch` padrão: `feat/<plan>-<phase>` com pontos virando hífen (`pjc` + `0.4` → `feat/pjc-0-4`).
- `touches`: padrões de arquivo (estilo shell) que a fase pode alterar. Vazio = sem restrição e sem detecção de
  disputa de arquivos.
- `blocked_by`: ids das fases que precisam estar `MERGED` antes. Ciclos são recusados.
- `priority`: 1 primeiro, 3 por último.

---

## 4. Registrar o servidor nos clientes

Cada agente ganha **o seu** registro, com **um `PONTE_AGENT` diferente**. O id é como o ponte sabe quem reservou
a fase e quem pode revisar.

### 4.1 Claude Code (revisor)

Escopo `local` (padrão): vale só para você neste projeto e **não** entra no repositório.

```bash
cd ~/Projects/extrator-calculos
claude mcp add ponte \
  -e PONTE_REPO=/home/raldney/Projects/extrator-calculos \
  -e PONTE_AGENT=claude-1 \
  -- /home/raldney/Projects/ponte/bin/ponte-server
claude mcp list                 # ponte deve aparecer conectado
```

Dentro de uma sessão do Claude Code, `/mcp` mostra o servidor e as ferramentas (`mcp__ponte__ready_work` etc.).
Não use `-s project`: isso gravaria caminhos da sua máquina num `.mcp.json` versionado.

### 4.2 Gemini CLI (implementador)

```bash
gemini mcp add ponte /home/raldney/Projects/ponte/bin/ponte-server \
  -s user \
  -e PONTE_REPO=/home/raldney/Projects/extrator-calculos \
  -e PONTE_AGENT=gemini-1
gemini mcp list                 # ponte deve aparecer
```

`-s user` grava em `~/.gemini/settings.json` (o padrão do Gemini, `project`, grava na pasta atual). Duas opções
úteis do `gemini mcp add`: `--timeout <ms>` se a primeira chamada demorar (o `uv` pode sincronizar dependências), e
`--trust` para o Gemini não pedir confirmação a cada ferramenta (só use se quiser autonomia total: todas as
travas continuam valendo, mas a confirmação humana some).

### 4.3 Codex ou outro cliente MCP

Qualquer cliente MCP por stdio serve: comando `/home/raldney/Projects/ponte/bin/ponte-server`, sem argumentos,
com as variáveis `PONTE_REPO` e `PONTE_AGENT` no ambiente (e `PONTE_AGENT` próprio, por exemplo `codex-1`).

### 4.4 Variáveis de ambiente

| Variável | Para quê |
|---|---|
| `PONTE_REPO` | repositório alvo. **Obrigatória.** |
| `PONTE_AGENT` | id do agente (`gemini-1`, `claude-1`…). **Obrigatória.** |
| `PONTE_DB` | caminho do banco. Padrão `~/.local/state/ponte/<repo>/state.db`. |
| `PONTE_ADMIN` | `1` expõe também `upsert_phase`, só para quem cadastra fases. Não ligue para o Gemini. |

---

## 5. Teste de fumaça

1. **Banco e fases (CLI):** `uv run python -m ponte --repo ~/Projects/extrator-calculos status` mostra as 22 fases.
2. **Servidor (sem cliente):** o lançador sobe e fica esperando no stdin (Ctrl+C sai):
   `PONTE_REPO=~/Projects/extrator-calculos PONTE_AGENT=teste ~/Projects/ponte/bin/ponte-server`
3. **Cliente:** peça ao agente "use a ferramenta `ready_work` do ponte". Hoje deve voltar:
   `iniciar pjc-0.4`, `iniciar pjc-1.1`, `iniciar pjc-1.2` (uma por raia), e as outras em `aguardando` com o motivo.
4. **Trava:** peça `request_review` estando na branch de integração. Deve voltar um erro legível:
   *"é branch protegido ou de integração"*. Se voltar só "Error executing tool", algo está errado (ver §9).

---

## 6. Passo a passo de uma fase, de ponta a ponta

Exemplo com a fase `pjc-0.4`.

### 6.1 Implementador (Gemini)

1. **`ready_work`** → recebe a fila. Escolhe `pjc-0.4`.
2. **`start_phase(phase_id="pjc-0.4")`** → o ponte reserva a fase, cria o worktree
   `<repo>/.claude/worktrees/feat-pjc-0-4` a partir da branch de integração e devolve:
   `branch`, `worktree`, `touches` (o escopo), `instructions` (o prompt da unidade) e `env`
   (`S3_PREFIXO_CHAVES=dev-gemini-1`, para o trabalho não tocar o S3 de produção).
   Se o worktree já existir (criado à mão), ele é reaproveitado.
3. **Trabalha dentro do worktree**, só nos arquivos de `touches`, e **commita** (nada pode ficar sem commit).
4. **`request_review(summary, tests, cwd=<worktree>)`** → `summary` resume o que mudou; `tests` traz os comandos
   rodados e o resultado (ex.: `make check: ok`). O ponte recusa se: faltar `summary` ou `tests`, houver arquivo
   sem commit, não houver commit novo sobre a base, o branch for protegido ou de integração, ou houver arquivo
   fora de `touches`. Pedir de novo enquanto o review está `PENDING` **substitui** o pedido (mesma rodada).
5. **`inbox`** (de tempos em tempos) → quando o veredito chegar, lê. **`ack(review_id)`** confirma. Ler o
   `inbox` não apaga a mensagem; só o `ack`.
   - `changes_requested` → vem com `findings` (arquivo, linha, problema, esperado). A fase aparece como **P1** no
     `ready_work`. Corrige, commita e chama `request_review` de novo.
   - `blocked` → vem com o motivo em `notes`. Resolvido o bloqueio, chama `request_review` de novo.
   - `merged` → fim da fase.

### 6.2 Revisor (Claude)

1. **`list_pending`** → reviews esperando, com resumo, arquivos e stat (nunca o diff inteiro; use `git diff`).
2. **`claim_review(review_id)`** → assume de forma atômica. Recusa se o revisor for o autor.
3. Revisa o branch (`git diff <base>...<branch>`, testes, escopo).
4. **`submit_review(review_id, verdict, notes, findings)`**:
   - `changes_requested` exige `findings` não vazio, cada um com `file`, `line`, `problem`, `expected`;
   - `blocked` exige `notes`;
   - `merged` **só é aceito se o head da fase já estiver na branch de integração** (o ponte confere no git).

### 6.3 Dono (você): o merge

O ponte **nunca** faz merge. Depois que o revisor aprovar, você mescla na branch de integração e só então o
revisor registra `merged`:

```bash
cd ~/Projects/extrator-calculos
git checkout refactor/pjc-compilador && git pull
git merge --no-ff feat/pjc-0-4 -m "merge: UT 0.4 ..."
git push origin refactor/pjc-compilador
```

Em seguida o revisor chama `submit_review(..., verdict="merged")`. O ponte faz `git fetch` e confere que o head
da fase é ancestral de `origin/refactor/pjc-compilador`. Se não for, recusa, e a fase não destrava as seguintes.

### 6.4 Fase crítica

Se a fase tocar `backend/migrations/`, `.github/workflows/`, `Dockerfile` ou `backend/server.py` (ou tiver
`critical: true`), o `merged` exige o seu ok. O agente **não consegue** dar esse ok (não existe esse parâmetro
no MCP); você dá pela CLI:

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos claim <review_id> --agent claude-1
uv run python -m ponte --repo ~/Projects/extrator-calculos submit <review_id> --agent claude-1 \
  --verdict merged --user-ok
```

### 6.5 O que destrava depois

Quando `pjc-0.4` vira `MERGED`, as fases que dependiam só dela passam a aparecer no `ready_work`. A raia dela
também fica livre para a próxima fase da mesma raia.

---

## 7. Operação do dia a dia

```bash
cd ~/Projects/ponte && R=~/Projects/extrator-calculos
uv run python -m ponte --repo $R status          # todas as fases e o status
uv run python -m ponte --repo $R pending         # reviews esperando revisor
uv run python -m ponte --repo $R export --out grafo.jsonl                       # leitura humana (nunca é relido)
```

**Adicionar ou alterar fases:** edite o JSON e rode o `seed` de novo (idempotente; não mexe no estado). Ou, com
`PONTE_ADMIN=1`, use a ferramenta `upsert_phase`.

**Agente sumiu no meio de uma fase:** depois de 30 min sem nenhuma chamada dele, a fase vira `ABANDONED` e
reaparece no `ready_work` de outro agente como `assumir`. O worktree e o branch existentes são reaproveitados.

**Fase não aparece no `ready_work`:** olhe o campo `aguardando`, que traz o motivo (`aguarda pjc-1.1`,
`mesma raia B de pjc-1.1`, `sem vaga`, `arquivos em disputa com …`).

**Recomeçar do zero:** apague `~/.local/state/ponte/<repo>/state.db` e rode o `seed`. Branches e worktrees do git
não são tocados; remova-os à mão (`git worktree remove`, `git branch -D`).

---

## 8. Referência

### Ferramentas MCP

| Ferramenta | Quem usa | O que faz |
|---|---|---|
| `ready_work` | implementador | Fila: P1 corrigir o que voltou; P2 iniciar fase destravada (uma por raia, só as vagas livres do limite de 3 agentes). `aguardando` traz o resto, com o motivo |
| `start_phase(phase_id)` | implementador | Reserva a fase e cria o worktree a partir da base dela |
| `request_review(summary, tests, cwd?)` | implementador | Abre ou substitui o review da fase do branch do `cwd` |
| `inbox` / `ack(review_id)` | implementador | Vereditos ainda não confirmados / confirma a leitura |
| `list_pending` | revisor | Reviews esperando revisor |
| `claim_review(review_id)` | revisor | Assume, de forma atômica (nunca o autor; a reserva do revisor vale 2 h) |
| `submit_review(review_id, verdict, notes?, findings?)` | revisor | `merged` \| `changes_requested` \| `blocked` |
| `status` | todos | Fases, status e agentes |
| `upsert_phase(...)` | admin (`PONTE_ADMIN=1`) | Cadastra ou atualiza fase e dependências; não mexe no estado |

### CLI

`uv run python -m ponte [--repo R] [--db D] <comando>` (ou `PONTE_REPO` / `PONTE_DB`):
`status`, `pending`, `seed <json> [--sem-fetch]`, `export [--out arquivo]`, `claim <review> --agent A`,
`submit <review> --agent A --verdict V [--notes N] [--findings JSON] [--user-ok] [--sem-fetch]`.

### Travas

| Trava | Onde |
|---|---|
| Duas fases da mesma raia, ou com `touches` sobrepostos, não rodam juntas; no máximo 3 agentes ao mesmo tempo | `ready_work`, `start_phase` |
| Árvore suja, 0 commits sobre a base, branch protegido/de integração, arquivo fora de `touches`, fase reservada por outro agente | `request_review` |
| `merged` só se o head da fase já for ancestral de `origin/<base_branch da fase>` | `submit_review` |
| Caminho crítico exige `user_ok` (só pela CLI) | `submit_review` |
| O revisor não pode ser o autor | `claim_review` |
| A mensagem do revisor só some após o `ack` | `inbox` / `ack` |

Branches protegidos: `main`, `master`, `staging` e qualquer `base_branch` cadastrado.

### Layout

```
ponte/core.py     regras e estado (sem SDK MCP): fases, arestas, reviews, travas, seed, export
ponte/server.py   servidor MCP (stdio), casca fina sobre o core
ponte/cli.py      CLI
bin/ponte-server  lançador usado pelos clientes MCP
seeds/            fases do refactor PJC
tests/            git de verdade, CLI e o servidor por stdio com cliente MCP
```

---

## 9. Solução de problemas

| Sintoma | Causa e solução |
|---|---|
| `defina PONTE_REPO e PONTE_AGENT na configuração do cliente MCP` | O registro do cliente não passou as variáveis. Refaça o `mcp add` com os dois `-e`. |
| O cliente mostra só *"Error executing tool …"*, sem a mensagem | Não deveria ocorrer: o servidor converte as recusas em `ToolError`. Se ocorrer, é bug; rode a CLI equivalente para ver o erro real. |
| `ModuleNotFoundError: mcp` | O servidor foi iniciado sem o extra. Use `bin/ponte-server` (ele já usa `--extra server`) ou `uv sync --extra server`. |
| Cliente não conecta / timeout na primeira chamada | O `uv` pode estar sincronizando dependências. Rode `uv sync --extra server` uma vez antes; no Gemini, `--timeout 30000`. |
| `base 'X' não existe (nem origin/X)` | A branch de integração não existe ou não foi publicada. `git push -u origin X` e rode de novo. |
| `0 commits em origin/X..HEAD` | Nada commitado no branch da fase. |
| `há arquivos sem commit` | Commite no branch da fase antes do review. |
| `arquivos fora do escopo (touches)` | A fase tocou arquivo que não declarou. Reverta o arquivo, ou ajuste o `touches` no seed e rode o `seed`. |
| `não é ancestral de origin/X: o merge não foi verificado` | O branch ainda não foi mesclado na branch de integração (ou o push não foi feito). Mescle, dê push e registre `merged` de novo. |
| `raia B ocupada por pjc-1.1` | Outra fase da mesma raia está em andamento. Espere ela ser mesclada. |
| `fase crítica: o merge exige user_ok=true` | Use a CLI com `--user-ok` (§6.4). |
| `a fase 'X' está reservada para gemini-1, não para …` | Dois agentes com ids diferentes na mesma fase. Use o mesmo `PONTE_AGENT` de quem iniciou. |

---

## 10. Limitações conhecidas

- **Identidade por registro, não por sub-agente.** O `PONTE_AGENT` é fixo por cliente. Se o Gemini lança
  vários sub-agentes pelo mesmo registro, todos aparecem como `gemini-1`: funciona (as travas de raia e de
  escopo continuam valendo), mas o ponte não os distingue entre si. Para identidades separadas, registre
  outro nome (`gemini-2`) em outra instância do cliente.
- **Sem comando para desistir ou reatribuir** uma fase que está `IN_REVIEW`, `CHANGES_REQUESTED` ou `BLOCKED`:
  nesses estados a reserva não expira. Hoje se resolve pelo próprio implementador (novo `request_review`) ou
  apagando o banco (§7).
- **Sem empilhamento de branch**: uma fase só começa depois que as dependências estão mescladas.
- **O merge é manual** (de propósito). A fila de merge com `make check` automático não existe ainda.
- **Sem notificação ativa**: o implementador descobre o veredito consultando o `inbox`.
- O ponte confia no `git` da máquina: o `origin` precisa estar acessível para o `fetch` que confere o merge.

---

## 11. Desenvolvimento

```bash
uv sync --extra server
uv run pytest -q                                          # 46 testes
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

Python 3.14. O núcleo (`ponte/core.py`) não tem dependências; só `ponte/server.py` usa o SDK `mcp==2.3.0`.

Particularidades do SDK 2.x:
- A API é `from mcp.server.mcpserver import MCPServer` (a 1.x chamava `FastMCP`).
- Uma exceção comum numa ferramenta chega ao cliente só como "Error executing tool …": a mensagem some. Por isso
  `server._estado` converte `ErroPonte` em `ToolError`, que o SDK repassa com o texto. Há teste.

Próximos passos possíveis: empilhamento de branch, `ESCALAR` após 3 rodadas de `changes_requested`,
`wait_event` curto, comando para desistir/reatribuir fase, fila de merge (rebase + `make check` antes de cada
merge).
