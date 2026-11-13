+++
id = "bifrost-painel-local"
title = "Painel local de planos, specs e fases dentro do bifrost"
kind = "plan"
status = "draft"
owner = "raldney"
area = "painel"
created_at = 2026-11-04
updated_at = 2026-11-04
depends_on = []
+++

# Painel local de planos, specs e fases dentro do bifrost

## Objetivo
Levar o painel que acompanha planos, specs e fases para dentro do bifrost, como um recurso opcional que roda **só na máquina
do usuário**: `bifrost panel` sobe o painel, e uma ferramenta do MCP pode lançá-lo sob demanda. O painel mostra o andamento
de vários projetos e reflete o estado real dos planos.

## Estado atual
- O painel existe como projeto à parte, em `~/Projects/painel-projetos` (repositório git local, sem remoto): 2.208 linhas
  de Python em `painel/` (`casa`, `config`, `leitura`, `montagem`, `paginas`, `projeto`, `servidor`), `painel.css` e
  `painel.js` em `painel/static/`, e 64 testes que passam. Só biblioteca padrão; escuta apenas em `127.0.0.1`; só lê.
- Ele lê o estado de cada projeto por `bifrost state export` em subprocesso. Em um repositório que o bifrost não conhece,
  esse comando **cria um banco vazio** em `~/.local/state/bifrost/`.
- Ele tem três níveis por projeto, cada um com selo: `bifrost (banco vivo)` ou `bifrost (arquivo defasado)`, `só documentos`
  e `só git`. A visão geral reúne todos os projetos. Reconcilia fases mescladas no git que o bifrost não registrou.
- A descoberta de projetos (`descobrir`) só lista repositórios com `.bifrost/`, `docs/plans` ou `docs/specs`. Os projetos são
  configurados à mão em `projetos.toml`, que fica fora do git.
- A `main` do bifrost já traz o sync do estado com S3 (`bifrost sync`) e o `bifrost docs check`, com o normalizador de chaves
  em `bifrost/frontmatter.py` (`normalizar` e `separar`). O núcleo do bifrost não tem dependência de runtime; só o extra `server`
  traz o SDK do MCP. O `pyright` do bifrost é estrito.
- Há um servidor MCP por sessão de cliente (Claude Code e Antigravity ao mesmo tempo gera dois processos).
- Existe um plano irmão, `bifrost-mensagens` (`docs/plans/mensagens-do-bifrost.md`), que traz a tabela `messages` no `state.db`. O painel e o `panorama` passam a lê-la.

## Decisões tomadas
1. **Nada de hospedagem.** O painel roda localmente, na máquina do usuário, em `127.0.0.1`.
2. **Só leitura.** A página nunca executa comando que escreve. Para `merge`, `plan sync`, `abandon`, `sync push` e
   `state import`, ela mostra o comando exato com botão de copiar, e o dono roda no terminal. O `merge` exige terminal
   interativo e confirmação do dono, e a página não pode contornar isso.
3. **Um processo de painel por máquina**, controlado por um arquivo de PID. Encerrar sempre pelo PID guardado, nunca por
   `pkill`.
4. **O MCP só lança o painel e consulta dados.** Não há servidor HTTP dentro do processo do MCP.
5. **Mensagens são lidas, nunca escritas pelo painel.** A página mostra pendentes e o comando exato (`bifrost answer`, `bifrost authorize`) com botão de copiar. Corpo de mensagem é escapado.

## Fora de escopo
- Hospedar o painel ou expô-lo fora de `127.0.0.1`.
- Ações de escrita pela página (`merge`, `abandon`, `state import`, `sync pull --forcar`).
- Autenticação e múltiplos usuários.
- Responder, autorizar ou dar ack em mensagem pela página.

## Unidades
Ordem: U1, depois U2 e U3, depois U4, depois U5, depois U7 (quando M1 e M3 do plano de mensagens estiverem prontos), e U6 por último.

| Unidade | O que entrega | Depende de |
|---|---|---|
| U1 | Painel absorvido no bifrost como `bifrost panel` | nenhuma |
| U2 | Descoberta e registro de projetos melhores | U1 |
| U3 | Painel lê as chaves canônicas e mostra os avisos do `docs check` | U1 |
| U4 | Ferramentas do MCP somente leitura: `panorama` e `docs_check` | U1 |
| U5 | Ferramentas do MCP `abrir_painel` e `parar_painel` | U1, U4 |
| U6 | Verificação do que ficou sem ver no painel | U1 a U5 e U7 |
| U7 | Painel e `panorama` mostram mensagens pendentes, idade da mais antiga e vínculo com fase ou review | U1, U4, M1 e M3 de `bifrost-mensagens` |

