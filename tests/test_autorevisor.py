"""Revisor automático: guardas, teto de rodadas, merge delegado. O `claude` é sempre um falso."""

import json

import pytest

from ponte import autorevisor, core
from ponte.core import ErroPonte
from tests.conftest import fase
from tests.test_core import T0, entregar


def resposta(veredito: str, findings: list[dict] | None = None, custo: float = 0.5) -> str:
    bloco = {"veredito": veredito, "notes": "ok", "findings": findings or []}
    texto = f"análise...\n```json\n{json.dumps(bloco)}\n```"
    return json.dumps({"result": texto, "total_cost_usd": custo})


def falso(*saidas: str):
    chamadas: list[list[str]] = []
    fila = list(saidas)

    def executar(cmd, cwd, timeout):
        chamadas.append(list(cmd))
        return 0, fila.pop(0) if fila else ""

    executar.chamadas = chamadas  # type: ignore[attr-defined]
    return executar


def uma_vez(con, repo, executar, **kw):
    return autorevisor.rodar(con, repo, executar=executar, uma_vez=True, **kw)


def test_extrair_veredito_exige_o_bloco_json_final():
    assert (
        autorevisor.extrair_veredito('x\n```json\n{"veredito":"approved"}\n```')["veredito"]
        == "approved"
    )
    with pytest.raises(ErroPonte, match="bloco JSON"):
        autorevisor.extrair_veredito("sem bloco")
    with pytest.raises(ErroPonte, match="veredito inválido"):
        autorevisor.extrair_veredito('```json\n{"veredito":"merged"}\n```')


def test_approved_com_achado_grave_e_rebaixado():
    d = {
        "veredito": "approved",
        "notes": "n",
        "findings": [
            {"severidade": "IMPORTANTE", "file": "a", "line": 3, "problem": "p", "expected": "e"}
        ],
    }
    v, notas, achados = autorevisor.decidir(d)
    assert (
        v == "changes_requested"
        and "rebaixado" in notas
        and achados[0]["problem"].startswith("IMPORTANTE")
    )


def test_approved_so_com_menores_vale():
    d = {
        "veredito": "approved",
        "findings": [
            {"severidade": "MENOR", "file": "a", "line": 1, "problem": "p", "expected": "e"}
        ],
    }
    assert autorevisor.decidir(d)[0] == "approved"


def test_fluxo_aprova_e_grava_o_veredito(con, repo):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    ex = falso(resposta("approved"))
    res = uma_vez(con, repo, ex)
    assert [x["veredito"] for x in res] == ["approved"]
    assert core.status_da_fase(con, "a", T0) == "APPROVED"
    assert (
        ex.chamadas[0][0] == "claude" and "--model" in ex.chamadas[0] and "sonnet" in ex.chamadas[0]
    )
    assert core.inbox(con, "g1", T0)[0]["veredito"] == "approved"


def test_resposta_sem_json_nao_grava_e_para_apos_as_tentativas(con, repo):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    ex = falso("lixo", "lixo")
    res = autorevisor.rodar(con, repo, executar=ex, uma_vez=True, tentativas=1)
    assert res == [] and core.status_da_fase(con, "a", T0) == "IN_REVIEW"


def test_teto_de_rodadas_vira_blocked_e_a_extra_libera(con, repo):
    fase(con, "a")
    wt, _ = entregar(con, repo, "g1", "a")
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    for i in range(3):
        rid = con.execute("SELECT MAX(id) FROM reviews").fetchone()[0]
        core.claim_review(con, "c1", rid, T0)
        core.submit_review(con, repo, "c1", rid, "changes_requested", findings=achados, agora=T0)
        from tests.conftest import commitar

        commitar(wt, "a.txt", f"v{i}\n")
        core.request_review(con, wt, "g1", "r", "t", agora=T0)
    # 4º review pendente, 3 devoluções: sem extra, vira blocked sem chamar o claude
    ex = falso()
    res = uma_vez(con, repo, ex, max_rodadas=3)
    assert res[0]["veredito"] == "blocked" and ex.chamadas == []


def test_dry_run_nao_chama_nem_grava(con, repo):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    ex = falso()
    res = uma_vez(con, repo, ex, dry_run=True)
    assert res[0]["veredito"] == "dry-run" and ex.chamadas == []
    assert core.status_da_fase(con, "a", T0) == "IN_REVIEW"


def test_merge_so_quando_aprovada_e_delegado(con, repo, tmp_path):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    script = tmp_path / "integrar.sh"
    ex = falso(resposta("approved"), "ok")
    res = autorevisor.rodar(
        con, repo, executar=ex, uma_vez=True, mesclar_aprovadas=True, integrar=script
    )
    assert res[0]["veredito"] == "approved"
    # branch do fixture é feat/t-a (fora do padrão feat/pjc-<id>): não mescla
    assert all(c[0] != str(script) for c in ex.chamadas)


def test_sem_merge_delegado_nao_roda_integrar(con, repo, tmp_path):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    ex = falso(resposta("approved"))
    uma_vez(con, repo, ex)
    assert len(ex.chamadas) == 1


def test_merge_roda_o_integrar_quando_a_branch_segue_o_padrao_pjc(con, repo, tmp_path):
    core.upsert_phase(con, "pjc-9", plan="pjc", phase="9", slug="n", title="Nove",
                      instructions="i", base_branch="integ")  # fmt: skip
    entregar(con, repo, "g1", "pjc-9")
    script = tmp_path / "integrar.sh"
    ex = falso(resposta("approved"), "ok\nCONCLUÍDO")
    res = autorevisor.rodar(
        con, repo, executar=ex, uma_vez=True, mesclar_aprovadas=True, integrar=script
    )
    assert res[0]["veredito"] == "approved"
    cmd = ex.chamadas[1]
    assert cmd[0] == str(script) and cmd[1] == "9" and "Nove" in cmd[3]


def test_merge_que_falha_para_o_loop(con, repo, tmp_path):
    core.upsert_phase(con, "pjc-9", plan="pjc", phase="9", slug="n", title="Nove",
                      instructions="i", base_branch="integ")  # fmt: skip
    entregar(con, repo, "g1", "pjc-9")

    def ex(cmd, cwd, timeout):
        return (0, resposta("approved")) if cmd[0] == "claude" else (1, "FALHOU")

    res = autorevisor.rodar(
        con, repo, executar=ex, mesclar_aprovadas=True, integrar=tmp_path / "i.sh"
    )
    assert [x["veredito"] for x in res] == ["approved"]  # voltou sem dormir: o loop parou


def test_fase_critica_nao_e_mesclada(con, repo, tmp_path):
    core.upsert_phase(con, "pjc-9", plan="pjc", phase="9", slug="n", title="Nove",
                      instructions="i", base_branch="integ", critical=True)  # fmt: skip
    entregar(con, repo, "g1", "pjc-9")
    ex = falso(resposta("approved"))
    autorevisor.rodar(
        con, repo, executar=ex, uma_vez=True, mesclar_aprovadas=True, integrar=tmp_path / "i.sh"
    )
    assert len(ex.chamadas) == 1
