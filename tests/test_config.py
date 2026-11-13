"""`.bifrost/config.toml`: valores por repositório no lugar das constantes presas a um projeto."""

import re
import stat
from pathlib import Path

import pytest

from bifrost import cli, config, core, plano
from bifrost.core import ErroBifrost
from tests.conftest import commitar, fase, mesclar

T0 = 1_000_000.0


def escrever(repo: Path, texto: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(texto)


# ── carregar: padrões, arquivo, erros ───────────────────────────────────────────────────────


def test_sem_arquivo_valem_os_padroes_genericos(tmp_path):
    c = config.carregar(tmp_path)
    assert c.criticos == ()
    assert c.branches_protegidas == frozenset({"main", "master"})
    assert c.integrar is None
    assert (c.fichas_glob, c.specs_glob) == ("ut-*.md", "SPEC-*.md")
    assert c.limite_agentes == 3 and c.max_rodadas == 3
    assert c.comum == Path("_comum.md")
    assert re.fullmatch(c.branch_padrao, "feat/ut-1.4").group("fase") == "1.4"
    assert re.fullmatch(c.branch_padrao, "feat/t2-a").group("fase") == "a"  # dígito no plano


def test_le_todas_as_chaves(tmp_path):
    escrever(
        tmp_path,
        'criticos = ["db/", "Dockerfile"]\nbranches_protegidas = ["trunk"]\n'
        'integrar = "tools/integrar.sh"\nfichas_glob = "fic-*.md"\nspecs_glob = "S-*.md"\n'
        'branch_padrao = "wip/(?P<fase>.+)"\nlimite_agentes = 5\nmax_rodadas = 2\n',
    )
    c = config.carregar(tmp_path)
    assert c.criticos == ("db/", "Dockerfile")
    assert c.branches_protegidas == frozenset({"trunk"})
    assert c.integrar == Path("tools/integrar.sh")
    assert (c.fichas_glob, c.specs_glob) == ("fic-*.md", "S-*.md")
    assert c.branch_padrao == "wip/(?P<fase>.+)"
    assert (c.limite_agentes, c.max_rodadas) == (5, 2)


def test_config_e_imutavel():
    with pytest.raises(AttributeError):
        config.Config().max_rodadas = 9  # type: ignore[misc]


@pytest.mark.parametrize(
    ("texto", "trecho"),
    [
        ("nada = 1", "nada"),
        ("limite_agentes = 0", "limite_agentes"),
        ('limite_agentes = "3"', "limite_agentes"),
        ("limite_agentes = true", "limite_agentes"),
        ("max_rodadas = 0", "max_rodadas"),
        ("max_rodadas = 1.5", "max_rodadas"),
        ('criticos = "db/"', "criticos"),
        ("criticos = [1]", "criticos"),
        ('criticos = ["db/", ""]', "criticos"),
        ('criticos = ["  "]', "criticos"),
        ('branches_protegidas = [""]', "branches_protegidas"),
        ('branches_protegidas = ["main", " "]', "branches_protegidas"),
        ('branches_protegidas = "main"', "branches_protegidas"),
        ("branches_protegidas = [2]", "branches_protegidas"),
        ("integrar = 3", "integrar"),
        ('integrar = ""', "integrar"),
        ('integrar = "   "', "integrar"),
        ('integrar = "/bin/sh"', "integrar"),
        ('integrar = "tools/../../x.sh"', "integrar"),
        ('integrar = "../x.sh"', "integrar"),
        ('comum = "/etc/regras.md"', "comum"),
        ('comum = "../regras.md"', "comum"),
        ('comum = ""', "comum"),
        ("fichas_glob = 1", "fichas_glob"),
        ('specs_glob = ""', "specs_glob"),
        ('branch_padrao = "feat/("', "branch_padrao"),
        ('branch_padrao = "feat/(.+)"', "fase"),
        ("isto não é toml", "config.toml"),
    ],
)
def test_valor_invalido_cita_a_chave_e_o_arquivo(tmp_path, texto, trecho):
    escrever(tmp_path, texto)
    with pytest.raises(ErroBifrost, match=re.escape(trecho)) as e:
        config.carregar(tmp_path)
    assert "config.toml" in str(e.value)


# ── criticos ────────────────────────────────────────────────────────────────────────────────


def _criticidade(con, repo, arquivo, cfg):
    core.upsert_phase(con, "a", plan="t", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, arquivo)
    return core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)["criticidade"]


