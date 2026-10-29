"""Revisor automático: espera reviews pendentes, revisa cada um com um agente headless e grava o veredito.

Cada review vira uma chamada `claude -p` (modelo Sonnet por padrão) com um prompt adversarial: o revisor roda
testes e mutações numa cópia descartável, confere escopo e dado pessoal e termina com um bloco JSON.
Guardas que o código impõe, não o revisor:
- nunca grava `merged` (só o `integrar.sh`, pelo dono);
- `approved` só vale sem nenhum achado; achado BLOQUEANTE ou IMPORTANTE força `changes_requested`;
- depois de `max_rodadas` devoluções da mesma fase, grava `blocked` e para (decisão do dono);
- saída que não é JSON válido não grava nada (a reserva vence e o review volta à fila, até `tentativas`);
- orçamento por review e total em dólares (`--max-budget-usd` do cliente + contagem aqui).
A saída bruta de cada revisão fica em `<estado>/autorevisor/review-<id>.md`.
"""

import json
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ponte import core
from ponte.log import registrar

FERRAMENTAS = (
    "Read", "Grep", "Glob", "Bash(git:*)", "Bash(uv:*)", "Bash(make:*)", "Bash(python3:*)",
    "Bash(timeout:*)", "Bash(sed:*)", "Bash(cp:*)", "Bash(cd:*)", "Bash(ls:*)", "Bash(rm:-rf /tmp/rev-*)",
)  # fmt: skip

PROMPT = """Você é revisor ADVERSARIAL e independente (use a skill `adversarial-reviewer` se disponível) da fase **{fase}** ({titulo}), review {review} do ponte. Quem implementou foi o agente `{autor}`: não confie no resumo dele, prove no código.

ONDE: worktree {worktree} (branch {branch}, commit {head}, base {base}). Diff: `git -C {worktree} diff origin/{base}...HEAD`. SOMENTE LEITURA no worktree da fase: não edite, não commite, não faça push. Pode rodar testes com `cd {worktree}/backend && uv run --frozen pytest ...`. Mutações só numa CÓPIA descartável (`git worktree add /tmp/rev-{review} {head}`; mute lá; depois `git worktree remove --force /tmp/rev-{review}`).

SPEC: leia inteira {spec} e as regras docs/plans/unidades/_comum.md (repo {repo}).

RESUMO DO AUTOR (desconfie): {resumo}
TESTES QUE O AUTOR DIZ TER RODADO: {testes}

VERIFIQUE, COM EVIDÊNCIA: (1) cada requisito e critério de aceite da spec tem teste que FALHA sem a mudança (cite o teste; procure teste vazio, tautológico ou que copia a implementação); (2) aplique no mínimo 5 mutações plausíveis na cópia e confirme que algum teste falha em cada, relate as que sobrevivem; (3) comportamento: se é refatoração, o antes e o depois são idênticos; (4) escopo: o diff toca só arquivos do `toca` da spec; (5) ruff format --check, ruff check, pyright/`make lint-novos` nos arquivos alterados; dado pessoal em código, testes ou commit; commit sem Co-Authored-By; (6) rode os testes do trecho. Seja cético com todo número que o autor informou: reconfira.

TERMINE sua resposta com UM bloco JSON (e nada depois dele), neste formato exato:
```json
{{"veredito": "approved" | "changes_requested" | "blocked",
  "notes": "resumo curto do que foi verificado e do que NÃO foi",
  "findings": [{{"severidade": "BLOQUEANTE" | "IMPORTANTE" | "MENOR", "file": "caminho", "line": 1, "problem": "o que está errado", "expected": "como corrigir"}}]}}
```
Use `approved` só se não houver achado BLOQUEANTE nem IMPORTANTE (menores podem ir em findings). Use `blocked` só se a abordagem estiver errada; nesse caso explique em notes."""

Executar = Callable[[Sequence[str], Path, int], tuple[int, str]]


def executar_real(cmd: Sequence[str], cwd: Path, timeout: int) -> tuple[int, str]:
    r = subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    return r.returncode, r.stdout or r.stderr


def _spec_da_fase(fase: sqlite3.Row, repo: Path) -> str:
    m = re.search(r"(/\S*SPEC-\S+?\.md)", fase["instructions"] or "")
    return m.group(1) if m else f"(spec de {fase['id']}: veja {repo}/docs/specs)"


def montar_prompt(con: sqlite3.Connection, repo: Path, review: sqlite3.Row) -> str:
    f = con.execute("SELECT * FROM phases WHERE id=?", (review["phase_id"],)).fetchone()
    return PROMPT.format(
        fase=f["id"], titulo=f["title"], review=review["id"], autor=review["implemented_by"],
        worktree=f["worktree"] or f"{repo}/.claude/worktrees/{f['branch'].replace('/', '-')}",
        branch=f["branch"], head=review["head_sha"], base=f["base_branch"],
        spec=_spec_da_fase(f, repo), repo=repo,
        resumo=(review["summary"] or "")[:1500], testes=(review["tests"] or "")[:800],
    )  # fmt: skip


