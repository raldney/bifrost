"""`bifrost specs check`: generic rules and the ones in `[specs]` of `.bifrost/config.toml`."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core, specs
from bifrost.erros import ErroBifrost


def escrever(dir_: Path, nome: str, meta: str, corpo: str = "Texto da unidade.\n") -> Path:
    arq = dir_ / nome
    arq.parent.mkdir(parents=True, exist_ok=True)
    arq.write_text(f"+++\n{meta.strip()}\n+++\n\n{corpo}")
    return arq


def ficha(dir_: Path, nome: str, meta: str, corpo: str = "Texto da unidade.\n") -> Path:
    return escrever(dir_, f"ut-{nome}.md", meta, corpo)


def spec(dir_: Path, nome: str, meta: str, corpo: str = "Texto da spec.\n") -> Path:
    return escrever(dir_, f"SPEC-{nome}.md", meta, corpo)


def config(repo: Path, texto: str) -> None:
    (repo / ".bifrost").mkdir(parents=True, exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(texto)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "projeto"
    (r / "src").mkdir(parents=True)
    (r / "src" / "a.py").write_text("x\n")
    return r


@pytest.fixture
def fichas(repo: Path) -> Path:
    d = repo / "plano" / "unidades"
    d.mkdir(parents=True)
    ficha(d, "a", 'id = "t-a"\ntitulo = "A"\nraia = "R"\ntoca = ["src/a.py"]')
    ficha(d, "b", 'id = "t-b"\ntitulo = "B"\ndepende_de = ["t-a"]\nraia = "R"')
    return d


def problemas(rel: specs.Relatorio, nivel: str = "erro") -> list[specs.Problema]:
    return [p for p in rel.problemas if p.nivel == nivel]


def unico(rel: specs.Relatorio, nivel: str = "erro") -> specs.Problema:
    achados = problemas(rel, nivel)
    assert len(achados) == 1, rel.problemas
    return achados[0]


def test_conjunto_valido_nao_tem_problema_e_sai_0(repo, fichas):
    rel = specs.verificar(repo, fichas)
    assert rel.unidades == 2 and rel.problemas == ()
    assert rel.codigo() == 0


def test_campo_obrigatorio_ausente(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "title")
    assert "ut-c.md" in p.mensagem and "title" in p.mensagem


def test_prioridade_que_nao_e_inteiro(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "prioridade")


def test_depende_de_que_nao_e_lista_de_textos(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = "t-a"')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "depende_de")


def test_toca_com_item_que_nao_e_texto(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/a.py", 3]')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "toca")


def test_critica_que_nao_e_booleano(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\ncritica = "sim"')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "critica")


def test_campo_desconhecido_no_front_matter(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nfoo = 1')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "foo")
    assert "unknown field: foo" in p.mensagem


def test_front_matter_sem_fechamento(repo, fichas):
    (fichas / "ut-c.md").write_text('+++\nid = "t-c"\ntitulo = "C"\n')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "front matter")
    assert "no closing '+++' line" in p.mensagem


def test_front_matter_que_nao_e_toml(repo, fichas):
    (fichas / "ut-c.md").write_text('+++\nid = "t-c\n+++\n')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "front matter")
    assert "invalid TOML" in p.mensagem


def test_id_repetido_entre_fichas(repo, fichas):
    ficha(fichas, "dup", 'id = "t-a"\ntitulo = "Outra"')
    p = unico(specs.verificar(repo, fichas))
    assert p.campo == "id" and "t-a" in p.mensagem and "ut-dup.md" in p.mensagem


def test_id_repetido_entre_specs(repo, fichas, tmp_path):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-a"\ntitulo = "X"')
    spec(s, "y", 'id = "t-a"\ntitulo = "Y"')
    p = unico(specs.verificar(repo, fichas, [s]))
    assert p.campo == "id" and "t-a" in p.mensagem


def test_spec_com_o_id_de_uma_ficha_substitui_a_ficha(repo, fichas, tmp_path):
    # as in `plan sync`: the spec wins over the ficha with the same id; it is not a repeated id
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A pela spec"\nraia = "R"')
    rel = specs.verificar(repo, fichas, [s])
    assert rel.problemas == () and rel.unidades == 3


def test_depende_de_cita_id_inexistente(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-zero"]')
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "depende_de")
    assert "'t-zero'" in p.mensagem and "does not exist" in p.mensagem


def test_absorve_cita_id_inexistente(repo, fichas, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-zero"]')
    p = unico(specs.verificar(repo, fichas, [s]))
    assert (p.arquivo, p.campo) == ("SPEC-a.md", "absorve")
    assert "'t-zero'" in p.mensagem


def test_ciclo_de_dependencia_mostra_o_ciclo(repo, fichas):
    ficha(fichas, "a", 'id = "t-a"\ntitulo = "A"\ndepende_de = ["t-b"]')
    p = unico(specs.verificar(repo, fichas))
    assert p.campo == "depende_de"
    assert "t-a -> t-b -> t-a" in p.mensagem or "t-b -> t-a -> t-b" in p.mensagem


def test_unidade_que_absorve_a_si_mesma(repo, fichas, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-a"]')
    p = unico(specs.verificar(repo, fichas, [s]))
    assert (p.arquivo, p.campo) == ("SPEC-a.md", "absorve")
    assert "the unit itself" in p.mensagem


def test_duas_unidades_que_se_absorvem_mutuamente(repo, fichas, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-b"]')
    spec(s, "b", 'id = "t-b"\ntitulo = "B"\nabsorve = ["t-a"]')
    p = unico(specs.verificar(repo, fichas, [s]))
    assert p.campo == "absorve" and "t-a" in p.mensagem and "t-b" in p.mensagem
    assert "absorb each other" in p.mensagem


def test_toca_sobreposto_na_mesma_raia_sem_dependencia_avisa(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    rel = specs.verificar(repo, fichas)
    assert rel.codigo() == 0
    p = unico(rel, "aviso")
    assert p.campo == "toca"
    assert "t-a" in p.mensagem and "t-c" in p.mensagem and "src/a.py" in p.mensagem


def test_toca_sobreposto_com_dependencia_indireta_nao_avisa(repo, fichas):
    # t-c depends on t-b, which depends on t-a: they never run together, so there is no conflict
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ndepende_de = ["t-b"]\n'
          'toca = ["src/a.py"]')  # fmt: skip
    assert problemas(specs.verificar(repo, fichas), "aviso") == []


def test_toca_sobreposto_em_raias_diferentes_nao_avisa(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "S"\ntoca = ["src/a.py"]')
    assert problemas(specs.verificar(repo, fichas), "aviso") == []


def test_proibir_padroes_acha_o_texto_proibido(repo, fichas):
    config(repo, '[[specs.proibir_padroes]]\npadrao = "TODO"\nmotivo = "feche antes de fundir"\n')
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"', corpo="Falta fazer o TODO aqui.\n")
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "texto")
    assert "'TODO'" in p.mensagem and "feche antes de fundir" in p.mensagem


def test_sem_config_nenhuma_regra_configuravel_roda(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"', corpo="TODO e src/nao_existe.py\n")
    assert specs.verificar(repo, fichas).problemas == ()


def test_exigir_caminhos_acha_caminho_que_nao_existe(repo, fichas):
    config(repo, "[specs]\nexigir_caminhos_existentes = '`(src/[\\w./-]+)`'\n")
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"', corpo="Veja `src/sumiu.py`.\n")
    p = unico(specs.verificar(repo, fichas))
    assert (p.arquivo, p.campo) == ("ut-c.md", "texto")
    assert "src/sumiu.py" in p.mensagem


def test_exigir_caminhos_aceita_o_que_existe_ou_esta_no_toca(repo, fichas):
    config(repo, "[specs]\nexigir_caminhos_existentes = '`(src/[\\w./-]+)`'\n")
    ficha(
        fichas, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/novo/*.py"]',
        corpo="Use `src/a.py` e crie `src/novo/x.py`.\n",
    )  # fmt: skip
    assert specs.verificar(repo, fichas).problemas == ()


def test_config_com_regex_invalida_e_erro_de_configuracao(repo, fichas):
    config(repo, '[[specs.proibir_padroes]]\npadrao = "("\nmotivo = "x"\n')
    with pytest.raises(ErroBifrost, match="proibir_padroes"):
        specs.verificar(repo, fichas)


def test_config_com_caminhos_sem_grupo_de_captura(repo, fichas):
    config(repo, '[specs]\nexigir_caminhos_existentes = "src/\\\\w+"\n')
    with pytest.raises(ErroBifrost, match="exactly one capture group"):
        specs.verificar(repo, fichas)


def test_config_toml_invalido(repo, fichas):
    config(repo, "[specs\n")
    with pytest.raises(ErroBifrost, match=r"config\.toml"):
        specs.verificar(repo, fichas)


def test_json_traz_os_mesmos_dados(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"')
    dados = specs.para_json(specs.verificar(repo, fichas))
    assert dados["specs"] == 3 and dados["erros"] == 1 and dados["avisos"] == 0
    (achado,) = dados["problemas"]
    assert {k: achado[k] for k in ("nivel", "arquivo", "campo")} == {
        "nivel": "erro", "arquivo": "ut-c.md", "campo": "title",
    }  # fmt: skip
    assert "ut-c.md" in achado["mensagem"] and "title" in achado["mensagem"]


def test_cli_sai_1_com_erro_e_mostra_o_resumo(repo, fichas, capsys):
    ficha(fichas, "c", 'id = "t-c"')
    codigo = cli.main(["--repo", str(repo), "specs", "check", str(fichas)])
    saida = capsys.readouterr().out
    assert codigo == 1
    assert "error: " in saida and "ut-c.md" in saida
    assert saida.splitlines()[-1] == "3 specs, 1 errors, 0 warnings"


def test_cli_sai_0_com_so_aviso(repo, fichas, capsys):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/a.py"]')
    codigo = cli.main(["--repo", str(repo), "specs", "check", str(fichas)])
    assert codigo == 0
    assert "warning: " in capsys.readouterr().out


def test_cli_json_e_codigo_de_saida(repo, fichas, capsys):
    assert cli.main(["--repo", str(repo), "specs", "check", str(fichas), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "specs": 2, "erros": 0, "avisos": 0, "problemas": [],
    }  # fmt: skip


def test_cli_specs_repetivel_e_erro_de_config_sai_1(repo, fichas, tmp_path, capsys):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-x"\ntitulo = "X"')
    assert cli.main(["--repo", str(repo), "specs", "check", str(fichas), "--specs", str(s)]) == 0
    assert "3 specs" in capsys.readouterr().out
    config(repo, "[specs\n")
    assert cli.main(["--repo", str(repo), "specs", "check", str(fichas)]) == 1
    assert "bifrost: " in capsys.readouterr().err


def test_subcomando_specs_aparece_no_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "specs" in capsys.readouterr().out


def test_toca_sobreposto_ignora_unidade_ja_mesclada(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    assert len(problemas(specs.verificar(repo, fichas), "aviso")) == 1
    assert problemas(specs.verificar(repo, fichas, mescladas={"t-a"}), "aviso") == []


def test_mesclada_nao_esconde_erro_de_outra_regra(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-nada"]')
    rel = specs.verificar(repo, fichas, mescladas={"t-a", "t-c"})
    assert unico(rel).campo == "depende_de"


def test_cli_ignora_fases_mescladas_do_banco(repo, fichas, tmp_path, capsys):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    banco = tmp_path / "state.db"
    con = core.abrir(banco)
    con.execute(
        "INSERT INTO phases (id, plan, phase, slug, title, instructions, branch, base_branch,"
        " merged_sha) VALUES ('t-a','t','a','a','A','x','feat/t-a','main','abc')"
    )
    con.commit()
    con.close()
    args = ["--repo", str(repo), "--db", str(banco), "specs", "check", str(fichas)]
    assert cli.main(args) == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith("0 warnings")
    sem_banco = ["--repo", str(repo), "--db", str(tmp_path / "nao-existe.db"), *args[4:]]
    assert cli.main(sem_banco) == 0
    assert "1 warnings" in capsys.readouterr().out
    assert not (tmp_path / "nao-existe.db").exists()


# --- English canonical keys, old spellings as aliases ---------------------------------------


def test_chaves_em_ingles_valem_como_as_antigas(repo, tmp_path):
    d = repo / "plano" / "unidades"
    ficha(d, "a", 'id = "t-a"\ntitle = "A"\nlane = "R"\ntouches = ["src/a.py"]\npriority = 1')
    ficha(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]\nlane = "R"')
    rel = specs.verificar(repo, d)
    assert rel.unidades == 2 and rel.problemas == ()


def test_chaves_em_ingles_sao_validadas_como_as_antigas(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitle = "C"\ndepends_on = ["t-zero"]')
    p = unico(specs.verificar(repo, fichas))
    assert p.campo == "depends_on" and "field depends_on cites 't-zero'" in p.mensagem


def test_mensagem_cita_a_grafia_que_o_usuario_escreveu(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = unico(specs.verificar(repo, fichas))
    assert p.campo == "prioridade" and "field prioridade must be integer" in p.mensagem


def test_campo_nas_duas_grafias_e_erro(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitle = "C"\ntitulo = "C"')
    p = unico(specs.verificar(repo, fichas))
    assert p.campo == "titulo" and "duplicate field: title and titulo" in p.mensagem


def test_ciclo_e_conflito_de_toca_com_chaves_em_ingles(repo):
    d = repo / "plano" / "unidades"
    d.mkdir(parents=True)
    ficha(d, "a", 'id = "t-a"\ntitle = "A"\ndepends_on = ["t-b"]')
    ficha(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]')
    ficha(d, "c", 'id = "t-c"\ntitle = "C"\nlane = "R"\ntouches = ["src/a.py"]')
    ficha(d, "d", 'id = "t-d"\ntitle = "D"\nlane = "R"\ntouches = ["src/a.py"]')
    rel = specs.verificar(repo, d)
    assert "forms a cycle" in unico(rel).mensagem
    assert "conflicts with t-d" in unico(rel, "aviso").mensagem


def test_campos_do_padrao_nao_sao_desconhecidos(repo, fichas):
    ficha(fichas, "c", 'id = "t-c"\ntitle = "C"\nkind = "unit"\nstatus = "draft"\narea = "x"')
    assert specs.verificar(repo, fichas).problemas == ()
