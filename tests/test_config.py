"""`.bifrost/config.toml`: valores por repositório no lugar das constantes presas a um projeto."""

import re
import stat
from pathlib import Path

import pytest

from bifrost import cli, config, core, plan
from bifrost.core import BifrostError
from tests.conftest import commitar, merge_, phase

T0 = 1_000_000.0


def escrever(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


# ── carregar: padrões, arquivo, erros ───────────────────────────────────────────────────────


def test_sem_arquivo_valem_os_padroes_genericos(tmp_path):
    c = config.load(tmp_path)
    assert c.critical_paths == ()
    assert c.protected_branches == frozenset({"main", "master"})
    assert c.integration_script is None
    assert (c.units_glob, c.specs_glob) == ("ut-*.md", "SPEC-*.md")
    assert c.max_agents == 3 and c.max_rounds == 3
    assert c.common_rules == Path("_comum.md")
    assert re.fullmatch(c.branch_pattern, "feat/ut-1.4").group("phase") == "1.4"
    assert re.fullmatch(c.branch_pattern, "feat/t2-a").group("phase") == "a"  # dígito no plano


def test_le_todas_as_chaves(tmp_path):
    escrever(
        tmp_path,
        'critical_paths = ["db/", "Dockerfile"]\nprotected_branches = ["trunk"]\n'
        'integration_script = "tools/integrar.sh"\nunits_glob = "fic-*.md"\nspecs_glob = "S-*.md"\n'
        'branch_pattern = "wip/(?P<phase>.+)"\nmax_agents = 5\nmax_rounds = 2\n',
    )
    c = config.load(tmp_path)
    assert c.critical_paths == ("db/", "Dockerfile")
    assert c.protected_branches == frozenset({"trunk"})
    assert c.integration_script == Path("tools/integrar.sh")
    assert (c.units_glob, c.specs_glob) == ("fic-*.md", "S-*.md")
    assert c.branch_pattern == "wip/(?P<phase>.+)"
    assert (c.max_agents, c.max_rounds) == (5, 2)


def test_config_e_imutavel():
    with pytest.raises(AttributeError):
        config.Config().max_rounds = 9  # type: ignore[misc]


@pytest.mark.parametrize(
    ("text", "trecho"),
    [
        ("nada = 1", "nada"),
        ("max_agents = 0", "max_agents"),
        ('max_agents = "3"', "max_agents"),
        ("max_agents = true", "max_agents"),
        ("max_rounds = 0", "max_rounds"),
        ("max_rounds = 1.5", "max_rounds"),
        ('critical_paths = "db/"', "critical_paths"),
        ("critical_paths = [1]", "critical_paths"),
        ('critical_paths = ["db/", ""]', "critical_paths"),
        ('critical_paths = ["  "]', "critical_paths"),
        ('protected_branches = [""]', "protected_branches"),
        ('protected_branches = ["main", " "]', "protected_branches"),
        ('protected_branches = "main"', "protected_branches"),
        ("protected_branches = [2]", "protected_branches"),
        ("integration_script = 3", "integration_script"),
        ('integration_script = ""', "integration_script"),
        ('integration_script = "   "', "integration_script"),
        ('integration_script = "/bin/sh"', "integration_script"),
        ('integration_script = "tools/../../x.sh"', "integration_script"),
        ('integration_script = "../x.sh"', "integration_script"),
        ('common_rules = "/etc/regras.md"', "common_rules"),
        ('common_rules = "../regras.md"', "common_rules"),
        ('common_rules = ""', "common_rules"),
        ("units_glob = 1", "units_glob"),
        ('specs_glob = ""', "specs_glob"),
        ('branch_pattern = "feat/("', "branch_pattern"),
        ('branch_pattern = "feat/(.+)"', "phase"),
        ("isto não é toml", "config.toml"),
    ],
)
def test_valor_invalido_cita_a_chave_e_o_arquivo(tmp_path, text, trecho):
    escrever(tmp_path, text)
    with pytest.raises(BifrostError, match=re.escape(trecho)) as e:
        config.load(tmp_path)
    assert "config.toml" in str(e.value)


# ── criticos ────────────────────────────────────────────────────────────────────────────────


def _criticidade(con, repo, file, cfg):
    core.upsert_phase(con, "a", plan="t", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, file)
    return core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)["criticality"]