def test_criticos_padrao_vazio_nada_e_critico(con, repo):
    assert _criticidade(con, repo, "Dockerfile", config.Config()) == "normal"


def test_criticos_configurado_marca_o_prefixo_como_critico(con, repo):
    assert _criticidade(con, repo, "db/x.sql", config.Config(criticos=("db/",))) == "critica"


def test_criticos_configurado_nao_marca_arquivo_fora_do_prefixo(con, repo):
    assert _criticidade(con, repo, "src/x.py", config.Config(criticos=("db/",))) == "normal"


CRITICOS_DO_EXTRATOR = (
    "backend/migrations/", ".github/workflows/", "Dockerfile", "backend/server.py",
)  # fmt: skip


@pytest.mark.parametrize(
    ("arquivo", "esperada"),
    [
        ("Dockerfile", "critica"),
        ("Dockerfile.dev", "normal"),
        ("sub/Dockerfile", "normal"),
        ("backend/server.py", "critica"),
        ("backend/server.pyc", "normal"),
        ("backend/migrations/0001.py", "critica"),
        ("backend/migrations/sub/0002.py", "critica"),
        ("backend/migrationsx/a.py", "normal"),
        (".github/workflows/ci.yml", "critica"),
        (".github/CODEOWNERS", "normal"),
    ],
)
def test_criticos_barra_final_e_prefixo_e_sem_barra_e_arquivo_exato(con, repo, arquivo, esperada):
    cfg = config.Config(criticos=CRITICOS_DO_EXTRATOR)
    assert _criticidade(con, repo, arquivo, cfg) == esperada


# ── branches_protegidas ─────────────────────────────────────────────────────────────────────


def test_branch_protegido_configurado_bloqueia_o_pedido_de_review(con, repo):
    fase(con, "a")
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    cfg = config.Config(branches_protegidas=frozenset({"feat/t-a"}))
    with pytest.raises(ErroBifrost, match="protected"):
        core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)


def test_branch_fora_da_lista_nao_e_protegido(con, repo):
    fase(con, "a")
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=config.Config())
    assert r["review"]


# ── limite_agentes e max_rodadas ────────────────────────────────────────────────────────────


def test_limite_agentes_configurado_corta_a_fila(con, repo):
    fase(con, "a")
    fase(con, "b")
    um = core.ready_work(con, "g1", T0, config=config.Config(limite_agentes=1))
    assert [x["fase"] for x in um["fila"]] == ["a"]
    dois = core.ready_work(con, "g1", T0, config=config.Config(limite_agentes=2))
    assert [x["fase"] for x in dois["fila"]] == ["a", "b"]


def test_limite_agentes_barra_start_phase_alem_do_teto(con, repo):
    fase(con, "a", touches=["a/**"])
    fase(con, "b", touches=["b/**"])
    cfg = config.Config(limite_agentes=1)
    core.start_phase(con, repo, "g1", "a", agora=T0, config=cfg)
    with pytest.raises(ErroBifrost, match="limit of 1 agents"):
        core.start_phase(con, repo, "g2", "b", agora=T0, config=cfg)


def _devolver(con, repo, cfg, rodadas):
    fase(con, "a")
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    for i in range(rodadas):
        commitar(wt, f"a{i}.txt")
        r = core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)
        core.claim_review(con, "c1", r["review"], T0)
        achado = [{"file": "a", "line": 1, "problem": "p", "expected": "e"}]
        core.submit_review(
            con, repo, "c1", r["review"], "changes_requested", findings=achado, agora=T0
        )
    commitar(wt, "final.txt")
    return wt


def test_max_rodadas_configurado_barra_no_teto(con, repo):
    cfg = config.Config(max_rodadas=1)
    wt = _devolver(con, repo, cfg, 1)
    with pytest.raises(ErroBifrost, match="limit of 1 returns"):
        core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)


def test_max_rodadas_abaixo_do_teto_ainda_aceita(con, repo):
    cfg = config.Config(max_rodadas=2)
    wt = _devolver(con, repo, cfg, 1)
    assert core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)["review"]


def test_liberar_rodada_soma_ao_max_rodadas_configurado(con):
    fase(con, "a")
    assert core.liberar_rodada(con, "a", config=config.Config(max_rodadas=5))["teto"] == 6


# ── fichas_glob e specs_glob ────────────────────────────────────────────────────────────────


def _ficha(pasta: Path, nome: str, id_: str) -> None:
    (pasta / nome).write_text(f'+++\nid = "{id_}"\ntitulo = "T"\n+++\n\ncorpo\n')


