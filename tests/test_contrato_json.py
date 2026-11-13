"""Contrato dos NOMES DE CAMPOS do JSON (MCP e CLI): outros repositórios os leem.

O texto das mensagens pode mudar (tradução); as chaves não. Cada ferramenta e cada comando da CLI
tem aqui o conjunto literal de chaves de nível superior (e das listas de objetos aninhados)."""

import json
from pathlib import Path
from typing import Any

from bifrost import cli, core, plano
from tests.conftest import commitar
from tests.test_plano import ficha
from tests.test_server import conversar, dados
from tests.test_server import fase as fase_dict


def _ks(obj: Any) -> list[str]:
    return sorted(obj)


def test_chaves_das_ferramentas_mcp(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.semear(
        con, repo, [fase_dict("a", lane="A", touches=["a.txt"]), fase_dict("b", blocked_by=["a"])]
    )
    con.close()
    obtido: dict[str, Any] = {}

    async def implementador(s):
        obtido["whoami"] = _ks(dados(await s.call_tool("whoami", {})))
        st = dados(await s.call_tool("status", {}))
        obtido["status"] = (_ks(st), _ks(st["fases"][0]))
        rw = dados(await s.call_tool("ready_work", {}))
        obtido["ready_work"] = (_ks(rw), _ks(rw["fila"][0]), _ks(rw["aguardando"][0]))
        ini = dados(await s.call_tool("start_phase", {"phase_id": "a"}))
        obtido["start_phase"] = _ks(ini)
        commitar(Path(ini["worktree"]), "a.txt")
        pedido = {"summary": "x", "tests": "y", "cwd": ini["worktree"]}
        rr = dados(await s.call_tool("request_review", pedido))
        obtido["request_review"] = _ks(rr)
        obtido["remember"] = _ks(dados(await s.call_tool("remember", {"fact": "f"})))
        obtido["prime"] = _ks(dados(await s.call_tool("prime", {})))
        ag = dados(await s.call_tool("agents", {}))
        obtido["agents"] = (_ks(ag), _ks(ag["online"][0]))
        obtido["wait_for"] = _ks(
            dados(await s.call_tool("wait_for", {"what": "inbox", "timeout_s": 1}))
        )
        obtido["inbox_vazio"] = _ks(dados(await s.call_tool("inbox", {})))
        return rr["review"]

    review = conversar(repo, db, "g1", implementador)

    async def revisor(s):
        p = dados(await s.call_tool("list_pending", {}))
        obtido["list_pending"] = (_ks(p), _ks(p["reviews"][0]))
        obtido["claim_review"] = _ks(
            dados(await s.call_tool("claim_review", {"review_id": review}))
        )
        achado = {"severity": "MENOR", "file": "a.txt", "line": 1, "problem": "p", "expected": "e"}
        veredito = {
            "review_id": review,
            "verdict": "changes_requested",
            "notes": "n",
            "findings": [achado],
        }
        obtido["submit_review"] = _ks(dados(await s.call_tool("submit_review", veredito)))

    conversar(repo, db, "c1", revisor)

    async def leitor(s):
        ib = dados(await s.call_tool("inbox", {}))
        obtido["inbox"] = (_ks(ib), _ks(ib["mensagens"][0]))
        obtido["ack"] = _ks(dados(await s.call_tool("ack", {"review_id": review})))

    conversar(repo, db, "g1", leitor)

    assert obtido == {
        "whoami": ["agente", "codigo_mudou", "ferramentas", "iniciado_em", "repo", "versao"],
        "status": (["fases", "mescladas"], ["agente", "branch", "id", "lane", "status"]),
        "ready_work": (
            ["agent", "aguardando", "ativas", "fila", "mescladas"],
            ["acao", "fase", "prioridade", "titulo"],
            ["fase", "motivo"],
        ),
        "start_phase": [
            "base_branch",
            "branch",
            "env",
            "fase",
            "instructions",
            "lane",
            "plan_path",
            "reaproveitado",
            "touches",
            "worktree",
        ],
        "request_review": ["arquivos", "commits", "criticidade", "fase", "head_sha", "review"],
        "remember": ["id"],
        "prime": ["result"],
        "agents": (
            ["online"],
            ["agent", "client", "conectado_ha_s", "cwd", "pid", "session", "ultimo_sinal_ha_s"],
        ),
        "wait_for": ["achou", "dados"],
        "inbox_vazio": ["mensagens"],
        "list_pending": (
            ["reviews"],
            [
                "arquivos",
                "base_branch",
                "branch",
                "criticidade",
                "fase",
                "head_sha",
                "implementado_por",
                "review",
                "stat",
                "summary",
                "tests",
                "titulo",
            ],
        ),
        "claim_review": ["assumido_por", "review"],
        "submit_review": ["fase", "review", "veredito"],
        "inbox": (["mensagens"], ["fase", "findings", "notes", "review", "veredito"]),
        "ack": ["confirmado", "review"],
    }


def test_chaves_da_saida_json_da_cli(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    unidades = tmp_path / "docs" / "plans" / "unidades"
    unidades.mkdir(parents=True)
    (unidades / "_comum.md").write_text("# comum\n")
    ficha(unidades, "0-1", id='"p-0.1"', titulo='"Base"', toca='["a.txt"]')
    plano_md = tmp_path / "plano.md"
    plano_md.write_text(f"# P\n{plano.MARCA_INICIO}\n{plano.MARCA_FIM}\n")
    base = ["--repo", str(repo), "--db", str(db)]

    def rodar(*args: str) -> Any:
        assert cli.main([*base, *args]) == 0
        return json.loads(capsys.readouterr().out)

    sync = rodar("plan", "sync", str(unidades), "--plan", str(plano_md), "--base-branch", "integ")
    con = core.abrir(db)
    ini = core.start_phase(con, repo, "g1", "p-0.1")
    commitar(Path(ini["worktree"]), "a.txt")
    core.request_review(con, Path(ini["worktree"]), "g1", "r", "ok")
    con.close()
    status, pending, agents = rodar("status"), rodar("pending"), rodar("agents")
    saida = tmp_path / "grafo.jsonl"
    assert cli.main([*base, "export", "--out", str(saida)]) == 0
    capsys.readouterr()
    grafo = json.loads(saida.read_text().splitlines()[0])
    con = core.abrir(db)
    estatisticas = {agente: _ks(v) for agente, v in core.stats(con).items()}
    con.close()

    assert _ks(sync) == ["atualizadas", "fases", "novas", "plano_atualizado"]
    assert (_ks(status), _ks(status["fases"][0])) == (
        ["fases", "mescladas"],
        ["agente", "branch", "id", "lane", "status"],
    )
    assert _ks(pending[0]) == [
        "arquivos",
        "base_branch",
        "branch",
        "criticidade",
        "fase",
        "head_sha",
        "implementado_por",
        "review",
        "stat",
        "summary",
        "tests",
        "titulo",
    ]
    assert agents == []
    assert _ks(grafo) == [
        "agente",
        "base_branch",
        "bloqueada_por",
        "branch",
        "id",
        "lane",
        "merged_sha",
        "reviews",
        "status",
        "titulo",
        "touches",
    ]
    assert estatisticas == {
        "g1": [
            "achados",
            "aprovados",
            "bloqueados",
            "devolucoes_por_fase",
            "devolvidos",
            "fases",
            "mescladas",
            "reviews",
        ]
    }
