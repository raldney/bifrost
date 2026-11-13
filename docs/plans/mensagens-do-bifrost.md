+++
id = "bifrost-mensagens"
title = "Trocar o bilhete em arquivo por mensagens nativas do bifrost"
kind = "plan"
status = "draft"
owner = "raldney"
area = "mensagens"
created_at = 2026-11-04
updated_at = 2026-11-04
depends_on = []
+++

# Trocar o bilhete em arquivo por mensagens nativas do bifrost

## Objetivo
Agentes e dono trocam mensagens (pergunta, resposta, nota, aviso de pronto, correção e autorização) dentro do `state.db` do
bifrost, com identidade vinda da sessão, estado de leitura confirmado por `ack` e aviso de não lidas em toda resposta de
ferramenta. O protocolo de arquivos `.handoff/` do workspace extrator-calculos deixa de ser necessário. O painel passa a
mostrar as mensagens pendentes por projeto.

## Estado atual
- O bilhete é um protocolo de arquivos fora do bifrost e fora do git: pasta `.handoff/` (`para-claude`, `para-gemini`,
  `perguntas`, `respostas`, `arquivo`), scripts em `.agent/scripts/` (`handoff.sh`, `perguntar.sh`, `respostas.sh`,
  `aguardar_review.sh`) e regras em `.agent/rules/HANDOFF.md`.
- É pull. `aguardar_review.sh` e `respostas.sh` imprimem o arquivo e o movem para `.handoff/arquivo/` na hora, sem ack. O
  relatório `docs/relatorios/2026-10-26-relatorio-execucao-e-colaboracao-claude.md` já aponta isso como "Consumo
  Destrutivo (Sem ACK / Transação)".
- O `handoff.sh` grava o JSON do aviso de pronto com `id, de, para, tipo, titulo, notas, testes, branch, head, base,
  commits_da_branch, criticidade, arquivos_alterados, criado_em`. O formato da pergunta (`id, de, tipo, titulo, pergunta,
  assuncao, branch, head, criado_em`) vem do enunciado; o script `perguntar.sh` não foi lido.
- Há respostas em `.handoff/respostas/*.md`, escritas por agente. O `GEMINI.md` do workspace exige "autorização registrada
  em `.handoff/respostas/`" para `git push`, merge, `UPDATE_GOLDEN`, `--regerar`, banco, S3, STG e PRD.
- No bifrost, o veredito vive no banco: `submit_review`, `inbox` (retorna `{"mensagens": [...]}` de vereditos) e `ack`. Ler
  não apaga, só `ack` marca. Não existe onde anexar nota ou correção a um review fechado.
- O esquema está em `ESQUEMA` (`bifrost/core.py`) com `CREATE TABLE IF NOT EXISTS` para `phases, edges, reviews, agents,
  events`. Colunas novas entram por `_migrar` (sonda `PRAGMA table_info` e `ALTER TABLE`). `memories` é criada à parte em
  `bifrost/memoria.py`.
- `bifrost/estado.py` exporta `phases`, `edges` e `reviews` para `.bifrost/estado.jsonl` e importa com `INSERT OR IGNORE`
  (aditivo). `bifrost/memoria.py` espelha a memória em `.bifrost/memoria.jsonl`, com id por conteúdo e tombstone.
- O sync (`bifrost/sync.py`) envia um snapshot do banco inteiro, então tabela nova viaja sem mudança.
- O servidor MCP (`bifrost/server.py`) lê `BIFROST_REPO` e `BIFROST_AGENT` do ambiente. Toda ferramenta passa por um wrapper
  (`_com_log`) que, se o código mudou, aplica `_avisar`: dict ganha a chave `aviso`, texto ganha uma nota.
- A CLI tem `bifrost wait --reviews|--inbox AGENTE|--ready AGENTE` (polling, exit 0 achou, 2 estourou o tempo),
  `bifrost watch --notify` (eventos da tabela `events`), `bifrost liberar-rodada` e `bifrost merge`. `_confirmar_ok_humano`
  exige stdin e stdout em TTY e `y` no prompt; o texto diz que não é fronteira de segurança contra quem tem o mesmo
  usuário do sistema.