def test_fichas_glob_configurado_escolhe_os_arquivos(tmp_path):
    _ficha(tmp_path, "fic-1.md", "p-1")
    _ficha(tmp_path, "ut-2.md", "p-2")
    cfg = config.Config(fichas_glob="fic-*.md")
    assert [f.id for f in plano.ler_fichas(tmp_path, config=cfg)] == ["p-1"]
    assert [f.id for f in plano.ler_fichas(tmp_path)] == ["p-2"]


def test_specs_glob_configurado_escolhe_as_specs(tmp_path):
    specs = tmp_path / "specs"
    specs.mkdir()
    _ficha(specs, "S-1.md", "p-1")
    _ficha(specs, "SPEC-2.md", "p-2")
    cfg = config.Config(specs_glob="S-*.md")
    assert [f.id for f in plano.ler_fichas(tmp_path, specs, config=cfg)] == ["p-1"]
    assert [f.id for f in plano.ler_fichas(tmp_path, specs)] == ["p-2"]


def test_descobrir_specs_usa_o_specs_glob(tmp_path):
    area = tmp_path / "docs" / "specs" / "a"
    area.mkdir(parents=True)
    _ficha(area, "S-1.md", "p-1")
    unidades = tmp_path / "docs" / "plans" / "unidades"
    unidades.mkdir(parents=True)
    assert plano.descobrir_specs(unidades) == []
    assert plano.descobrir_specs(unidades, config.Config(specs_glob="S-*.md")) == [area]


def test_comum_configurado_vira_o_arquivo_de_regras_da_instrucao(con, repo, tmp_path):
    _ficha(tmp_path, "ut-1.md", "p-1")
    cfg = config.Config(comum=Path("regras.md"))
    plano.sincronizar(
        con,
        repo,
        plano.ler_fichas(tmp_path, config=cfg),
        base_branch="integ",
        plano="p",
        config=cfg,
    )
    instrucao = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(tmp_path / "regras.md") in instrucao and "_comum.md" not in instrucao


def test_cli_plan_sync_usa_o_comum_da_config(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "p.db"))
    pasta = repo / "unidades"
    pasta.mkdir()
    _ficha(pasta, "ut-1.md", "p-1")
    escrever(repo, 'comum = "regras.md"\n')
    assert (
        cli.main(["--repo", str(repo), "plan", "sync", str(pasta), "--base-branch", "integ"]) == 0
    )
    con = core.abrir(tmp_path / "p.db")
    instrucao = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(pasta / "regras.md") in instrucao


def test_erro_de_plano_vazio_cita_o_glob_configurado(con, repo):
    cfg = config.Config(fichas_glob="fic-*.md")
    with pytest.raises(ErroBifrost, match=re.escape("fic-*.md")):
        plano.sincronizar(con, repo, [], base_branch="integ", plano="p", config=cfg)


def test_indice_usa_o_specs_glob(con, tmp_path):
    area = tmp_path / "a"
    area.mkdir()
    _ficha(area, "S-1.md", "p-1")
    assert "[S-1]" not in plano.indice(con, tmp_path, T0)
    assert "[S-1]" in plano.indice(con, tmp_path, T0, config=config.Config(specs_glob="S-*.md"))


# ── integrar e branch_padrao no `bifrost merge` ───────────────────────────────────────────────


