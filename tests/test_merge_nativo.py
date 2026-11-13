"""`bifrost merge` nativo: head == review aprovado, checks, merge --no-ff na base DA FASE, push,
MERGED verificado no git, hooks `depois`. Fase de branch fora do padrão e base `staging`."""

import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import cli, core
from bifrost.config import Config, MergeCfg
from bifrost.erros import ErroBifrost
from bifrost.mesclar import mesclar_fase
from tests.conftest import commitar, git
from tests.test_cli import fase, rodar

T0 = 1_000_000.0
BRANCH = "feat/cancel-1-1-perfect"  # nem casa com o `pjc-<UT>` que o integrar.sh do extrator supõe


@pytest.fixture
def montado(repo, tmp_path):
    """Fase `cancel-1.1` APPROVED na base `staging`, com checkout de integração em worktree."""
    git(repo, "branch", "staging", "origin/integ")
    git(repo, "push", "-q", "origin", "staging")
    db = tmp_path / "m.db"
    con = core.abrir(db)
    core.semear(con, repo, [fase("cancel-1.1", base_branch="staging", branch=BRANCH)])
    dados = core.start_phase(con, repo, "g1", "cancel-1.1", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt", "feito\n")
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    integ = tmp_path / "integracao"
    git(repo, "worktree", "add", "-q", str(integ), "staging")
    return con, db, wt, integ, r["review"]


def cfg(integ, **kw):
    return Config(merge=MergeCfg(worktree=integ, **kw))


def py(tmp_path, nome, corpo):
    p = tmp_path / nome
    p.write_text(corpo)
    return f"{sys.executable} {p}"


def test_merge_nativo_integra_na_base_da_fase_marca_merged_e_roda_hooks(montado, repo, tmp_path):
    con, _, wt, integ, review = montado
    marca = tmp_path / "check-cwd"
    depois = tmp_path / "depois"
    checks = py(tmp_path, "c.py", f"import os;open(r'{marca}','w').write(os.getcwd())")
    hook = py(
        tmp_path, "h.py",
        f"import os;open(r'{depois}','w').write('|'.join(os.environ[k] for k in "
        "('BIFROST_FASE','BIFROST_BRANCH','BIFROST_BASE_BRANCH','BIFROST_REVIEW')))",
    )  # fmt: skip
    r = mesclar_fase(con, repo, cfg(integ, checks=(checks,), depois=(hook,)), "cancel-1.1")
    assert r["merge"] == "ok"
    head = git(wt, "rev-parse", "HEAD")
    git(repo, "fetch", "-q", "origin", "staging")
    assert git(repo, "merge-base", "--is-ancestor", head, "origin/staging") == ""  # no remoto
    assert len(git(repo, "log", "-1", "--format=%P", "origin/staging").split()) == 2  # --no-ff
    assert core.status_da_fase(con, "cancel-1.1") == "MERGED"
    assert con.execute("SELECT merged_sha FROM phases").fetchone()[0] == head
    assert marca.read_text() == str(wt.resolve())  # checks rodam no worktree DA FASE
    assert depois.read_text() == f"cancel-1.1|{BRANCH}|staging|{review}"


def test_recusa_se_o_head_da_branch_diverge_do_review_aprovado(montado, repo):
    con, _, wt, integ, _ = montado
    commitar(wt, "b.txt", "depois da aprovação\n")
    with pytest.raises(ErroBifrost) as e:
        mesclar_fase(con, repo, cfg(integ), "cancel-1.1")
    assert e.value.codigo == "MERGE_HEAD_DIVERGED"
    assert core.status_da_fase(con, "cancel-1.1") != "MERGED"
    assert not (integ / "a.txt").exists()


def test_check_que_falha_recusa_e_nao_mescla(montado, repo, tmp_path):
    con, _, _, integ, _ = montado
    ruim = py(tmp_path, "r.py", "print('FALHOU-AQUI');raise SystemExit(3)")
    with pytest.raises(ErroBifrost) as e:
        mesclar_fase(con, repo, cfg(integ, checks=(ruim,)), "cancel-1.1")
    assert e.value.codigo == "MERGE_CHECK_FAILED" and "FALHOU-AQUI" in str(e.value)
    assert not (integ / "a.txt").exists()


def test_checkout_de_integracao_em_outra_branch_e_recusado(montado, repo, tmp_path):
    con, _, _, _, _ = montado
    errado = tmp_path / "errado"
    git(repo, "worktree", "add", "-q", str(errado), "-b", "outra", "origin/integ")
    with pytest.raises(ErroBifrost) as e:
        mesclar_fase(con, repo, cfg(errado), "cancel-1.1")
    assert e.value.codigo == "MERGE_WRONG_BASE" and "staging" in str(e.value)


def test_conflito_aborta_o_merge_e_deixa_a_base_limpa(montado, repo):
    con, _, _, integ, _ = montado
    commitar(integ, "a.txt", "outra coisa\n", "conflita")
    git(integ, "push", "-q", "origin", "staging")
    with pytest.raises(ErroBifrost) as e:
        mesclar_fase(con, repo, cfg(integ), "cancel-1.1")
    assert e.value.codigo == "MERGE_CONFLICT"
    assert git(integ, "status", "--porcelain") == ""
    assert core.status_da_fase(con, "cancel-1.1") != "MERGED"


def test_base_atrasada_e_atualizada_antes_do_merge(montado, repo, tmp_path):
    con, _, _, integ, _ = montado
    outro = tmp_path / "outro"
    origem = git(repo, "remote", "get-url", "origin")
    subprocess.run(["git", "clone", "-q", "-b", "staging", origem, str(outro)], check=True)
    git(outro, "config", "user.email", "t@t")
    git(outro, "config", "user.name", "t")
    commitar(outro, "z.txt", "alheio\n")
    git(outro, "push", "-q", "origin", "staging")
    mesclar_fase(con, repo, cfg(integ), "cancel-1.1")
    assert (integ / "z.txt").exists() and (integ / "a.txt").exists()


def test_cli_sem_script_usa_o_merge_nativo(montado, repo, tmp_path, monkeypatch):
    con, db, _, integ, _ = montado
    con.close()
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(
        f'branch_padrao = "wip/(?P<fase>.+)"\n[merge]\nworktree = "{integ}"\nchecks = []\n'
    )
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert rodar(repo, db, "merge", "cancel-1.1") == 0
    con = core.abrir(db)
    assert core.status_da_fase(con, "cancel-1.1") == "MERGED"


def test_mapa_worktrees_escolhe_o_checkout_pela_base_da_fase(montado, repo, tmp_path):
    con, _, _, integ, _ = montado
    outro = tmp_path / "outro-wt"
    git(repo, "worktree", "add", "-q", str(outro), "-b", "refactor", "origin/integ")
    c = Config(merge=MergeCfg(worktree=outro, worktrees={"staging": integ}))
    assert mesclar_fase(con, repo, c, "cancel-1.1")["merge"] == "ok"  # mapa vence `worktree`
    assert (integ / "a.txt").exists() and not (outro / "a.txt").exists()


def test_config_le_o_mapa_merge_worktrees(tmp_path):
    from bifrost import config

    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[merge.worktrees]\nstaging = "."\n"refactor/x" = ".claude/worktrees/integ"\n'
    )
    w = config.carregar(tmp_path).merge.worktrees
    assert w == {"staging": Path("."), "refactor/x": Path(".claude/worktrees/integ")}


