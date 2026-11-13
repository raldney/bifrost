"""`bifrost guard` e `bifrost install-hook`: o escopo (`touches`) checado já no commit."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from bifrost import cli, core, guarda
from bifrost.config import Config
from bifrost.erros import ErroBifrost
from tests.conftest import fase, git

T0 = 1_000_000.0


@pytest.fixture
def wt(con, repo) -> Path:
    fase(con, "a", touches=["src/**"])
    core.start_phase(con, repo, "g1", "a", agora=T0)
    return repo / ".claude/worktrees/feat-t-a"


def _stage(cwd: Path, nome: str) -> None:
    arquivo = cwd / nome
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text("x\n")
    git(cwd, "add", nome)


def test_arquivo_dentro_do_escopo_passa(con, wt):
    _stage(wt, "src/ok.py")
    guarda.verificar(con, wt, Config())


def test_arquivo_fora_do_escopo_falha_listando_arquivo_e_fase(con, wt):
    _stage(wt, "src/ok.py")
    _stage(wt, "docs/fora.md")
    with pytest.raises(ErroBifrost, match=r"'a'.*docs/fora\.md") as e:
        guarda.verificar(con, wt, Config())
    assert "src/ok.py" not in str(e.value)


def test_branch_sem_fase_sai_sem_fazer_nada(con, repo):
    _stage(repo, "qualquer/coisa.txt")  # branch main: não é de nenhuma fase
    guarda.verificar(con, repo, Config())


def test_nada_em_stage_passa(con, wt):
    guarda.verificar(con, wt, Config())


def test_touches_vazio_recusa_por_padrao_e_livre_libera(con, repo):
    fase(con, "b", touches=())
    core.start_phase(con, repo, "g1", "b", agora=T0)
    wt_b = repo / ".claude/worktrees/feat-t-b"
    _stage(wt_b, "qualquer.txt")
    with pytest.raises(ErroBifrost, match="touches"):
        guarda.verificar(con, wt_b, Config())
    guarda.verificar(con, wt_b, Config(touches_vazio="livre"))


def test_nome_com_espaco_e_acento(con, wt):
    _stage(wt, "src/relatório final é.txt")
    guarda.verificar(con, wt, Config())
    _stage(wt, "ação café.txt")
    with pytest.raises(ErroBifrost, match=r"ação café\.txt"):
        guarda.verificar(con, wt, Config())


def test_arquivo_removido_fora_do_escopo_tambem_conta(con, wt):
    git(wt, "rm", "-q", "README.md")
    with pytest.raises(ErroBifrost, match=r"README\.md"):
        guarda.verificar(con, wt, Config())


def test_renomear_de_fora_para_dentro_do_escopo_conta_a_origem(con, wt):
    (wt / "src").mkdir()
    git(wt, "mv", "README.md", "src/readme.md")
    with pytest.raises(ErroBifrost, match=r"README\.md"):
        guarda.verificar(con, wt, Config())


def test_cli_guard_codigo_de_saida(wt, tmp_path, monkeypatch, capsys):
    db = tmp_path / "estado" / "state.db"
    monkeypatch.chdir(wt)
    _stage(wt, "src/ok.py")
    assert cli.main(["--db", str(db), "guard"]) == 0
    _stage(wt, "fora.txt")
    assert cli.main(["--db", str(db), "guard"]) == 1
    assert "fora.txt" in capsys.readouterr().err


# ── install-hook ──────────────────────────────────────────────────────────────────────────────


def _hook(repo: Path) -> Path:
    r = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    return Path(r) / "pre-commit"


def test_install_hook_cria_executavel_com_assinatura(repo):
    assert cli.main(["--repo", str(repo), "install-hook"]) == 0
    hook = _hook(repo)
    assert guarda.ASSINATURA in hook.read_text()
    assert "guard" in hook.read_text()
    assert hook.stat().st_mode & stat.S_IXUSR


def test_install_hook_e_idempotente(repo, capsys):
    cli.main(["--repo", str(repo), "install-hook"])
    antes = _hook(repo).read_text()
    capsys.readouterr()
    assert cli.main(["--repo", str(repo), "install-hook"]) == 0
    assert "already installed" in capsys.readouterr().out
    assert _hook(repo).read_text() == antes


def test_install_hook_nao_sobrescreve_hook_alheio(repo, capsys):
    hook = _hook(repo)
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\necho meu hook\n")
    assert cli.main(["--repo", str(repo), "install-hook"]) == 1
    assert hook.read_text() == "#!/bin/sh\necho meu hook\n"
    assert "pre-commit" in capsys.readouterr().err


def test_install_hook_num_worktree_grava_no_hooks_do_git_comum(con, repo, wt):
    assert cli.main(["--repo", str(wt), "install-hook"]) == 0
    assert guarda.ASSINATURA in _hook(repo).read_text()


def test_hook_instalado_bloqueia_commit_fora_do_escopo(con, repo, wt, tmp_path):
    cli.main(["--repo", str(repo), "install-hook"])
    env = {**os.environ, "BIFROST_DB": str(tmp_path / "estado" / "state.db")}
    _stage(wt, "fora.txt")
    r = subprocess.run(
        ["git", "-C", str(wt), "commit", "-q", "-m", "x"], capture_output=True, text=True, env=env
    )
    assert r.returncode != 0
    assert "fora.txt" in r.stderr
    git(wt, "reset", "-q", "fora.txt")
    _stage(wt, "src/dentro.py")
    r = subprocess.run(
        ["git", "-C", str(wt), "commit", "-q", "-m", "x"], capture_output=True, text=True, env=env
    )
    assert r.returncode == 0, r.stderr


def test_install_hook_reconhece_o_hook_antigo_com_assinatura_em_portugues(repo):
    hook = _hook(repo)
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n# ponte-hook: gerenciado por `ponte install-hook`\nexec ponte guard\n"
    )
    assert cli.main(["--repo", str(repo), "install-hook"]) == 0
    assert guarda.ASSINATURA in hook.read_text()
