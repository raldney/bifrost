import json

import pytest

from ponte import cli, core
from ponte.config import Config
from tests.conftest import commitar, git, mesclar

T0 = 1_000_000.0


def rodar(repo, db, *args):
    return cli.main(["--repo", str(repo), "--db", str(db), *args])


def seed_json(tmp_path, fases):
    arq = tmp_path / "seed.json"
    arq.write_text(json.dumps({"fases": fases}))
    return str(arq)


def fase(fid, **kw):
    return {"id": fid, "plan": "t", "phase": fid, "slug": fid, "title": fid,
            "instructions": "x", "base_branch": "integ", "touches": ["**"], **kw}  # fmt: skip


def test_seed_status_e_export(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    sha = git(repo, "rev-parse", "origin/integ")
    arq = seed_json(tmp_path, [fase("a", merged_sha=sha), fase("b", blocked_by=["a"])])
    assert rodar(repo, db, "seed", arq) == 0
    assert json.loads(capsys.readouterr().out)["mescladas_verificadas"] == ["a"]
    assert rodar(repo, db, "status") == 0
    assert json.loads(capsys.readouterr().out)["mescladas"] == "1/2"
    saida = tmp_path / "grafo.jsonl"
    assert rodar(repo, db, "export", "--out", str(saida)) == 0
    assert [json.loads(x)["id"] for x in saida.read_text().splitlines()] == ["a", "b"]


def test_erro_vira_codigo_1_e_mensagem_no_stderr(repo, tmp_path, capsys):
    arq = seed_json(tmp_path, [fase("a", blocked_by=["z"])])
    assert rodar(repo, tmp_path / "s.db", "seed", arq) == 1
    assert "depends on 'z'" in capsys.readouterr().err


def test_so_a_cli_da_o_user_ok_do_merge_critico(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.semear(con, repo, [fase("a")])
    d = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "Dockerfile")
    r = core.request_review(
        con, wt, "g1", "r", "ok", agora=T0, config=Config(criticos=("Dockerfile",))
    )
    assert d["fase"] == "a" and r["criticidade"] == "critica"
    mesclar(repo, "feat/t-a")
    con.close()
    assert rodar(repo, db, "claim", str(r["review"]), "--agent", "c1") == 0
    capsys.readouterr()
    sub = ["submit", str(r["review"]), "--agent", "c1", "--verdict", "merged"]
    assert rodar(repo, db, *sub) == 1 and "user_ok" in capsys.readouterr().err
    assert rodar(repo, db, *sub, "--user-ok") == 0
    assert json.loads(capsys.readouterr().out)["veredito"] == "merged"


def test_parser_exige_repo(monkeypatch, tmp_path):
    monkeypatch.delenv("PONTE_REPO", raising=False)
    monkeypatch.chdir(tmp_path)  # fora de qualquer repositório git
    assert cli.main(["--db", str(tmp_path / "s.db"), "status"]) == 1


@pytest.mark.parametrize("comando", ["status", "pending"])
def test_comandos_de_leitura_em_banco_vazio(repo, tmp_path, comando, capsys):
    assert rodar(repo, tmp_path / "s.db", comando) == 0
    assert capsys.readouterr().out.strip() in ("[]", '{\n  "mescladas": "0/0",\n  "fases": []\n}')


def montar_review_critico(repo, tmp_path):
    db = tmp_path / "s.db"
    con = core.abrir(db)
    core.semear(con, repo, [fase("a")])
    core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "Dockerfile")
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    mesclar(repo, "feat/t-a")
    core.claim_review(con, "c1", r["review"], T0)
    con.execute("UPDATE reviews SET claim_until=? WHERE id=?", (9e12, r["review"]))
    con.close()
    return db, r["review"]


def test_user_ok_sem_terminal_interativo_e_recusado(repo, tmp_path, capsys, monkeypatch):
    db, review = montar_review_critico(repo, tmp_path)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: False)
    args = ["submit", str(review), "--agent", "c1", "--verdict", "merged", "--user-ok"]
    assert rodar(repo, db, *args) == 1
    assert "interactive terminal" in capsys.readouterr().err
    con = core.abrir(db)
    assert core.status_da_fase(con, "a", 9e11) != "MERGED"


def test_user_ok_com_confirmacao_errada_nao_grava(repo, tmp_path, capsys, monkeypatch):
    db, review = montar_review_critico(repo, tmp_path)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "outra-coisa")
    args = ["submit", str(review), "--agent", "c1", "--verdict", "merged", "--user-ok"]
    assert rodar(repo, db, *args) == 1
    assert "does not match" in capsys.readouterr().err


def montar_fase_aprovada(repo, tmp_path, *, critica):
    """Fase APPROVED e já mesclada, com um integrar.sh falso que deixa um rastro."""
    db = tmp_path / "m.db"
    con = core.abrir(db)
    core.semear(con, repo, [fase("a")])
    core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / ".claude/worktrees/feat-t-a"
    commitar(wt, "Dockerfile" if critica else "a.txt")
    cfg = Config(criticos=("Dockerfile",))
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    con.close()
    rastro = tmp_path / "rastro"
    script = tmp_path / "integrar.sh"
    script.write_text(f'#!/bin/sh\necho "$1 $2" > {rastro}\n')
    script.chmod(0o755)
    return db, script, rastro


