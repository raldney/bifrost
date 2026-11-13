"""`bifrost merge` nativo: head == review aprovado, checks, merge --no-ff na base DA FASE, push,
MERGED verificado no git, hooks `depois`. Fase de branch fora do padrão e base `staging`."""

import subprocess
import sys
from pathlib import Path

import pytest

from bifrost import cli, core
from bifrost.config import Config, MergeCfg
from bifrost.errors import BifrostError
from bifrost.merge import merge_phase
from tests.conftest import commitar, git
from tests.test_cli import phase, rodar

T0 = 1_000_000.0
BRANCH = "feat/cancel-1-1-perfect"  # nem casa com o `pjc-<UT>` que o integrar.sh do extrator supõe


@pytest.fixture
def montado(repo, tmp_path):
    """Fase `cancel-1.1` APPROVED na base `staging`, com checkout de integração em worktree."""
    git(repo, "branch", "staging", "origin/integ")
    git(repo, "push", "-q", "origin", "staging")
    db = tmp_path / "m.db"
    con = core.open_db(db)
    core.seed(con, repo, [phase("cancel-1.1", base_branch="staging", branch=BRANCH)])
    data = core.start_phase(con, repo, "g1", "cancel-1.1", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt", "feito\n")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    integration_checkout = tmp_path / "integracao"
    git(repo, "worktree", "add", "-q", str(integration_checkout), "staging")
    return con, db, wt, integration_checkout, r["review"]


def cfg(integration_checkout, **kw):
    return Config(merge=MergeCfg(worktree=integration_checkout, **kw))


def py(tmp_path, name, body):
    p = tmp_path / name
    p.write_text(body)
    return f"{sys.executable} {p}"


def test_merge_nativo_integra_na_base_da_fase_marca_merged_e_roda_hooks(montado, repo, tmp_path):
    con, _, wt, integration_checkout, review = montado
    mark = tmp_path / "check-cwd"
    after = tmp_path / "depois"
    checks = py(tmp_path, "c.py", f"import os;open(r'{mark}','w').write(os.getcwd())")
    hook = py(
        tmp_path, "h.py",
        f"import os;open(r'{after}','w').write('|'.join(os.environ[k] for k in "
        "('BIFROST_PHASE','BIFROST_FASE','BIFROST_BRANCH','BIFROST_BASE_BRANCH','BIFROST_REVIEW')))",
    )  # fmt: skip
    r = merge_phase(
        con, repo, cfg(integration_checkout, checks=(checks,), after=(hook,)), "cancel-1.1"
    )
    assert r["merge"] == "ok"
    head = git(wt, "rev-parse", "HEAD")
    git(repo, "fetch", "-q", "origin", "staging")
    assert git(repo, "merge-base", "--is-ancestor", head, "origin/staging") == ""  # no remoto
    assert len(git(repo, "log", "-1", "--format=%P", "origin/staging").split()) == 2  # --no-ff
    assert core.phase_status(con, "cancel-1.1") == "MERGED"
    assert con.execute("SELECT merged_sha FROM phases").fetchone()[0] == head
    assert mark.read_text() == str(wt.resolve())  # checks rodam no worktree DA FASE
    # the hook gets the new variable name and the old one (hooks written before the rename)
    assert after.read_text() == f"cancel-1.1|cancel-1.1|{BRANCH}|staging|{review}"


def test_recusa_se_o_head_da_branch_diverge_do_review_aprovado(montado, repo):
    con, _, wt, integration_checkout, _ = montado
    commitar(wt, "b.txt", "depois da aprovação\n")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_HEAD_DIVERGED"
    assert core.phase_status(con, "cancel-1.1") != "MERGED"
    assert not (integration_checkout / "a.txt").exists()


def test_check_que_falha_recusa_e_nao_mescla(montado, repo, tmp_path):
    con, _, _, integration_checkout, _ = montado
    ruim = py(tmp_path, "r.py", "print('FALHOU-AQUI');raise SystemExit(3)")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout, checks=(ruim,)), "cancel-1.1")
    assert e.value.code == "MERGE_CHECK_FAILED" and "FALHOU-AQUI" in str(e.value)
    assert not (integration_checkout / "a.txt").exists()


