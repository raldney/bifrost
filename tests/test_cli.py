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
            "instructions": "x", "base_branch": "integ", **kw}  # fmt: skip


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
    assert "depende de 'z'" in capsys.readouterr().err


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
    assert "terminal interativo" in capsys.readouterr().err
    con = core.abrir(db)
    assert core.status_da_fase(con, "a", 9e11) != "MERGED"


def test_user_ok_com_confirmacao_errada_nao_grava(repo, tmp_path, capsys, monkeypatch):
    db, review = montar_review_critico(repo, tmp_path)
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "outra-coisa")
    args = ["submit", str(review), "--agent", "c1", "--verdict", "merged", "--user-ok"]
    assert rodar(repo, db, *args) == 1
    assert "não confere" in capsys.readouterr().err
