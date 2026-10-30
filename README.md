# ponte

> New here? Read the [quickstart](docs/quickstart.md) (English, three commands).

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
7. [Operação do dia a dia](#7-operação-do-dia-a-dia) (inclui presença e avisos)
8. [Referência](#8-referência)
9. [Solução de problemas](#9-solução-de-problemas)
10. [Limitações conhecidas](#10-limitações-conhecidas)
11. [Desenvolvimento](#11-desenvolvimento)

---

## Começar rápido: `init`, `guard` e `install-hook`

Guia curto em inglês: [docs/quickstart.md](docs/quickstart.md).

- **`ponte init`** (dentro do repositório alvo, ou `--repo`): cria `.ponte/config.toml` com todas as chaves
  comentadas e os padrões, acrescenta `.claude/worktrees/` ao `.gitignore` (sem duplicar) e avisa, sem falhar,
  se não houver `origin`. Idempotente: não sobrescreve o config existente (`--force` refaz). Não registra
  clientes MCP: isso é do `ponte connect`. Termina listando os próximos passos (`connect`, `plan sync`, `doctor`).
- **`ponte guard`**: roda num worktree de fase e recusa (saída 1, listando os arquivos e citando a fase) o commit
  com arquivo em stage fora do `touches`, com o mesmo casamento de padrão e a mesma regra de `touches_vazio` do
  `request_review`. Branch que não é de nenhuma fase: sai 0 sem fazer nada.
- **`ponte install-hook`**: grava o `pre-commit` (no diretório de hooks do git comum, que os worktrees
  compartilham) chamando `ponte guard`. Marcado com um comentário-assinatura; é idempotente e **recusa** sobrescrever
  um `pre-commit` que não seja do ponte (chame `ponte guard` dentro dele). O hook aponta para o `bin/ponte` desta
  instalação. `git commit --no-verify` o contorna: o `request_review` continua sendo a trava final.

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
   │  inbox ◀──────── veredito: approved | merged | changes_requested | blocked ─────────┘
   │  ack
 você: git merge --no-ff feat/pjc-0-4  →  branch de integração  →  o ponte confere no git e marca MERGED
```

O estado fica em `~/.local/state/ponte/<nome>-<hash>/state.db`, fora de qualquer repositório. O hash vem do
diretório git comum: todos os worktrees de um repositório usam o mesmo banco, e dois repositórios com o mesmo
nome em pastas diferentes não se misturam. Cada **fase** tem: instruções, `base_branch` (a branch de integração, não a `staging`), raia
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
uv run pytest -q                # 121 passando = instalação saudável
```

O lançador `bin/ponte-server` é o que os clientes MCP executam. Ele roda de qualquer diretório e não precisa de
ambiente virtual ativado. Confira que é executável:

```bash
ls -l ~/Projects/ponte/bin/ponte-server    # deve ter o x
```

---

## 3. Cadastrar as fases

### 3.0 O jeito certo: o plano é a fonte (`ponte plan sync`)

Cada unidade do plano é uma **ficha** `ut-*.md` com os metadados em front matter TOML. Não existe seed separado
nem "prompt": a ficha É a unidade (o que fazer, o escopo, o que provar) e o `ponte` a transforma na fila.

```markdown
+++
id = "pjc-1.4"
titulo = "Pontos facultativos do template"
raia = "C"
prioridade = 1
depende_de = ["pjc-0.6"]
toca = ["backend/calculation/infrastructure/pjc/builder/build_geral.py"]
+++

# Ficha da UT 1.4
... o texto da unidade ...
```

O plano tem uma seção com os marcadores `<!-- ponte:fila:inicio -->` e `<!-- ponte:fila:fim -->`. Um comando faz
os dois sentidos:

```bash
ponte plan sync docs/plans/unidades --plan docs/plans/meu-plano.md --base-branch refactor/minha-integracao
ponte plan show docs/plans/unidades        # só imprime a tabela de estado
```

- **ficha -> fila:** cada ficha vira (ou atualiza) uma fase com dependências, escopo e a instrução "execute a
  ficha X". Editar a ficha e rodar o `sync` muda a fila; o estado das fases nunca é tocado.
- **estado -> plano:** a tabela entre os marcadores mostra cada unidade como ✅ mesclada, 🔄 em andamento, 👀 em
  review, 🔁 em correção, ⏳ na fila ou 🔒 aguarda <dependências>. Unidade pendente com as dependências prontas já
  está na fila do agente.

Campos do front matter: `id` e `titulo` (obrigatórios), `raia`, `prioridade` (1 primeiro), `depende_de`, `toca`
(padrões de arquivo que a fase pode alterar), `branch`, `critica`, `plano`, `absorve`.

**Specs (`--specs DIR`, ou descobertas sozinhas em `docs/specs/<área>/` ao lado de `docs/plans`):** `SPEC-*.md` com o mesmo front matter. A spec manda na ficha de mesmo `id` e, com
`absorve = ["pjc-1.6"]`, cobre outras unidades: as absorvidas saem da fila e da tabela (a dona aparece como
`1.5 (+1.6)`), e quem dependia delas passa a depender da dona. Duas specs que se absorvem são erro.

```bash
ponte plan sync docs/plans/unidades --specs docs/specs/pjc --specs docs/specs/ocr --plan docs/plans/meu-plano.md --base-branch staging
```

`--specs` é repetível e o prefixo do `id` define o plano (`pjc-1.4`, `ocr-2.1`): a tabela mostra o id sem prefixo.

**Limpeza:** `ponte plan sync ... --prune` apaga do banco as fases que saíram do plano (absorvidas, descartadas) nos planos cobertos pelas fichas. Nunca apaga fase mesclada, com review ou reservada.

**Índice de todas as specs:** `ponte plan index docs/specs --out docs/specs/INDEX.md` varre `docs/specs/<área>/SPEC-*.md`
e lista área, título, o campo `| **Estado** |` da spec e o estado da fase no ponte. É gerado: não edite à mão.

### 3.1 Alternativa antiga: seed em JSON

As fases vêm de um JSON. O arquivo é um objeto `{"fases": [...]}`; há um exemplo com 2 fases fictícias em `examples/seed-exemplo.json`.

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos seed meu-seed.json
```

O seed é **idempotente** (pode rodar de novo; o estado das fases não é perdido) e **verifica no git** as fases que
trazem `merged_sha`: se o SHA não for ancestral da branch de integração, o seed recusa. Confira:

```bash
uv run python -m ponte --repo ~/Projects/extrator-calculos status
# "mescladas": "1/2"  → as fases com merged_sha já estão na branch de integração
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

### 4.0 O jeito curto: `ponte connect`

Ponha o comando `ponte` no PATH uma vez:

```bash
ln -s ~/Projects/ponte/bin/ponte ~/.local/bin/ponte
```

Depois, de dentro do repositório alvo:

```bash
cd ~/Projects/extrator-calculos
ponte connect --dry-run      # mostra o que faria, sem executar
ponte connect                # registra em todos os clientes instalados (claude, agy, gemini, codex)
ponte doctor --sondar        # confere tudo, inclusive subindo o servidor e listando as ferramentas
```

O `connect` detecta quais clientes existem na máquina, usa o id de agente padrão de cada um (`claude-1`,
`gemini-1` para `agy` e `gemini`, `codex-1`) e o repositório git do diretório atual. É idempotente: no Claude Code
e no Codex ele compara com o registro existente e não refaz o que já está igual (use `--force` para refazer). Se um
cliente falhar, ele diz qual e se o registro antigo foi removido. Opções: `--client claude --client agy`,
`--agent <id>` (só com um cliente), `--repo <caminho>`. `ponte disconnect` desfaz.

O `doctor` mostra, linha a linha, o que está de pé (lançador, `uv`, repositório com `origin`, banco com fases,
registro em cada cliente) e, para cada falha, o comando que a conserta. Registro **desativado** (pastas não
confiáveis no Gemini CLI) também aparece.

Os passos manuais abaixo continuam valendo se você preferir registrar à mão.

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
| `PONTE_CLIENT` | Nome do cliente (opcional), mostrado em `agents`: `gemini-cli`, `claude-code`. |
| `PONTE_BATIMENTO_S` | Segundos entre batimentos de presença (padrão 20). |

### 4.5 Configuração por repositório (.ponte/config.toml)

O que varia de projeto para projeto fica em `<repo>/.ponte/config.toml` (o repositório alvo, o mesmo de
`--repo`/`PONTE_REPO`, onde o ponte já guarda `memoria.jsonl` e `estado.jsonl`). Arquivo ausente = padrões.
Chave desconhecida ou valor inválido é erro com o nome da chave e do arquivo; o ponte nunca ignora em silêncio.

| Chave | Padrão | Efeito |
|---|---|---|
| `criticos` | `[]` | Lista de caminhos; tocar em um deles torna o review crítico (o merge exige `--user-ok`). Item terminado em `/` é **prefixo de diretório** (`"db/migrations/"` casa tudo sob ele); sem `/` final é **arquivo exato** (`"Dockerfile"` não casa `Dockerfile.dev` nem `sub/Dockerfile`). Item vazio é erro. |
| `branches_protegidas` | `["main", "master"]` | Branches de onde `request_review` recusa pedir review. |
| `integrar` | ausente | Script de integração, usado por `ponte merge`. Caminho relativo ao repo, sem `..` e que resolva (symlinks inclusos) dentro do repo; absoluto ou `..` é erro. O `--script` da linha de comando continua livre. |
| `fichas_glob` | `"ut-*.md"` | Padrão dos arquivos de ficha lidos por `ponte plan`. |
| `specs_glob` | `"SPEC-*.md"` | Padrão dos arquivos de spec. |
| `comum` | `"_comum.md"` | Arquivo de regras de execução comuns, relativo ao diretório das fichas (sem `..`); a instrução de cada fase aponta para ele. |
| `branch_padrao` | `"feat/[a-z0-9]+-(?P<fase>.+)"` | Regex do branch da fase; o grupo `fase` vira o sufixo passado ao script. |
| `limite_agentes` | `3` | Fases em andamento ao mesmo tempo (inteiro >= 1). |
| `max_rodadas` | `3` | Devoluções por fase antes de chamar o dono (inteiro >= 1). |
| `touches_vazio` | `"recusar"` | O que fazer quando a fase não declara `touches` (`toca` na ficha) e o review tem arquivos alterados. `"recusar"` (padrão, seguro): `request_review` é recusado, porque sem escopo qualquer mudança passaria. `"livre"`: comportamento antigo, sem checagem de escopo. Outro valor é erro. **Mudança de comportamento (padrão):** antes, `touches` vazio liberava tudo. |

```toml
# ~/Projects/meu-repo/.ponte/config.toml
criticos = ["db/migrations/", ".github/workflows/", "Dockerfile"]
branches_protegidas = ["main", "master", "develop"]
integrar = "tools/integrar.sh"
fichas_glob = "ficha-*.md"
branch_padrao = "feat/[a-z0-9]+-(?P<fase>.+)"
limite_agentes = 2
max_rodadas = 4
touches_vazio = "recusar"
```

Layout esperado de `ponte plan`: o diretório das fichas (`fichas_glob`) guarda também o arquivo `comum`; as specs
(`specs_glob`) vêm de `--specs DIR` (repetível) ou, sem a flag, são descobertas por convenção em
`<pai do pai das fichas>/specs/<área>/` (ex.: fichas em `docs/plans/unidades` -> `docs/specs/<área>/`). Fora desse
layout, passe `--specs` explicitamente. A descoberta automática ainda presume essa convenção de pastas.

Contrato do script `integrar` (também aceito em `ponte merge --script`): roda com o diretório do repo como cwd e
recebe três argumentos posicionais: `$1` o sufixo da fase (grupo `fase` de `branch_padrao`), `$2` o id do review
aprovado e `$3` a mensagem do merge. Código de saída diferente de 0 faz o `ponte merge` falhar. Sem `integrar` e
sem `--script`, `ponte merge` para com uma mensagem que aponta a chave.

---

## 5. Teste de fumaça

1. **Banco e fases (CLI):** `uv run python -m ponte --repo ~/Projects/extrator-calculos status` mostra as fases.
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
   Se o worktree já existir (criado à mão), ele é reaproveitado. Se o git falhar (base inexistente, por exemplo),
   a reserva é **devolvida** e a fase volta ao estado de antes. Se só o `git fetch` falhar, a fase segue, mas o
   retorno traz um `aviso`: o branch nasceu da referência local, que pode estar atrás do remoto.
3. **Trabalha dentro do worktree**, só nos arquivos de `touches`, e **commita** (nada pode ficar sem commit).
4. **`request_review(summary, tests, cwd=<worktree>)`** → `summary` resume o que mudou; `tests` traz os comandos
   rodados e o resultado (ex.: `make check: ok`). O ponte recusa se: faltar `summary` ou `tests`, houver arquivo
   sem commit, não houver commit novo sobre a base, o branch for protegido ou de integração, ou houver arquivo
   fora de `touches`. Pedir de novo enquanto o review está `PENDING` **substitui** o pedido (mesma rodada). Se um revisor já
   assumiu o review, o pedido novo é **recusado** ("está sendo revisado por …") até sair o veredito ou a reserva
   do revisor (2 h) vencer.
5. **`inbox`** (de tempos em tempos) → quando o veredito chegar, lê. **`ack(review_id)`** confirma. Ler o
   `inbox` não apaga a mensagem; só o `ack`.
   - `changes_requested` → vem com `findings` (arquivo, linha, problema, esperado). A fase aparece como **P1** no
     `ready_work`. Corrige, commita e chama `request_review` de novo.
   - `blocked` → vem com o motivo em `notes`. Resolvido o bloqueio, chama `request_review` de novo.
   - `merged` → fim da fase.

### 6.2 Revisor (Claude)

1. **`list_pending`** → reviews esperando, com resumo, arquivos e stat (nunca o diff inteiro; use `git diff`).
2. **`claim_review(review_id)`** → assume de forma atômica. Recusa se o revisor for o autor.
3. Revisa o branch (`git diff <base>...<branch>`, testes, escopo). A reserva dura 2 h; depois disso o
   `submit_review` é recusado ("a reserva expirou") e é preciso assumir de novo.
4. **`submit_review(review_id, verdict, notes, findings)`**:
   - `changes_requested` exige `findings` não vazio, cada um com `file`, `line`, `problem`, `expected`;
   - `blocked` exige `notes`;
   - `merged` **só é aceito se o head da fase já estiver na branch de integração** (o ponte confere no git).

   A gravação do veredito é atômica: só acontece se o review continuar exatamente como foi validado (mesmo
   revisor, reserva valendo, mesmo `head_sha`). Se mudou no meio, nada é gravado ("o review mudou desde que foi
   validado") e o revisor relê com `list_pending` e assume de novo.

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
Se o `fetch` falhar, o ponte **também recusa** (não confirma merge contra uma referência local que pode estar
velha). Sem rede, e só se a referência local for confiável, a CLI aceita `submit ... --sem-fetch`.

### 6.4 Fase crítica

Se a fase tocar `backend/migrations/`, `.github/workflows/`, `Dockerfile` ou `backend/server.py` (ou tiver
`critical: true`), o `merged` exige o seu ok. Não existe esse parâmetro no MCP; o ok vem da CLI, que exige um
**terminal interativo** (stdin e stdout) e que você **digite o id da fase** para confirmar:

```bash
cd ~/Projects/ponte
uv run python -m ponte --repo ~/Projects/extrator-calculos claim <review_id> --agent claude-1
uv run python -m ponte --repo ~/Projects/extrator-calculos submit <review_id> --agent claude-1 \
  --verdict merged --user-ok
# Autoriza o merge crítico do review 7? Digite o id da fase (pjc-1.4): pjc-1.4
```

Isso barra o agente que chama a CLI por um shell sem terminal, mas **não é uma fronteira de segurança**: ver §10.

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

### Presença e avisos

Cada servidor MCP registra uma **sessão** do agente ao subir, bate ponto a cada 20 s (e toda chamada de ferramenta
também conta como sinal de vida) e se desregistra ao sair. Se o processo cair sem se despedir, a sessão é dada
como **perdida**: o pid morreu ou passaram 90 s sem sinal.

```bash
uv run python -m ponte --repo $R agents                  # quem está conectado agora
uv run python -m ponte --repo $R watch                   # acompanha eventos em tempo real (Ctrl+C sai)
uv run python -m ponte --repo $R watch --notify          # idem, com notificação de desktop (notify-send)
```

O `watch` mostra conexões, desconexões, sessões perdidas, fase iniciada, review pedido, assumido e decidido, uma
linha por evento. Sem `--desde`, só o que acontecer a partir de agora. Deixe-o rodando num terminal à parte (ou
inicie-o na sessão do seu ambiente gráfico) para ser avisado quando o Gemini conectar, entregar ou decidir.

### Acordar quem espera (`ponte wait`)

O MCP é *pull*: quem quer saber, pergunta. Para o **revisor** não precisar ficar consultando, existe o `wait`, que
**bloqueia até haver o que esperar e termina**. Rodando em segundo plano, quem o lançou é reativado quando ele
termina (é assim que o Claude Code é acordado):

```bash
uv run python -m ponte --repo $R wait --reviews                  # até chegar um review pendente
uv run python -m ponte --repo $R wait --inbox gemini-1           # até chegar um veredito para o gemini-1
uv run python -m ponte --repo $R wait --reviews --timeout 1800   # com limite (saída 2 se nada chegar)
uv run python -m ponte --repo $R wait --ready gemini-1               # até surgir trabalho novo na fila do agente
```

Imprime o que achou (JSON) e sai com 0; com `--timeout`, sai com 2 se nada chegar. Só consulta: não assume
review, não renova a reserva de ninguém. O agente também pode usar o `wait --inbox <ele mesmo>` em vez de ficar
chamando `inbox` em intervalos.

No MCP, a ferramenta **`agents`** devolve a mesma lista (útil para o Claude saber se o Gemini está de pé antes de
esperar uma entrega). Importante: o MCP **não consegue empurrar um aviso para dentro** do Claude Code ou do
Gemini de forma confiável; o aviso ativo é o do `watch`, no seu terminal e no seu desktop.

**Adicionar ou alterar fases:** edite o JSON e rode o `seed` de novo (idempotente; não mexe no estado). Ou, com
`PONTE_ADMIN=1`, use a ferramenta `upsert_phase`.

**Agente sumiu no meio de uma fase:** a reserva (30 min) é renovada a cada chamada de ferramenta **e a cada batimento do servidor MCP dele** (a cada 20 s); então quem passa horas implementando sem chamar o `ponte` continua dono da fase. Quando a sessão cai os batimentos param, e 30 min depois a fase vira `ABANDONED` e
reaparece no `ready_work` de outro agente como `assumir`. O worktree e o branch existentes são reaproveitados.

**Fase não aparece no `ready_work`:** olhe o campo `aguardando`, que traz o motivo (`aguarda pjc-1.1`,
`mesma raia B de pjc-1.1`, `sem vaga`, `arquivos em disputa com …`).

**Recomeçar do zero:** apague o diretório `~/.local/state/ponte/<nome>-<hash>/` do repositório e rode o `seed`. Branches e worktrees do git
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
| `agents` | todos | Agentes conectados agora, com cliente, tempo de conexão e último sinal |
| `claim_review(review_id)` | revisor | Assume, de forma atômica (nunca o autor; a reserva do revisor vale 2 h) |
| `submit_review(review_id, verdict, notes?, findings?)` | revisor | `approved` \| `merged` \| `changes_requested` \| `blocked` |
| `status` | todos | Fases, status e agentes |
| `upsert_phase(...)` | admin (`PONTE_ADMIN=1`) | Cadastra ou atualiza fase e dependências; não mexe no estado |

### Contrato MCP (o que o cliente enxerga além do nome das ferramentas)

Tudo abaixo só acrescenta: nomes de ferramentas, campos de retorno e o texto das mensagens são os de sempre.

- **Annotations** (dicas ao cliente): `status`, `agents`, `list_pending`, `whoami` e `wait_for` são somente leitura. `ready_work`, `inbox` e `prime` não são: renovam a reserva do agente ou sincronizam a memória (idempotentes, não destrutivas). `ack` e `remember` são idempotentes; `claim_review` e `request_review` criam estado novo a cada chamada; `start_phase` e `submit_review` também falam com o remoto git (`fetch`, `openWorldHint`); `upsert_phase` sobrescreve a fase (`destructiveHint`).
- **Valores fechados no JSON Schema**: `verdict` (`approved`, `blocked`, `changes_requested`, `merged`), `what` de `wait_for` (`fila`, `inbox`, `reviews`) e `severity` dos findings (`BLOQUEANTE`, `IMPORTANTE`, `MENOR`). Entram como `enum` no schema, sem `Literal`: o valor inválido continua chegando ao core e recebendo a mesma mensagem de sempre.
- **Erros com código estável**: a ferramenta recusada devolve `isError` e o texto `[CODIGO] mensagem` (o SDK 2.3.0 antepõe `Error executing tool <nome>: ` e não deixa anexar campo estruturado ao erro, então o código viaja no texto). Em Python, `ErroPonte.codigo` (padrão `ERRO_PONTE`).
- **Prompt e resources somente leitura**: prompt `prime`; resources `ponte://status`, `ponte://queue` (a fila sem renovar nem assumir) e `ponte://phase/{phase_id}` (ficha da fase). As ferramentas equivalentes continuam.
- **outputSchema**: `ack`, `claim_review`, `remember`, `inbox`, `agents`, `list_pending`, `wait_for` e `status` publicam esquema com as chaves; as demais (forma variável) ficam com objeto aberto. O dict devolvido é o mesmo.

| Código | Quando |
|---|---|
| `FASE_INEXISTENTE` | a fase não está cadastrada |
| `FASE_STATUS_INVALIDO` | `start_phase` em fase que não está OPEN/ABANDONED |
| `FASE_BLOQUEADA` | dependência aberta ou conflito de raia/arquivos |
| `LIMITE_AGENTES` | já há `limite_agentes` agentes em paralelo |
| `FASE_RESERVADA_OUTRO_AGENTE` | `request_review` de fase reservada para outro |
| `BRANCH_SEM_FASE` / `BRANCH_PROTEGIDO` | o branch do `cwd` não é de fase / é protegido ou de integração |
| `REVIEW_DADOS_OBRIGATORIOS` | `summary` ou `tests` vazios |
| `TOUCHES_VAZIO` / `ESCOPO_VIOLADO` | fase sem `touches` / arquivos fora do `touches` |
| `TETO_DEVOLUCOES` / `REVIEW_EM_ANDAMENTO` | teto de devoluções / review já em revisão |
| `REVIEW_INEXISTENTE` / `REVIEW_INDISPONIVEL` | review não existe / já assumido ou decidido |
| `REVISOR_IGUAL_AUTOR` | o revisor é o autor da fase |
| `REVIEW_NAO_ASSUMIDO` / `RESERVA_EXPIRADA` / `REVIEW_MUDOU` | `submit_review` sem assumir / reserva vencida / mudou desde a validação |
| `VEREDITO_INVALIDO` | `verdict` fora do conjunto |
| `FINDINGS_OBRIGATORIOS` / `FINDING_INCOMPLETO` / `SEVERIDADE_INVALIDA` | achados ausentes, sem campo obrigatório ou com severidade inválida |
| `APPROVED_COM_ACHADO_GRAVE` / `BLOCKED_SEM_NOTAS` | `approved` com achado grave / `blocked` sem `notes` |
| `FASE_CRITICA_SEM_USER_OK` | merge de fase crítica sem o OK do dono |
| `MERGE_NAO_VERIFICADO` | o head não está na base ou o fetch falhou |
| `SEM_VEREDITO_PARA_CONFIRMAR` | `ack` sem veredito |
| `CICLO_DE_FASES` | dependência circular no `upsert_phase` |
| `CONFIG_INVALIDA` | `.ponte/config.toml` inválido |
| `AMBIENTE_NAO_CONFIGURADO` | falta `PONTE_REPO`/`PONTE_AGENT` |
| `PARAMETRO_INVALIDO` | `what` de `wait_for` fora do conjunto |
| `ERRO_PONTE` | qualquer outra recusa (sem código específico) |

### CLI

`uv run python -m ponte [--repo R] [--db D] <comando>` (ou `PONTE_REPO` / `PONTE_DB`):
`connect [--client C] [--agent ID] [--dry-run] [--force]`, `disconnect`, `doctor [--sondar]`,
`status`, `pending`, `agents`, `watch [--notify] [--desde N] [--intervalo S]`, `wait [--reviews] [--inbox A] [--ready A] [--timeout S]`, `seed <json> [--sem-fetch]`, `export [--out arquivo]`, `claim <review> --agent A`,
`submit <review> --agent A --verdict V [--notes N] [--findings JSON] [--user-ok] [--sem-fetch]`.

### Travas

| Trava | Onde |
|---|---|
| Duas fases da mesma raia, ou com `touches` sobrepostos, não rodam juntas; no máximo 3 agentes ao mesmo tempo | `ready_work`, `start_phase` |
| Árvore suja, 0 commits sobre a base, branch protegido/de integração, arquivo fora de `touches`, fase reservada por outro agente, review já em andamento com um revisor | `request_review` |
| `merged` só se o head da fase já for ancestral de `origin/<base_branch da fase>`, com `fetch` bem-sucedido (falha fechada) | `submit_review`, `mark_merged`, `seed` |
| O veredito só grava se o review não mudou (revisor, reserva, `head_sha`); a reserva do revisor também vale na submissão | `submit_review` |
| Falha ao criar o worktree devolve a reserva da fase | `start_phase` |
| Caminho crítico exige `user_ok`, só pela CLI, com terminal interativo e confirmação digitada | `submit_review`, CLI |
| O revisor não pode ser o autor | `claim_review` |
| A mensagem do revisor só some após o `ack` | `inbox` / `ack` |

Branches protegidos: `main`, `master`, `staging` e qualquer `base_branch` cadastrado.

### Layout

```
ponte/core.py     regras e estado (sem SDK MCP): fases, arestas, reviews, travas, seed, export
ponte/server.py   servidor MCP (stdio), casca fina sobre o core
ponte/cli.py      CLI
bin/ponte-server  lançador usado pelos clientes MCP
examples/         seed de exemplo (2 fases fictícias)
tests/            git de verdade, CLI e o servidor por stdio com cliente MCP
```

---

## 9. Solução de problemas

| Sintoma | Causa e solução |
|---|---|
| `defina PONTE_REPO e PONTE_AGENT na configuração do cliente MCP` | O registro do cliente não passou as variáveis. Refaça o `mcp add` com os dois `-e`. |
| `request_review` diz que o branch não é de nenhuma fase | Sem o `cwd` da fase, ele usa o diretório do servidor (onde o cliente foi aberto). Passe `cwd=<worktree da fase>`. |
| O cliente mostra só *"Error executing tool …"*, sem a mensagem | Não deveria ocorrer: o servidor converte as recusas em `ToolError`. Se ocorrer, é bug; rode a CLI equivalente para ver o erro real. |
| `ModuleNotFoundError: mcp` | O servidor foi iniciado sem o extra. Use `bin/ponte-server` (ele já usa `--extra server`) ou `uv sync --extra server`. |
| Cliente não conecta / timeout na primeira chamada | O `uv` pode estar sincronizando dependências. Rode `uv sync --extra server` uma vez antes; no Gemini, `--timeout 30000`. |
| `base 'X' não existe (nem origin/X)` | A branch de integração não existe ou não foi publicada. `git push -u origin X` e rode de novo. |
| `0 commits em origin/X..HEAD` | Nada commitado no branch da fase. |
| `há arquivos sem commit` | Commite no branch da fase antes do review. |
| `arquivos fora do escopo (touches)` | A fase tocou arquivo que não declarou. Reverta o arquivo, ou ajuste o `touches` no seed e rode o `seed`. |
| `não é ancestral de origin/X: o merge não foi verificado` | O branch ainda não foi mesclado na branch de integração (ou o push não foi feito). Mescle, dê push e registre `merged` de novo. |
| `não consegui atualizar origin/X (…)` | O `git fetch` falhou (rede, credencial, remoto). Corrija e tente de novo. Só use `--sem-fetch` se a referência local for confiável. |
| `o review N mudou desde que foi validado` | Entre a conferência do git e a gravação, o review foi trocado (novo pedido, outro revisor ou reserva vencida). Nada foi gravado: `list_pending`, `claim_review` e decida de novo. |
| `o review N está sendo revisado por X` | Um revisor está com o review. Espere o veredito (ou a reserva dele vencer, 2 h) antes de pedir de novo. |
| `a reserva do review N expirou` | Passaram 2 h desde o `claim_review`. Assuma de novo. |
| `o ok do usuário exige um terminal interativo` | O `--user-ok` precisa ser rodado por você num terminal, não por um agente. |
| `raia B ocupada por pjc-1.1` | Outra fase da mesma raia está em andamento. Espere ela ser mesclada. |
| `fase crítica: o merge exige user_ok=true` | Use a CLI com `--user-ok` (§6.4). |
| `a fase 'X' está reservada para gemini-1, não para …` | Dois agentes com ids diferentes na mesma fase. Use o mesmo `PONTE_AGENT` de quem iniciou. |

- **`plan sync` sem `--base-branch` volta a verificar o merge contra `origin/main`.** Com uma branch de integração
  (ex.: `refactor/pjc-compilador`), repita sempre `--base-branch` e `--plan`; senão o `submit merged` falha com
  "não é ancestral de origin/main".
- **`submit merged` e `merge` de fase crítica pedem terminal interativo** (`--user-ok`). Um agente não consegue; rode você
  mesmo com `! ponte --repo <repo> submit <review> --agent claude-1 --verdict merged --user-ok`.
- **Review já devolvido (`changes_requested`) não pode ser reaberto pelo mesmo revisor**: um novo `submit_review`
  falha com "não está assumido". O autor precisa pedir outro review; o `merged` à mão é o caminho se o merge já foi feito.
- **Monitor de reviews:** `ponte pending` imprime JSON; um laço com `sleep 30` basta. Um review pego por outro
  agente dentro do mesmo ciclo não gera aviso.


---

## 10. Limitações conhecidas

Modelo de ameaça, garantias e limites completos: [SECURITY.md](SECURITY.md). O ponte é um portão de coordenação, não um sandbox.

- **Mudanças de comportamento (segurança):** (1) `touches` usa glob por segmentos: `*` e `?` não cruzam `/` e `**` cruza diretórios; `src/*.py` deixou de casar `src/a/b.py` (use `src/**/*.py` ou `src/**`) e `*` sozinho só casa arquivos da raiz (para "tudo", `**`). (2) Críticos embutidos: mudar `.ponte/config.toml`, `.ponte/estado.jsonl`, `.ponte/memoria.jsonl` ou o script de `integrar` sempre torna o review crítico (OK humano), somado aos `criticos` do config, que não os desliga.
- **Identidade autodeclarada** (`PONTE_AGENT`/`--agent`, sem token): documentado no SECURITY.md.
- **Identidade por registro, não por sub-agente.** O `PONTE_AGENT` é fixo por cliente. Se o Gemini lança
  vários sub-agentes pelo mesmo registro, todos aparecem como `gemini-1`: funciona (as travas de raia e de
  escopo continuam valendo), mas o ponte não os distingue entre si. Para identidades separadas, registre
  outro nome (`gemini-2`) em outra instância do cliente.
- **O `--user-ok` não é uma fronteira de segurança** (vale para `submit` e para `merge`). A confirmação por terminal interativo barra o agente
  que chama a CLI por um shell sem terminal, mas um processo com o mesmo usuário do sistema ainda poderia
  simular um terminal ou gravar no SQLite direto. Se os agentes têm acesso de shell à sua conta, trate a
  aprovação de merge crítico como um combinado de fluxo, não como controle de acesso. Para uma garantia
  real: rode os agentes num sandbox sem acesso a `~/.local/state/ponte` nem à CLI, ou aprove a partir de outro
  usuário do sistema.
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
uv run pytest -q                                          # 121 testes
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

## Memória durável (`remember` / `prime`)

Fatos curtos que valem para as próximas sessões (decisão, preferência, armadilha). Inspirado no `bd remember`/`bd prime` do beads, sem Dolt:
o banco do ponte é local, então cada escrita também grava `.ponte/memoria.jsonl` no repositório (versione no git). Ao ler, o ponte junta o
arquivo ao banco por id (o id vem do conteúdo; vence o `updated_at` maior; apagar deixa lápide). Assim a memória chega a outro computador por `git pull`.

```bash
ponte remember "Subagentes só Sonnet ou Haiku" --tag preferencia
ponte prime            # fatos por tag + estado da fila: rode ao abrir uma sessão
ponte forget <id>      # o id aparece no prime
```

No MCP são as ferramentas `remember(fact, tag)` e `prime()`. Nenhum agente deve guardar dado pessoal aqui: o arquivo vai para o git.

## opencode

O opencode não tem `mcp add`: `ponte connect --client opencode` grava `mcp.ponte` no `~/.config/opencode/opencode.json`
(`type: local`, `command: [ponte-server]`, `environment` com `PONTE_REPO`/`PONTE_AGENT=opencode-1`, `timeout: 30000`), preserva o resto do
arquivo e guarda uma cópia única em `opencode.json.ponte.bak`. Se o arquivo tiver comentários (JSONC) o ponte **não reescreve**: registre à mão.
`PONTE_OPENCODE_CONFIG` troca o caminho (usado nos testes). `ponte doctor` confere a chave e se o `PONTE_REPO` bate.

Os testes do ponte rodam com `HOME`/`XDG_*` temporários (`tests/conftest.py`): nenhum teste mexe nos registros reais dos clientes.

## Veredito `approved`

O revisor grava `approved` quando nada bloqueante sobra. O autor vê o veredito na `inbox` (para de esperar), dá `ack` e segue; a fase fica em `APPROVED`, que **segura a raia e os
arquivos** (`touches`) e **não destrava quem depende dela**: só o merge faz isso. Depois do merge do dono, o mesmo revisor (ou o `integrar.sh`, que roda como esse revisor) grava `merged` no
mesmo review (a reserva do review já pode ter vencido). Outro agente não pode promover o review.

## Logs

Todo comando escreve linhas com hora no **stderr** (o stdout fica para o JSON e as tabelas): `plan sync` (fichas lidas, absorvidas, fases novas/atualizadas/podadas, tabela do plano), `plan index`, `wait` (o que espera, batimento a cada 60 s, o que o acordou),
`connect` (cada comando executado e o código de saída; no opencode, o arquivo lido e gravado), `remember`/`prime`/`forget`.
O **servidor MCP** loga cada ferramenta chamada, com o agente, os parâmetros e um resumo do retorno (`mcp[gemini-1]: ready_work() -> fila=0 itens`), no stderr e em
`~/.local/state/ponte/<repo>-<hash>/servidor.log` (o stderr some dentro da sessão do cliente). É o jeito de ver o que um agente está fazendo: `tail -f` nesse arquivo.
`PONTE_LOG_ARQUIVO` troca o arquivo; `PONTE_SILENCIO=1` desliga tudo (os testes usam).

## Novidades (29/10/2026)

- **Teto de rodadas no próprio ponte:** `request_review` recusa depois de 3 devoluções (`changes_requested`) da mesma fase e manda parar e relatar ao dono. `ponte liberar-rodada <fase> [--n 1]` autoriza mais uma (o teto fica em `phases.extra_rounds`; bancos antigos são migrados sozinhos).
- **Severidade nos achados:** `findings[].severity` (`BLOQUEANTE`, `IMPORTANTE`, `MENOR`). Sem o campo, vale o prefixo do `problem` (`"BLOQUEANTE: ..."`). `approved` é **recusado** se houver achado BLOQUEANTE ou IMPORTANTE.
- **`ponte stats`:** por agente: fases, mescladas, reviews, devoluções, devoluções por fase e achados por severidade. É a nota objetiva de cada agente.
- **`ponte merge <fase>`:** roda o `integrar.sh` da fase `APPROVED` com o review certo (sem digitar sufixo nem id). Fase crítica exige `--user-ok` **e** terminal interativo com o id da fase digitado (a mesma confirmação do `submit`); sem terminal o merge é recusado: rode você mesmo.
- **`ponte state export|import`:** espelha fases, dependências e reviews em `.ponte/estado.jsonl` (versione no git) para retomar em outro computador; `import` só acrescenta e traz o `merged_sha` que faltava.
- **Ferramentas MCP novas:** `whoami` (agente, repo, versão do código, ferramentas expostas e se o servidor está desatualizado) e `wait_for(what, timeout_s)` (`inbox`, `fila` ou `reviews`; até 25 s por chamada, repita se `achou` for falso). Toda resposta de ferramenta ganha um `aviso` quando o código do ponte mudou depois que o servidor subiu ("reinicie a sessão").