### U1: absorver o painel no bifrost
- Código em `bifrost/panel/`, com `bifrost panel [--abrir] [--porta N]`. Sem dependência nova de runtime.
- Lê o banco do bifrost em modo somente leitura pelo núcleo, sem subprocesso, e usa `frontmatter.normalizar` em vez de uma
  cópia do parser.
- `pyright` estrito com 0 erros, `ruff` limpo, e os 64 testes portados mais os novos.
- O leitor do banco nunca assume o conjunto de tabelas: a ausência de `messages` não é erro (banco de bifrost antigo).
- HTML sem nenhum recurso externo (nenhum `http://` ou `https://` em `src`, `href`, `@import` ou `url()`).
- Interface em português; README do bifrost, em inglês, ganha a seção do painel.

### U2: descoberta e registro
- Reconhecer documentação em `docs/*.md` e `CLAUDE.md`, aceitar mais de uma raiz de busca e listar na casa os projetos
  detectados e ainda não acompanhados.
- **Nunca criar banco em repositório sem `.bifrost/`**: abrir o banco em modo somente leitura e tratar a ausência como
  "sem bifrost".

### U3: chaves canônicas e avisos
- Ler `owner`, `updated_at`, `kind` e `status` dos planos e mostrar o `status` declarado, o dono e a idade.
- Mostrar, por plano, os avisos do `bifrost docs check` agrupados por regra.

### U4: ferramentas de consulta do MCP
- `panorama`: estado consolidado de todos os projetos registrados. `docs_check`: resultado do `docs check` num caminho.
- Somente leitura, com testes. Nenhuma escreve em banco, em arquivo ou em git.
- `panorama` reserva a chave `mensagens` por projeto; até a U7 ela vem vazia ou ausente, sem erro.

### U5: lançar e parar o painel pelo MCP
- `abrir_painel` é idempotente: se o painel já responde, devolve a URL; senão sobe `bifrost panel` desanexado e devolve URL e
  PID. `parar_painel` encerra pelo PID guardado.
- Instância única por arquivo de PID e checagem de porta.
- Teste do ciclo de vida: o processo do painel sobrevive ao encerramento do cliente MCP? Registrar a decisão.

### U6: verificação pendente
Conferir, numa janela real do navegador: clique no seletor de projeto, interação do grafo, botões de copiar, tema claro,
persistência de filtros e aba entre projetos, recarga de 30 s com o estado restaurado, a Linha do tempo em 390 px e os
alvos `make servir`, `make descobrir` e `make test`, e o selo de mensagens com 0, 1 e muitas pendentes.

### U7: mensagens no painel
Selo de pendentes por projeto; idade da mais antiga não lida; vínculo com a fase e o review; autorizações ativas; corpo em detalhe, com HTML escapado; comando para responder com botão de copiar. Teste: corpo com `<script>` aparece escapado; projeto sem `.bifrost/` não cria banco.

## Critérios de aceite do plano
1. `bifrost panel --abrir` abre o painel com todos os projetos do registro, cada um com o selo da fonte correta.
2. Um projeto sem `.bifrost/` aparece como "só documentos" ou "só git" e **não** cria banco em `~/.local/state/bifrost/`.
3. Os planos mostram `status`, dono e idade, e os avisos do `docs check`.
4. As ferramentas `panorama`, `docs_check`, `abrir_painel` e `parar_painel` respondem no Claude Code e no Antigravity.
5. Encerrar o painel pela ferramenta não deixa processo órfão nem usa `pkill`.
6. Com mensagem não lida, o painel mostra o selo, a idade e o vínculo; o corpo aparece escapado.

## Riscos e decisões em aberto
- Onde mora o registro de projetos: por usuário (`~/.config/bifrost/`) ou por repositório (`.bifrost/config.toml`)?
- Porta padrão: 8765 pode colidir com outro serviço local; definir como detectar e como avisar.
- Se o processo do painel sobrevive ao cliente MCP, ele precisa de um jeito claro de ser encerrado.
- O bifrost é documentado em inglês e o painel em português; definir se a interface acompanha a branch de tradução.
- Se o Antigravity consegue chamar as ferramentas do MCP do bifrost da mesma forma que o Claude Code.
- Chave de repositório por nome: dois projetos com o mesmo nome em organizações diferentes podem colidir.
- Conflito de arquivos com `bifrost-mensagens` em `bifrost/cli.py` e `bifrost/server.py`: serializar por arquivo, não por plano.

## Como retomar
1. Criar a worktree: `git worktree add ../bifrost-panel -b feat/panel main` (a partir do bifrost).
2. Ler o código de partida em `~/Projects/painel-projetos/painel/` e os testes em `tests/`.
3. Começar por U1, com teste vermelho primeiro, e rodar `uv run pytest -q`, `uv run pyright` e `uv run ruff check bifrost tests`.