def _aprovada(repo, tmp_path, monkeypatch, fid="a"):
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)  # the owner at the terminal
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.abrir(db)
    fase(con, fid)
    dados = core.start_phase(con, repo, "g1", fid, agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    mesclar(repo, f"feat/t-{fid}")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    con.close()
    return r["review"]


def _script(repo: Path, nome: str = "integrar.sh") -> Path:
    s = repo / nome
    s.write_text('#!/bin/sh\nprintf "%s|%s|%s" "$1" "$2" "$3" > "$(dirname "$0")/saida.txt"\n')
    s.chmod(s.stat().st_mode | stat.S_IXUSR)
    return s


def test_merge_sem_integrar_e_nativo_e_explica_o_checkout_de_integracao(
    repo, tmp_path, monkeypatch, capsys
):
    _aprovada(repo, tmp_path, monkeypatch)
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    err = capsys.readouterr().err
    assert "[merge].worktree" in err  # sem script: merge nativo; o checkout atual não está na base


def test_merge_com_integrar_configurado_roda_o_script_com_o_contrato(repo, tmp_path, monkeypatch):
    rid = _aprovada(repo, tmp_path, monkeypatch)
    _script(repo, "meu.sh")
    escrever(repo, 'integrar = "meu.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--mensagem", "msg"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|msg"


def test_merge_com_script_na_linha_de_comando_dispensa_a_config(repo, tmp_path, monkeypatch):
    rid = _aprovada(repo, tmp_path, monkeypatch)
    s = _script(repo)
    assert cli.main(["--repo", str(repo), "merge", "a", "--script", str(s), "--mensagem", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_merge_branch_fora_do_padrao_configurado_cita_o_padrao(repo, tmp_path, monkeypatch, capsys):
    _aprovada(repo, tmp_path, monkeypatch)
    escrever(repo, 'branch_padrao = "wip/(?P<fase>.+)"\nintegrar = "x.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "wip/(?P<fase>.+)" in capsys.readouterr().err


def test_merge_extrai_o_sufixo_pelo_grupo_fase_configurado(repo, tmp_path, monkeypatch):
    rid = _aprovada(repo, tmp_path, monkeypatch)
    _script(repo)
    escrever(repo, 'branch_padrao = "feat/t-(?P<fase>.+)"\nintegrar = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--mensagem", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_merge_branch_padrao_aceita_digito_no_plano(repo, tmp_path, monkeypatch):
    # o padrão antigo (feat/[a-z]+-) recusava `feat/t2-a`
    monkeypatch.setattr(cli, "_terminal_interativo", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "d.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.abrir(db)
    core.upsert_phase(con, "a", plan="t2", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    mesclar(repo, "feat/t2-a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    con.close()
    _script(repo)
    escrever(repo, 'integrar = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--mensagem", "m"]) == 0
    assert (repo / "saida.txt").read_text().startswith("a|")


def test_erro_bifrost_mora_em_modulo_neutro_e_core_reexporta():
    from bifrost import core, erros

    assert core.ErroBifrost is erros.ErroBifrost


def test_merge_recusa_integrar_que_e_symlink_para_fora_do_repo(repo, tmp_path, monkeypatch, capsys):
    _aprovada(repo, tmp_path, monkeypatch)
    fora = tmp_path / "fora"
    fora.mkdir()
    alvo = _script(fora)
    (repo / "link.sh").symlink_to(alvo)
    escrever(repo, 'integrar = "link.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--mensagem", "m"]) == 1
    err = capsys.readouterr().err
    assert "integrar" in err and "outside the repository" in err
    assert not (fora / "saida.txt").exists() and not (repo / "saida.txt").exists()


# ── críticos embutidos ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "arquivo", [".bifrost/config.toml", ".bifrost/estado.jsonl", ".bifrost/memoria.jsonl"]
)
def test_arquivos_do_bifrost_sao_criticos_mesmo_sem_criticos_no_config(con, repo, arquivo):
    assert _criticidade(con, repo, arquivo, config.Config(criticos=())) == "critica"


def test_script_integrar_e_critico_mesmo_sem_criticos_no_config(con, repo):
    cfg = config.Config(integrar=Path("bin/integrar.sh"))
    assert _criticidade(con, repo, "bin/integrar.sh", cfg) == "critica"


def test_integrar_com_prefixo_ponto_barra_continua_critico(con, repo, tmp_path):
    escrever(tmp_path, 'integrar = "./bin/integrar.sh"\n')
    cfg = config.carregar(tmp_path)
    assert _criticidade(con, repo, "bin/integrar.sh", cfg) == "critica"


def test_outro_script_nao_e_critico_so_porque_integrar_existe(con, repo):
    cfg = config.Config(integrar=Path("bin/integrar.sh"))
    assert _criticidade(con, repo, "bin/outro.sh", cfg) == "normal"


def test_arquivo_comum_continua_normal(con, repo):
    assert _criticidade(con, repo, "src/a.py", config.Config()) == "normal"


def test_embutidos_somam_aos_criticos_configurados(con, repo):
    cfg = config.Config(criticos=("Dockerfile",))
    assert _criticidade(con, repo, ".bifrost/config.toml", cfg) == "critica"


def test_criticos_configurados_continuam_valendo_com_embutidos(con, repo):
    cfg = config.Config(criticos=("Dockerfile",))
    assert _criticidade(con, repo, "Dockerfile", cfg) == "critica"


def test_arquivo_parecido_com_embutido_nao_e_critico(con, repo):
    assert _criticidade(con, repo, ".bifrost/config.toml.bak", config.Config()) == "normal"