## Decisões propostas

### D1. Tabela `messages` no `state.db`
Campos:
- `id` TEXT primário, gerado (tempo + aleatório).
- `sender` TEXT: sempre `BIFROST_AGENT`, ou `owner` só pelo terminal interativo.
- `recipient` TEXT: id de agente (`claude-1`), papel (`reviewer`, `implementer`) ou `owner`.
- `kind` com CHECK: `question`, `answer`, `note`, `ready`, `correction`, `authorization`.
- `subject` (até 200 caracteres) e `body` (até 8 KiB).
- `phase_id` e `review_id`, opcionais e com chave estrangeira. Se vier só `review_id`, a fase é derivada dele.
- `reply_to` opcional.
- `assumption` TEXT e `blocking` INTEGER, para pergunta que não bloqueia.
- `payload` TEXT JSON (campos do `ready` importado: branch, head, testes, arquivos).
- `scope` TEXT JSON e `expires_at` REAL, só para `authorization`.
- `origin` com CHECK: `session`, `terminal` ou `import`. `origin_ref` TEXT UNIQUE quando `origin = import`.
- `status` com CHECK: `unread`, `read`, `acked`.
- `created_at`, `read_at`, `acked_at`.

Índices: `(recipient, status)` parcial em `status <> 'acked'`, e `(review_id)`.

Evolução do esquema: tabela nova entra no `ESQUEMA` com `CREATE TABLE IF NOT EXISTS`, o que não altera banco existente.
Colunas futuras seguem o padrão do `_migrar`. Um bifrost antigo que abre um banco novo ignora a tabela.
- Descartado: `PRAGMA user_version` com migrações numeradas (rompe o padrão atual por uma tabela).
- Descartado: reaproveitar `events` como caixa de mensagens (é trilha de auditoria sem estado de leitura).

### D2. Sem `.bifrost/mensagens.jsonl` na primeira versão
- O sync de S3 já leva as mensagens, porque envia o banco inteiro.
- `bifrost state export/import` não ganha mensagens na v1. Quem retoma de `estado.jsonl` perde só o histórico de conversa.
- Descartado: JSONL versionado. Mensagem é conversa efêmera, não tem id por conteúdo; versionar em git expõe corpo
  (possível segredo), gera conflito de merge por `unread`/`acked` e abre caminho para forjar `authorization` editando o
  arquivo.
- Em aberto: `bifrost messages export` somente leitura, fora do git e sem `authorization`.

### D3. Entrega e visibilidade
Ferramentas MCP novas, sem alterar `inbox`:
- `send_message(to, kind, subject, body, phase?, review?, reply_to?, assumption?, blocking?)`. Recusa `kind =
  authorization` e remetente `owner`.
- `read_messages(status?, phase?, review?)`. Entrega o corpo, marca `unread` como `read` e devolve `untrusted: true`.
- `ack_message(id)`.

`inbox` fica intacto: mudar a forma quebra `tests/test_contrato_mcp.py` e o `outputSchema` (testes não rodados). Duas caixas
com `ack` diferentes é custo aceito; unificar fica em aberto.

Aviso de não lidas:
- Um segundo passo no wrapper de `_com_log`, ao lado de `_avisar`, acrescenta `mensagens_nao_lidas` (contagem, id e idade da
  mais antiga) a todo retorno dict e uma linha de nota a todo retorno texto, para o `BIFROST_AGENT` da sessão.
- O aviso leva só contagem, ids, remetente, `kind` e idade. Nunca assunto nem corpo (texto de terceiros).
- Retornos que não são dict nem texto não carregam o aviso (quais são: por confirmar).
- A leitura do aviso usa conexão de leitura e consulta indexada, sem renovar claim.
- `prime` ganha a seção "Mensagens pendentes", com id, `kind`, remetente e idade; o assunto sai entre marcas de "texto
  não confiável".
- `core.status` ganha, de forma aditiva, a contagem de não lidas por agente e a idade da mais antiga.
- `bifrost wait` ganha `--messages AGENTE`, no molde de `--inbox`. `bifrost watch --notify` passa a notificar eventos `message`.