def test_criticos_padrao_vazio_nada_e_critico(con, repo):
    assert _criticidade(con, repo, "Dockerfile", config.Config()) == "normal"


def test_criticos_configurado_marca_o_prefixo_como_critico(con, repo):
    assert _criticidade(con, repo, "db/x.sql", config.Config(critical_paths=("db/",))) == "critical"


def test_criticos_configurado_nao_marca_arquivo_fora_do_prefixo(con, repo):
    assert _criticidade(con, repo, "src/x.py", config.Config(critical_paths=("db/",))) == "normal"


CRITICOS_DO_EXTRATOR = (
    "backend/migrations/", ".github/workflows/", "Dockerfile", "backend/server.py",
)  # fmt: skip


@pytest.mark.parametrize(
    ("file", "esperada"),
    [
        ("Dockerfile", "critical"),
        ("Dockerfile.dev", "normal"),
        ("sub/Dockerfile", "normal"),
        ("backend/server.py", "critical"),
        ("backend/server.pyc", "normal"),
        ("backend/migrations/0001.py", "critical"),
        ("backend/migrations/sub/0002.py", "critical"),
        ("backend/migrationsx/a.py", "normal"),
        (".github/workflows/ci.yml", "critical"),
        (".github/CODEOWNERS", "normal"),
    ],
)
def test_criticos_barra_final_e_prefixo_e_sem_barra_e_arquivo_exato(con, repo, file, esperada):
    cfg = config.Config(critical_paths=CRITICOS_DO_EXTRATOR)
    assert _criticidade(con, repo, file, cfg) == esperada


# ── branches_protegidas ─────────────────────────────────────────────────────────────────────


def test_branch_protegido_configurado_bloqueia_o_pedido_de_review(con, repo):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    cfg = config.Config(protected_branches=frozenset({"feat/t-a"}))
    with pytest.raises(BifrostError, match="protected"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)


def test_branch_fora_da_lista_nao_e_protegido(con, repo):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=config.Config())
    assert r["review"]


# ── limite_agentes e max_rodadas ────────────────────────────────────────────────────────────


def test_limite_agentes_configurado_corta_a_fila(con, repo):
    phase(con, "a")
    phase(con, "b")
    um = core.ready_work(con, "g1", T0, config=config.Config(max_agents=1))
    assert [x["phase"] for x in um["queue"]] == ["a"]
    dois = core.ready_work(con, "g1", T0, config=config.Config(max_agents=2))
    assert [x["phase"] for x in dois["queue"]] == ["a", "b"]


def test_limite_agentes_barra_start_phase_alem_do_teto(con, repo):
    phase(con, "a", touches=["a/**"])
    phase(con, "b", touches=["b/**"])
    cfg = config.Config(max_agents=1)
    core.start_phase(con, repo, "g1", "a", now=T0, config=cfg)
    with pytest.raises(BifrostError, match="limit of 1 agents"):
        core.start_phase(con, repo, "g2", "b", now=T0, config=cfg)


def _devolver(con, repo, cfg, rodadas):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    for i in range(rodadas):
        commitar(wt, f"a{i}.txt")
        r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
        core.claim_review(con, "c1", r["review"], T0)
        finding = [{"file": "a", "line": 1, "problem": "p", "expected": "e"}]
        core.submit_review(
            con, repo, "c1", r["review"], "changes_requested", findings=finding, now=T0
        )
    commitar(wt, "final.txt")
    return wt


def test_max_rodadas_configurado_barra_no_teto(con, repo):
    cfg = config.Config(max_rounds=1)
    wt = _devolver(con, repo, cfg, 1)
    with pytest.raises(BifrostError, match="limit of 1 returns"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)


def test_max_rodadas_abaixo_do_teto_ainda_aceita(con, repo):
    cfg = config.Config(max_rounds=2)
    wt = _devolver(con, repo, cfg, 1)
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)["review"]