def _merge(repo, db, script, *extra):
    return rodar(repo, db, "merge", "a", "--script", str(script), *extra)


def test_merge_critico_sem_terminal_e_recusado(repo, tmp_path, capsys, monkeypatch):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=True)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: False)
    assert _merge(repo, db, script, "--user-ok") == 1
    assert "interactive terminal" in capsys.readouterr().err
    assert not rastro.exists()


def test_merge_critico_com_id_errado_e_recusado(repo, tmp_path, capsys, monkeypatch):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=True)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "outra")
    assert _merge(repo, db, script, "--user-ok") == 1
    assert "does not match" in capsys.readouterr().err
    assert not rastro.exists()


def test_merge_critico_com_terminal_e_id_certo_roda_o_script(repo, tmp_path, monkeypatch):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=True)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    assert _merge(repo, db, script, "--user-ok") == 0
    assert rastro.exists()


def test_merge_critico_sem_user_ok_e_recusado(repo, tmp_path, capsys, monkeypatch):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=True)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    assert _merge(repo, db, script) == 1
    assert "--user-ok" in capsys.readouterr().err
    assert not rastro.exists()


def test_merge_nao_critico_sem_terminal_e_recusado_com_codigo_proprio(
    repo, tmp_path, capsys, monkeypatch
):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=False)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: False)
    assert _merge(repo, db, script) == 1
    assert "MERGE_NEEDS_OWNER" in capsys.readouterr().err
    assert not rastro.exists()
    assert _eventos_merge(db) == []


def test_merge_nao_critico_com_id_errado_e_recusado(repo, tmp_path, capsys, monkeypatch):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=False)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "outra")
    assert _merge(repo, db, script) == 1
    assert "does not match" in capsys.readouterr().err
    assert not rastro.exists()
    assert _eventos_merge(db) == []


def test_merge_nao_critico_com_terminal_e_id_certo_roda_o_script_com_a_variavel(
    repo, tmp_path, monkeypatch
):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=False)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    monkeypatch.delenv("PONTE_MERGE_CONFIRMADO", raising=False)
    script.write_text(f'#!/bin/sh\necho "$PONTE_MERGE_CONFIRMADO" > {rastro}\n')
    assert _merge(repo, db, script) == 0
    con = core.abrir(db)
    review = con.execute("SELECT id FROM reviews WHERE phase_id='a'").fetchone()[0]
    con.close()
    assert rastro.read_text().strip() == f"a:{review}"


def test_merge_critico_continua_exigindo_user_ok_alem_do_terminal(
    repo, tmp_path, capsys, monkeypatch
):
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=True)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    assert _merge(repo, db, script) == 1
    assert "--user-ok" in capsys.readouterr().err
    assert not rastro.exists()


def _eventos_merge(db):
    con = core.abrir(db)
    try:
        return con.execute(
            "SELECT agent, ref, data FROM events WHERE kind='merge_confirmed'"
        ).fetchall()
    finally:
        con.close()


def test_merge_grava_evento_merge_confirmed_so_no_caso_certo(repo, tmp_path, monkeypatch):
    db, script, _ = montar_fase_aprovada(repo, tmp_path, critica=False)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    monkeypatch.setattr(cli, "_usuario_do_sistema", lambda: "dono")
    assert _merge(repo, db, script) == 0
    [(agente, ref, dados)] = _eventos_merge(db)
    d = json.loads(dados)
    assert (agente, ref, d["tty"]) == ("dono", "a", True)
    assert isinstance(d["review"], int)


def test_recusa_sem_terminal_leva_o_codigo_estavel_merge_needs_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: False)
    con = core.abrir(tmp_path / "s.db")
    with pytest.raises(core.ErroPonte) as e:
        cli._confirmar_ok_humano(con, 1, codigo="MERGE_NEEDS_OWNER")  # pyright: ignore[reportPrivateUsage]
    assert e.value.codigo == "MERGE_NEEDS_OWNER"


def test_merge_passa_fase_branch_e_base_do_banco_ao_script_por_ambiente(
    repo, tmp_path, monkeypatch
):
    """Branch que o script não consegue deduzir do sufixo: ele lê PONTE_* e não adivinha."""
    db, script, rastro = montar_fase_aprovada(repo, tmp_path, critica=False)
    script.write_text(
        f'#!/bin/sh\necho "$1|$2|$PONTE_FASE|$PONTE_BRANCH|$PONTE_BASE_BRANCH" > {rastro}\n'
    )
    con = core.abrir(db)
    con.execute("UPDATE phases SET branch='feat/cancel-1-1-perfect' WHERE id='a'")
    con.commit()
    base = con.execute("SELECT base_branch FROM phases").fetchone()[0]
    con.close()
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "a")
    assert rodar(repo, db, "merge", "a", "--script", str(script)) == 0
    sufixo, review, fase_id, branch, base_env = rastro.read_text().strip().split("|")
    assert (sufixo, fase_id, branch, base_env) == (
        "1-1-perfect", "a", "feat/cancel-1-1-perfect", base
    )  # fmt: skip
    assert review.isdigit()