Limite honesto:
- MCP é requisição e resposta. Nenhum mecanismo MCP acorda um agente ocioso.
- O que dá: o agente vê a mensagem na próxima chamada de qualquer ferramenta do bifrost, no `prime` ao abrir a sessão, e por
  um `bifrost wait --messages` em segundo plano (vale para o Claude Code; não confirmado para o Antigravity).
- O que não dá: entregar a agente que não chama ferramenta nem tem `wait` pendente. A mensagem fica `unread`, o painel
  mostra a idade, e o `watch --notify` avisa o dono.

### D4. Autorização do dono
- `bifrost authorize` só funciona com TTY interativo (reaproveita `_terminal_interativo`), mostra o texto e pede `y/N`.
- Grava `kind = authorization`, `sender = owner`, `origin = terminal`, com `scope` e `expires_at`.
- `scope` é `{acao, fase?, alvo?, usos}`; `acao` de lista fechada: `regerar`, `push`, `merge`, `golden`, `banco`, `s3`,
  `stg`, `prd`, `liberar-rodada`, `outro`.
- Validade padrão 24 h, máxima 7 dias; `usos` padrão 1.
- Nenhuma ferramenta MCP cria autorização. O agente consulta com `authorizations(acao, fase?)`, somente leitura. Registra
  o uso com `ack_message`, que decrementa os usos e grava evento. Sem autorização ativa, falha fechada.
- Limite honesto: o mesmo usuário do sistema ainda escreve direto no SQLite; não é fronteira de segurança (como o
  `--user-ok`). O ganho é tirar o caminho acidental e o pelo MCP, e deixar `origin` e `sender` auditáveis.
- Descartado: HMAC (a chave ficaria num arquivo que o agente também lê).
- Resposta importada (`origin = import`) nunca vale como autorização.

### D5. Anexar a review fechado e liberar rodada
- `correction`, `question` e `note` carregam `review_id`. A linha de `reviews` é imutável.
- `correction` só do revisor daquele review (`claimed_by`) ou do dono; `question` e `note`, de qualquer agente.
- `liberar-rodada`: o agente manda `question` com `phase_id`; o dono responde com `bifrost answer <id> --liberar N`, que
  numa transação chama `core.liberar_rodada` e grava `answer` e `authorization` (`acao = liberar-rodada`). O comando
  `bifrost liberar-rodada` continua e também grava a mensagem.
- Se hoje `bifrost liberar-rodada` exige TTY: não confirmado. A proposta é exigir.

### D6. Migração do bilhete
- `bifrost messages import-handoff <pasta .handoff>`: somente leitura na origem, `--apply` para gravar (padrão é simulação).
  Idempotente por `origin_ref` (nome do arquivo).
- Mapas: `perguntas/*.json` → `question`; `para-claude/*.json` → `ready` (resto em `payload`); `respostas/*.md` → `answer`.
  Nada importado vira `authorization`. Formatos de `perguntar.sh` e de `respostas/*.md` por confirmar na M6.
- Remetente `gemini`/`claude` do JSON versus `BIFROST_AGENT` (`gemini-1`/`claude-1`): mapa configurável.
- Convivência de 2 a 3 dias úteis; depois os scripts viram invólucros da CLI e a `.handoff/` fica congelada; remoção na
  semana seguinte.
- Edições no workspace: `GEMINI.md` e `.agent/rules/HANDOFF.md` passam a mandar usar `send_message`, `read_messages`,
  `ack_message` e `authorizations`; `docs/agentes-por-etapa.md` ganha uma linha.

### D7. Segurança e abuso
- Remetente vem de `BIFROST_AGENT`; nenhum parâmetro escolhe `sender`. `owner` é reservado.
- `body` até 8 KiB, `subject` até 200; caracteres de controle removidos; `kind` e `recipient` validados. Teto: 50 não
  lidas por remetente→destinatário e 200 no total.
- Nada do corpo é executado nem usado como caminho ou comando. Mensagem é dado, nunca instrução: toda leitura devolve
  `untrusted: true`. A regra entra no `GEMINI.md` e no `CLAUDE.md` do workspace.