def test_push_rejeitado_tenta_de_novo_apos_integrar_o_remoto(montado, repo, tmp_path):
    con, _, _, integ, _ = montado
    gancho = repo.parent / "origem.git" / "hooks" / "pre-receive"
    marca = tmp_path / "ja-recusou"
    gancho.write_text(f"#!/bin/sh\nif [ ! -e {marca} ]; then touch {marca}; exit 1; fi\n")
    gancho.chmod(0o755)
    assert mesclar_fase(con, repo, cfg(integ), "cancel-1.1")["merge"] == "ok"
    assert marca.exists()


def test_doctor_reparar_pela_cli_de_ponta_a_ponta(montado, repo, capsys):
    con, db, _, _, _ = montado
    con.execute("DROP INDEX idx_reviews_um_aberto")
    for t in (1, 2):
        con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, created_at) VALUES ('cancel-1.1','g1','x','s','t','[]',1,?)",
            (T0 + t,),
        )
    con.close()
    assert rodar(repo, db, "doctor") == 1
    assert "open reviews" in capsys.readouterr().out
    rodar(repo, db, "doctor", "--reparar")
    assert "marked SUPERSEDED" in capsys.readouterr().out
    c = core.abrir(db)
    assert core.fases_com_review_duplicado(c) == {}