def test_checkout_de_integracao_em_outra_branch_e_recusado(montado, repo, tmp_path):
    con, _, _, _, _ = montado
    errado = tmp_path / "errado"
    git(repo, "worktree", "add", "-q", str(errado), "-b", "outra", "origin/integ")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(errado), "cancel-1.1")
    assert e.value.code == "MERGE_WRONG_BASE" and "staging" in str(e.value)


def test_conflito_aborta_o_merge_e_deixa_a_base_limpa(montado, repo):
    con, _, _, integration_checkout, _ = montado
    commitar(integration_checkout, "a.txt", "outra coisa\n", "conflita")
    git(integration_checkout, "push", "-q", "origin", "staging")
    with pytest.raises(BifrostError) as e:
        merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert e.value.code == "MERGE_CONFLICT"
    assert git(integration_checkout, "status", "--porcelain") == ""
    assert core.phase_status(con, "cancel-1.1") != "MERGED"


def test_base_atrasada_e_atualizada_antes_do_merge(montado, repo, tmp_path):
    con, _, _, integration_checkout, _ = montado
    outro = tmp_path / "outro"
    source = git(repo, "remote", "get-url", "origin")
    subprocess.run(["git", "clone", "-q", "-b", "staging", source, str(outro)], check=True)
    git(outro, "config", "user.email", "t@t")
    git(outro, "config", "user.name", "t")
    commitar(outro, "z.txt", "alheio\n")
    git(outro, "push", "-q", "origin", "staging")
    merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")
    assert (integration_checkout / "z.txt").exists() and (integration_checkout / "a.txt").exists()


def test_cli_sem_script_usa_o_merge_nativo(montado, repo, tmp_path, monkeypatch):
    con, db, _, integration_checkout, _ = montado
    con.close()
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(
        'branch_pattern = "wip/(?P<phase>.+)"\n[merge]\n'
        f'worktree = "{integration_checkout}"\nchecks = []\n'
    )
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert rodar(repo, db, "merge", "cancel-1.1") == 0
    con = core.open_db(db)
    assert core.phase_status(con, "cancel-1.1") == "MERGED"


def test_mapa_worktrees_escolhe_o_checkout_pela_base_da_fase(montado, repo, tmp_path):
    con, _, _, integration_checkout, _ = montado
    outro = tmp_path / "outro-wt"
    git(repo, "worktree", "add", "-q", str(outro), "-b", "refactor", "origin/integ")
    c = Config(merge=MergeCfg(worktree=outro, worktrees={"staging": integration_checkout}))
    assert merge_phase(con, repo, c, "cancel-1.1")["merge"] == "ok"  # mapa vence `worktree`
    assert (integration_checkout / "a.txt").exists() and not (outro / "a.txt").exists()


def test_config_le_o_mapa_merge_worktrees(tmp_path):
    from bifrost import config

    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[merge.worktrees]\nstaging = "."\n"refactor/x" = ".claude/worktrees/integ"\n'
    )
    w = config.load(tmp_path).merge.worktrees
    assert w == {"staging": Path("."), "refactor/x": Path(".claude/worktrees/integ")}


def test_push_rejeitado_tenta_de_novo_apos_integrar_o_remoto(montado, repo, tmp_path):
    con, _, _, integration_checkout, _ = montado
    gancho = repo.parent / "origem.git" / "hooks" / "pre-receive"
    mark = tmp_path / "ja-recusou"
    gancho.write_text(f"#!/bin/sh\nif [ ! -e {mark} ]; then touch {mark}; exit 1; fi\n")
    gancho.chmod(0o755)
    assert merge_phase(con, repo, cfg(integration_checkout), "cancel-1.1")["merge"] == "ok"
    assert mark.exists()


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
    rodar(repo, db, "doctor", "--repair")
    assert "marked SUPERSEDED" in capsys.readouterr().out
    c = core.open_db(db)
    assert core.phases_with_duplicate_review(c) == {}