- O painel escapa todo HTML de corpo e assunto.

### D8. Painel
- O `panorama` (U4 do painel) traz, por projeto, `mensagens: {nao_lidas, mais_antiga_s, por_destinatario,
  autorizacoes_ativas}`.
- Selo de pendentes, idade da mais antiga e vínculo com review ou fase; corpo só em detalhe, escapado.
- Somente leitura: para responder, mostra o comando `bifrost answer` com botão de copiar.
- Banco aberto em modo somente leitura; projeto sem `.bifrost/` mostra "sem mensagens", sem criar banco.

## Fora de escopo
- Chat em tempo real, streaming, "digitando".
- Notificação para fora da máquina (e-mail, Slack, push).
- Criptografia de corpo ou de banco.
- Entrega a agente ocioso (limite do MCP).
- Mensagens versionadas em git.
- Autenticação forte do dono contra o mesmo usuário do sistema.
- Responder mensagens pelo painel.

## Unidades

| Unidade | O que entrega | Arquivos | Depende de | Estimativa |
|---|---|---|---|---|
| M1 | Tabela `messages`, núcleo (`enviar`, `ler`, `ack`, validações, tetos) | `bifrost/core.py`, novo `bifrost/mensagens.py`, `tests/test_mensagens.py` | nenhuma | 0,5 a 1 dia |
| M2 | `send_message`, `read_messages`, `ack_message` e aviso em toda resposta | `bifrost/server.py`, `tests/test_server.py`, `tests/test_contrato_mcp.py` | M1 | 1 dia |
| M3 | `prime` com pendentes, `status` com contagem, `wait --messages`, evento e `watch --notify` | `bifrost/memoria.py`, `bifrost/core.py`, `bifrost/cli.py` | M1 | 0,5 dia |
| M4 | `bifrost authorize` (TTY), `authorizations`, uso por `ack_message` | `bifrost/cli.py`, `bifrost/mensagens.py`, `bifrost/server.py` | M1, M2 | 1 dia |
| M5 | Vínculo a review fechado e `liberar-rodada` como mensagem | `bifrost/core.py`, `bifrost/cli.py`, `bifrost/mensagens.py` | M1, M4 | 1 dia |
| M6 | Importador `import-handoff` | `bifrost/mensagens.py`, `bifrost/cli.py` | M1 | 0,5 a 1 dia |
| M7 | Migração do workspace: invólucros, `GEMINI.md`, `HANDOFF.md`, `docs/agentes-por-etapa.md` | workspace extrator-calculos | M2, M4, M5, M6 | 0,5 dia |
| M8 | Painel mostra mensagens | `bifrost/panel/`, `panorama` | M1, M3, U1 e U4 do painel | 0,5 a 1 dia |
| M9 | README do bifrost (seção de mensagens) | `README.md` | M2 a M5 | 0,25 dia |

Total: cerca de 5,5 a 7,5 dias de agente (estimativa sem medição).

Ordem entre as trilhas:
- M1 e U1 do painel andam em paralelo (arquivos diferentes).
- `bifrost/cli.py` e `bifrost/server.py` são tocados por M2 a M6 e por U1, U4 e U5 do painel: serializar por arquivo.
- M8 espera `panorama` (U4 do painel) e M1. U2, U3 e U6 do painel não dependem de mensagens.

Critérios de aceite por unidade:
- M1: `abrir` num banco existente cria `messages` sem tocar nas outras tabelas; corpo maior que 8 KiB e `kind` inválido
  são recusados; o 51º recado não lido do mesmo remetente ao mesmo destinatário é recusado; ler muda `unread` para
  `read` sem apagar; só `ack` marca `acked`.
- M2: o remetente é sempre o `BIFROST_AGENT`; `kind = authorization` e remetente `owner` falham; toda resposta dict e texto
  ganha o aviso quando há não lida e não ganha quando não há; o aviso não contém assunto nem corpo; `read_messages`
  devolve `untrusted: true`; `pyright` estrito e `ruff` limpos.