def test_liberar_rodada_soma_ao_max_rodadas_configurado(con):
    phase(con, "a")
    assert core.grant_round(con, "a", config=config.Config(max_rounds=5))["cap"] == 6


# ── fichas_glob e specs_glob ────────────────────────────────────────────────────────────────


def _ficha(folder: Path, name: str, id_: str) -> None:
    (folder / name).write_text(f'+++\nid = "{id_}"\ntitulo = "T"\n+++\n\ncorpo\n')


def test_fichas_glob_configurado_escolhe_os_arquivos(tmp_path):
    _ficha(tmp_path, "fic-1.md", "p-1")
    _ficha(tmp_path, "ut-2.md", "p-2")
    cfg = config.Config(units_glob="fic-*.md")
    assert [f.id for f in plan.read_units(tmp_path, config=cfg)] == ["p-1"]
    assert [f.id for f in plan.read_units(tmp_path)] == ["p-2"]


def test_specs_glob_configurado_escolhe_as_specs(tmp_path):
    specs = tmp_path / "specs"
    specs.mkdir()
    _ficha(specs, "S-1.md", "p-1")
    _ficha(specs, "SPEC-2.md", "p-2")
    cfg = config.Config(specs_glob="S-*.md")
    assert [f.id for f in plan.read_units(tmp_path, specs, config=cfg)] == ["p-1"]
    assert [f.id for f in plan.read_units(tmp_path, specs)] == ["p-2"]


def test_descobrir_specs_usa_o_specs_glob(tmp_path):
    area = tmp_path / "docs" / "specs" / "a"
    area.mkdir(parents=True)
    _ficha(area, "S-1.md", "p-1")
    units = tmp_path / "docs" / "plans" / "unidades"
    units.mkdir(parents=True)
    assert plan.discover_specs(units) == []
    assert plan.discover_specs(units, config.Config(specs_glob="S-*.md")) == [area]


def test_comum_configurado_vira_o_arquivo_de_regras_da_instrucao(con, repo, tmp_path):
    _ficha(tmp_path, "ut-1.md", "p-1")
    cfg = config.Config(common_rules=Path("regras.md"))
    plan.synchronize(
        con,
        repo,
        plan.read_units(tmp_path, config=cfg),
        base_branch="integ",
        plan="p",
        config=cfg,
    )
    instrucao = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(tmp_path / "regras.md") in instrucao and "_comum.md" not in instrucao


def test_cli_plan_sync_usa_o_comum_da_config(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "p.db"))
    folder = repo / "unidades"
    folder.mkdir()
    _ficha(folder, "ut-1.md", "p-1")
    escrever(repo, 'common_rules = "regras.md"\n')
    assert (
        cli.main(["--repo", str(repo), "plan", "sync", str(folder), "--base-branch", "integ"]) == 0
    )
    con = core.open_db(tmp_path / "p.db")
    instrucao = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(folder / "regras.md") in instrucao


def test_erro_de_plano_vazio_cita_o_glob_configurado(con, repo):
    cfg = config.Config(units_glob="fic-*.md")
    with pytest.raises(BifrostError, match=re.escape("fic-*.md")):
        plan.synchronize(con, repo, [], base_branch="integ", plan="p", config=cfg)


def test_indice_usa_o_specs_glob(con, tmp_path):
    area = tmp_path / "a"
    area.mkdir()
    _ficha(area, "S-1.md", "p-1")
    assert "[S-1]" not in plan.index(con, tmp_path, T0)
    assert "[S-1]" in plan.index(con, tmp_path, T0, config=config.Config(specs_glob="S-*.md"))


# ── integrar e branch_padrao no `bifrost merge` ───────────────────────────────────────────────