def extrair_veredito(texto: str) -> dict[str, Any]:
    """O último bloco ```json da resposta, validado. Levanta ErroPonte se não servir."""
    blocos = re.findall(r"```json\s*(\{.*?\})\s*```", texto, flags=re.DOTALL)
    if not blocos:
        raise core.ErroPonte("a resposta do revisor não traz o bloco JSON final")
    try:
        d = json.loads(blocos[-1])
    except ValueError as e:
        raise core.ErroPonte(f"bloco JSON inválido: {e}") from e
    if d.get("veredito") not in {"approved", "changes_requested", "blocked"}:
        raise core.ErroPonte(f"veredito inválido: {d.get('veredito')!r}")
    if not isinstance(d.get("findings", []), list):
        raise core.ErroPonte("findings deve ser uma lista")
    return d


def decidir(d: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    """Aplica as guardas ao veredito do revisor: devolve (veredito, notas, achados a gravar)."""
    achados = [
        {"file": a.get("file", "?"), "line": int(a.get("line") or 1),
         "problem": f"{a.get('severidade', 'IMPORTANTE')}: {a.get('problem', '?')}",
         "expected": a.get("expected", "?")}
        for a in d.get("findings", [])
    ]  # fmt: skip
    graves = [
        a
        for a in d.get("findings", [])
        if a.get("severidade", "IMPORTANTE") in ("BLOQUEANTE", "IMPORTANTE")
    ]
    notas = f"[revisor automatico] {d.get('notes', '')}"
    v = d["veredito"]
    if v == "approved" and graves:
        return "changes_requested", notas + " (approved rebaixado: ha achado grave)", achados
    if v == "changes_requested" and not achados:
        achados = [
            {
                "file": "?",
                "line": 1,
                "problem": "revisor pediu mudancas sem detalhar",
                "expected": "ver notes",
            }
        ]
    if v == "blocked" and not d.get("notes", "").strip():
        notas += " bloqueada pelo revisor"
    return v, notas, achados


def rodadas_devolvidas(con: sqlite3.Connection, fase_id: str) -> int:
    return con.execute(
        "SELECT COUNT(*) FROM reviews WHERE phase_id=? AND verdict='changes_requested'", (fase_id,)
    ).fetchone()[0]


def revisar_um(  # noqa: PLR0913
    con: sqlite3.Connection, repo: Path, review: sqlite3.Row, *, agente: str, modelo: str,
    orcamento: float, max_rodadas: int, saida_dir: Path, executar: Executar, dry_run: bool,
    extras: frozenset[str] = frozenset(),
) -> dict[str, Any]:  # fmt: skip
    rid, fase = review["id"], review["phase_id"]
    if rodadas_devolvidas(con, fase) >= max_rodadas + (1 if fase in extras else 0):
        registrar(
            f"review {rid} ({fase}): teto de {max_rodadas} devoluções; grava blocked e para",
            quem="autorevisor",
        )
        if not dry_run:
            core.claim_review(con, agente, rid)
            core.submit_review(con, repo, agente, rid, "blocked", fetch=False,
                               notes=f"[revisor automatico] teto de {max_rodadas} rodadas de changes_requested: decisao do dono")  # fmt: skip
        return {"review": rid, "veredito": "blocked", "motivo": "teto de rodadas", "custo": 0.0}
    prompt = montar_prompt(con, repo, review)
    if dry_run:
        registrar(
            f"review {rid} ({fase}): DRY-RUN, não chamaria o revisor ({len(prompt)} caracteres de prompt)",
            quem="autorevisor",
        )
        return {"review": rid, "veredito": "dry-run", "custo": 0.0}
    core.claim_review(con, agente, rid)
    registrar(
        f"review {rid} ({fase}) de {review['implemented_by']}: chamando o revisor ({modelo}, até US$ {orcamento})",
        quem="autorevisor",
    )
    cmd = ["claude", "-p", prompt, "--model", modelo, "--output-format", "json", "--max-budget-usd", str(orcamento),
           "--no-session-persistence", "--allowedTools", ",".join(FERRAMENTAS)]  # fmt: skip
    t0 = time.time()
    rc, saida = executar(cmd, repo, 1800)
    saida_dir.mkdir(parents=True, exist_ok=True)
    (saida_dir / f"review-{rid}.md").write_text(saida, encoding="utf-8")
    custo, texto = 0.0, saida
    try:
        env = json.loads(saida)
        custo, texto = float(env.get("total_cost_usd") or 0), env.get("result", "")
    except ValueError:
        pass
    registrar(
        f"review {rid}: revisor terminou em {int(time.time() - t0)}s (código {rc}, US$ {custo:.2f}); saída em {saida_dir}/review-{rid}.md",
        quem="autorevisor",
    )
    d = extrair_veredito(texto)
    v, notas, achados = decidir(d)
    core.submit_review(
        con, repo, agente, rid, v, notes=notas, findings=achados or None, fetch=False
    )
    registrar(
        f"review {rid} ({fase}): veredito gravado = {v} ({len(achados)} achados)",
        quem="autorevisor",
    )
    return {"review": rid, "veredito": v, "achados": len(achados), "custo": custo}


def mesclar(
    con: sqlite3.Connection, repo: Path, review_id: int, script: Path, executar: Executar
) -> bool:
    """Roda o `integrar.sh` da fase aprovada (merge na branch de integração, sem deploy).

    Só por delegação explícita do dono (`--merge`). Fase crítica nunca é mesclada aqui."""
    r = con.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone()
    f = con.execute("SELECT * FROM phases WHERE id=?", (r["phase_id"],)).fetchone()
    if r["criticality"] == "critica":
        registrar(
            f"{f['id']}: fase crítica, o merge exige o OK do dono; não mesclo", quem="autorevisor"
        )
        return True
    m = re.fullmatch(r"feat/pjc-(.+)", f["branch"] or "")
    if m is None:
        registrar(
            f"{f['id']}: branch {f['branch']!r} fora do padrão feat/pjc-<id>; não mesclo",
            quem="autorevisor",
        )
        return True
    msg = f"merge: UT {f['phase']} {f['title']}"
    registrar(f"{f['id']}: mesclando com {script.name} (leva alguns minutos)", quem="autorevisor")
    rc, saida = executar([str(script), m.group(1), str(review_id), msg], repo, 2400)
    registrar(f"{f['id']}: integrar.sh terminou com código {rc}", quem="autorevisor")
    for linha in saida.strip().splitlines()[-4:]:
        registrar(f"  {linha[:150]}", quem="autorevisor")
    return rc == 0


def rodar(  # noqa: PLR0913
    con: sqlite3.Connection, repo: Path, *, agente: str = "claude-1", modelo: str = "sonnet",
    intervalo: int = 20, max_rodadas: int = 3, orcamento_review: float = 2.0,
    orcamento_total: float = 15.0, tentativas: int = 2, uma_vez: bool = False, dry_run: bool = False,
    executar: Executar = executar_real, dormir: Callable[[float], None] = time.sleep,
    extras: frozenset[str] = frozenset(), mesclar_aprovadas: bool = False,
    integrar: Path | None = None,
) -> list[dict[str, Any]]:  # fmt: skip
    saida_dir = core.caminho_estado(repo).parent / "autorevisor"
    gasto, resultados, falhas = 0.0, [], {}
    ultimo_batimento = time.time()
    registrar(
        f"autorevisor: agente {agente}, modelo {modelo}, orçamento US$ {orcamento_total}, teto {max_rodadas} rodadas, consulta a cada {intervalo}s",
        quem="autorevisor",
    )
    while True:
        pendentes = core.list_pending(con)
        for p in pendentes:
            rid = p["review"]
            if falhas.get(rid, 0) >= tentativas:
                continue
            if gasto >= orcamento_total:
                registrar(
                    f"orçamento total de US$ {orcamento_total} esgotado (gasto {gasto:.2f}); parando",
                    quem="autorevisor",
                )
                return resultados
            row = con.execute("SELECT * FROM reviews WHERE id=?", (rid,)).fetchone()
            try:
                r = revisar_um(con, repo, row, agente=agente, modelo=modelo, orcamento=orcamento_review,
                               max_rodadas=max_rodadas, saida_dir=saida_dir, executar=executar, dry_run=dry_run,
                               extras=extras)  # fmt: skip
            except (core.ErroPonte, subprocess.TimeoutExpired, OSError) as e:
                falhas[rid] = falhas.get(rid, 0) + 1
                registrar(
                    f"review {rid}: FALHOU ({e}); tentativa {falhas[rid]}/{tentativas}",
                    quem="autorevisor",
                )
                continue
            gasto += r.get("custo", 0.0)
            resultados.append(r)
            if mesclar_aprovadas and r.get("veredito") == "approved":
                script = integrar or repo / "docs/plans/unidades/ferramentas/integrar.sh"
                if not mesclar(con, repo, rid, script, executar):
                    registrar(
                        "o merge falhou: PARO o autorevisor (veja o log do integrar.sh)",
                        quem="autorevisor",
                    )
                    return resultados
        if uma_vez:
            return resultados
        if time.time() - ultimo_batimento >= 60:
            ultimo_batimento = time.time()
            registrar(
                f"vivo: nenhum review pendente (revisados {len(resultados)}, gasto US$ {gasto:.2f})",
                quem="autorevisor",
            )
        dormir(intervalo)