- M3: `prime` lista pendentes sem corpo; `status` traz a contagem aditiva; `wait --messages A` sai com 0 ao chegar
  mensagem e com 2 no tempo esgotado, sem alterar `read`; `watch --notify` notifica evento `message`.
- M4: sem TTY, `bifrost authorize` falha com a mesma mensagem do `merge`; `authorizations` não devolve vencida nem gasta;
  nenhuma ferramenta MCP cria `authorization`; resposta importada nunca aparece em `authorizations`.
- M5: `correction` de quem não é o revisor é recusada; a linha de `reviews` não muda; `bifrost answer --liberar 1` aumenta o
  teto e grava `answer` e `authorization` na mesma transação, e uma falha desfaz as duas.
- M6: rodar duas vezes importa uma vez só; a simulação não grava; a origem não muda (hash da pasta igual).
- M7: `GEMINI.md` e `HANDOFF.md` não citam mais `.handoff/` como canal; cada invólucro chama a CLI e avisa a depreciação.
- M8: o `panorama` mostra mensagens por projeto; corpo com `<script>` aparece escapado; projeto sem `.bifrost/` não cria banco.

Menor primeiro passo útil: M1 mais M2. Um agente já manda e lê mensagem e vê o aviso em toda resposta, sem mexer na CLI.

## Critérios de aceite
1. Agente A envia pergunta ao B; a próxima resposta de qualquer ferramenta do B traz o aviso (teste de M2).
2. Ler não apaga: a mensagem fica pendente até `ack_message` (teste de M1).
3. `authorization` só nasce em terminal interativo e some após a validade (testes de M4).
4. Correção a review fechado aparece ligada ao review sem alterar o veredito (teste de M5).
5. O importador reproduz as notas atuais do workspace sem tocar na origem (teste de M6).
6. O painel mostra pendentes por projeto e idade da mais antiga (teste de M8).
7. Corpo de mensagem nunca é executado nem renderizado como HTML (testes de M2 e M8).

## Riscos e decisões em aberto

| Item | Impacto | Mitigação ou pergunta |
|---|---|---|
| Agente ocioso não vê nada | alto | Documentar o limite; `wait --messages` em segundo plano; `watch --notify` para o dono. Confirmar no Antigravity |
| Aviso em toda resposta vira ruído | médio | Só contagem, id e idade; sem corpo |
| Mesmo usuário do sistema forja `authorization` no SQLite | médio | Mesmo limite do `--user-ok`; auditar por `origin` e `sender` |
| `bifrost liberar-rodada` exige TTY hoje? | médio | Não confirmado; dono decide se passa a exigir |
| Duas caixas (`inbox` de vereditos e `read_messages`) | baixo | Aceito na v1; unificar com contrato estável |
| Mensagens fora de `estado.jsonl` | médio | Perde histórico ao retomar por arquivo; dono decide `messages export` |
| Remetente `gemini` do bilhete versus `gemini-1` | baixo | Mapa configurável no importador |
| Prompt injection pelo corpo | alto | `untrusted: true`, texto fixo, sem execução, teto de tamanho |
| Colisão de `cli.py` e `server.py` com o painel | médio | Serializar por arquivo |

## Não verificado pelo planejamento
- `tests/test_contrato_mcp.py`, `tests/test_contrato_json.py` e `tests/test_server.py` não foram lidos (chaves de `status`,
  chave extra nos retornos).
- Quais ferramentas MCP não retornam dict nem texto.
- Se `bifrost liberar-rodada` exige TTY hoje.
- Conteúdo de `perguntar.sh`, `respostas.sh` e formato de `respostas/*.md`.
- Se o Antigravity acorda a sessão quando um comando em segundo plano termina.

## Como retomar
1. Criar a worktree: `git worktree add ../bifrost-mensagens -b feat/mensagens main`.
2. Começar por M1 com teste vermelho em `tests/test_mensagens.py`.
3. Rodar `uv run pytest -q`, `uv run pyright` e `uv run ruff check bifrost tests`.
4. Antes de M2, ler `tests/test_contrato_mcp.py` para ver o que fixa o formato dos retornos.