def _aprovada(repo, tmp_path, monkeypatch, phase_id="a"):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)  # the owner at the terminal
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    phase(con, phase_id)
    data = core.start_phase(con, repo, "g1", phase_id, now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    merge_(repo, f"feat/t-{phase_id}")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    con.close()
    return r["review"]


def _script(repo: Path, name: str = "integrar.sh") -> Path:
    s = repo / name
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
    escrever(repo, 'integration_script = "meu.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "msg"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|msg"


def test_merge_com_script_na_linha_de_comando_dispensa_a_config(repo, tmp_path, monkeypatch):
    rid = _aprovada(repo, tmp_path, monkeypatch)
    s = _script(repo)
    assert cli.main(["--repo", str(repo), "merge", "a", "--script", str(s), "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_merge_branch_fora_do_padrao_configurado_cita_o_padrao(repo, tmp_path, monkeypatch, capsys):
    _aprovada(repo, tmp_path, monkeypatch)
    escrever(repo, 'branch_pattern = "wip/(?P<phase>.+)"\nintegration_script = "x.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "wip/(?P<phase>.+)" in capsys.readouterr().err


def test_merge_extrai_o_sufixo_pelo_grupo_fase_configurado(repo, tmp_path, monkeypatch):
    rid = _aprovada(repo, tmp_path, monkeypatch)
    _script(repo)
    escrever(repo, 'branch_pattern = "feat/t-(?P<phase>.+)"\nintegration_script = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_merge_branch_padrao_aceita_digito_no_plano(repo, tmp_path, monkeypatch):
    # o padrão antigo (feat/[a-z]+-) recusava `feat/t2-a`
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "d.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    core.upsert_phase(con, "a", plan="t2", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commitar(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    merge_(repo, "feat/t2-a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    con.close()
    _script(repo)
    escrever(repo, 'integration_script = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text().startswith("a|")


def test_erro_bifrost_mora_em_modulo_neutro_e_core_reexporta():
    from bifrost import core, errors

    assert core.BifrostError is errors.BifrostError


def test_merge_recusa_integrar_que_e_symlink_para_fora_do_repo(repo, tmp_path, monkeypatch, capsys):
    _aprovada(repo, tmp_path, monkeypatch)
    outside = tmp_path / "fora"
    outside.mkdir()
    target = _script(outside)
    (repo / "link.sh").symlink_to(target)
    escrever(repo, 'integration_script = "link.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 1
    err = capsys.readouterr().err
    assert "integration_script" in err and "outside the repository" in err
    assert not (outside / "saida.txt").exists() and not (repo / "saida.txt").exists()


# ── críticos embutidos ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "file", [".bifrost/config.toml", ".bifrost/estado.jsonl", ".bifrost/memoria.jsonl"]
)
def test_arquivos_do_bifrost_sao_criticos_mesmo_sem_criticos_no_config(con, repo, file):
    assert _criticidade(con, repo, file, config.Config(critical_paths=())) == "critical"


def test_script_integrar_e_critico_mesmo_sem_criticos_no_config(con, repo):
    cfg = config.Config(integration_script=Path("bin/integrar.sh"))
    assert _criticidade(con, repo, "bin/integrar.sh", cfg) == "critical"


def test_integrar_com_prefixo_ponto_barra_continua_critico(con, repo, tmp_path):
    escrever(tmp_path, 'integration_script = "./bin/integrar.sh"\n')
    cfg = config.load(tmp_path)
    assert _criticidade(con, repo, "bin/integrar.sh", cfg) == "critical"


def test_outro_script_nao_e_critico_so_porque_integrar_existe(con, repo):
    cfg = config.Config(integration_script=Path("bin/integrar.sh"))
    assert _criticidade(con, repo, "bin/outro.sh", cfg) == "normal"


def test_arquivo_comum_continua_normal(con, repo):
    assert _criticidade(con, repo, "src/a.py", config.Config()) == "normal"


def test_embutidos_somam_aos_criticos_configurados(con, repo):
    cfg = config.Config(critical_paths=("Dockerfile",))
    assert _criticidade(con, repo, ".bifrost/config.toml", cfg) == "critical"


def test_criticos_configurados_continuam_valendo_com_embutidos(con, repo):
    cfg = config.Config(critical_paths=("Dockerfile",))
    assert _criticidade(con, repo, "Dockerfile", cfg) == "critical"


def test_arquivo_parecido_com_embutido_nao_e_critico(con, repo):
    assert _criticidade(con, repo, ".bifrost/config.toml.bak", config.Config()) == "normal"
