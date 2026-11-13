"""`bifrost specs check`: generic rules and the ones in `[specs]` of `.bifrost/config.toml`."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core, specs
from bifrost.errors import BifrostError


def escrever(dir_: Path, name: str, meta: str, body: str = "Texto da unidade.\n") -> Path:
    file_path = dir_ / name
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(f"+++\n{meta.strip()}\n+++\n\n{body}")
    return file_path


def unit(dir_: Path, name: str, meta: str, body: str = "Texto da unidade.\n") -> Path:
    return escrever(dir_, f"ut-{name}.md", meta, body)


def spec(dir_: Path, name: str, meta: str, body: str = "Texto da spec.\n") -> Path:
    return escrever(dir_, f"SPEC-{name}.md", meta, body)


def config(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(parents=True, exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "projeto"
    (r / "src").mkdir(parents=True)
    (r / "src" / "a.py").write_text("x\n")
    return r


@pytest.fixture
def units(repo: Path) -> Path:
    d = repo / "plano" / "unidades"
    d.mkdir(parents=True)
    unit(d, "a", 'id = "t-a"\ntitulo = "A"\nraia = "R"\ntoca = ["src/a.py"]')
    unit(d, "b", 'id = "t-b"\ntitulo = "B"\ndepende_de = ["t-a"]\nraia = "R"')
    return d


def problems(rel: specs.Report, level: str = "error") -> list[specs.Problem]:
    return [p for p in rel.problems if p.level == level]


def unico(rel: specs.Report, level: str = "error") -> specs.Problem:
    findings = problems(rel, level)
    assert len(findings) == 1, rel.problems
    return findings[0]


def test_conjunto_valido_nao_tem_problema_e_sai_0(repo, units):
    rel = specs.verify(repo, units)
    assert rel.units == 2 and rel.problems == ()
    assert rel.code() == 0


def test_campo_obrigatorio_ausente(repo, units):
    unit(units, "c", 'id = "t-c"')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "title")
    assert "ut-c.md" in p.message and "title" in p.message


def test_prioridade_que_nao_e_inteiro(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "prioridade")


def test_depende_de_que_nao_e_lista_de_textos(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = "t-a"')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "depende_de")


def test_toca_com_item_que_nao_e_texto(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/a.py", 3]')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "toca")


def test_critica_que_nao_e_booleano(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ncritica = "sim"')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "critica")


def test_campo_desconhecido_no_front_matter(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nfoo = 1')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "foo")
    assert "unknown field: foo" in p.message


def test_front_matter_sem_fechamento(repo, units):
    (units / "ut-c.md").write_text('+++\nid = "t-c"\ntitulo = "C"\n')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "front matter")
    assert "no closing '+++' line" in p.message


def test_front_matter_que_nao_e_toml(repo, units):
    (units / "ut-c.md").write_text('+++\nid = "t-c\n+++\n')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "front matter")
    assert "invalid TOML" in p.message


def test_id_repetido_entre_fichas(repo, units):
    unit(units, "dup", 'id = "t-a"\ntitulo = "Outra"')
    p = unico(specs.verify(repo, units))
    assert p.field_name == "id" and "t-a" in p.message and "ut-dup.md" in p.message


def test_id_repetido_entre_specs(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-a"\ntitulo = "X"')
    spec(s, "y", 'id = "t-a"\ntitulo = "Y"')
    p = unico(specs.verify(repo, units, [s]))
    assert p.field_name == "id" and "t-a" in p.message


def test_spec_com_o_id_de_uma_ficha_substitui_a_ficha(repo, units, tmp_path):
    # as in `plan sync`: the spec wins over the ficha with the same id; it is not a repeated id
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A pela spec"\nraia = "R"')
    rel = specs.verify(repo, units, [s])
    assert rel.problems == () and rel.units == 3


def test_depende_de_cita_id_inexistente(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-zero"]')
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "depende_de")
    assert "'t-zero'" in p.message and "does not exist" in p.message


def test_absorve_cita_id_inexistente(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-zero"]')
    p = unico(specs.verify(repo, units, [s]))
    assert (p.file, p.field_name) == ("SPEC-a.md", "absorve")
    assert "'t-zero'" in p.message


def test_ciclo_de_dependencia_mostra_o_ciclo(repo, units):
    unit(units, "a", 'id = "t-a"\ntitulo = "A"\ndepende_de = ["t-b"]')
    p = unico(specs.verify(repo, units))
    assert p.field_name == "depende_de"
    assert "t-a -> t-b -> t-a" in p.message or "t-b -> t-a -> t-b" in p.message


def test_unidade_que_absorve_a_si_mesma(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-a"]')
    p = unico(specs.verify(repo, units, [s]))
    assert (p.file, p.field_name) == ("SPEC-a.md", "absorve")
    assert "the unit itself" in p.message


def test_duas_unidades_que_se_absorvem_mutuamente(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-b"]')
    spec(s, "b", 'id = "t-b"\ntitulo = "B"\nabsorve = ["t-a"]')
    p = unico(specs.verify(repo, units, [s]))
    assert p.field_name == "absorve" and "t-a" in p.message and "t-b" in p.message
    assert "absorb each other" in p.message


def test_toca_sobreposto_na_mesma_raia_sem_dependencia_avisa(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    rel = specs.verify(repo, units)
    assert rel.code() == 0
    p = unico(rel, "warning")
    assert p.field_name == "toca"
    assert "t-a" in p.message and "t-c" in p.message and "src/a.py" in p.message


def test_toca_sobreposto_com_dependencia_indireta_nao_avisa(repo, units):
    # t-c depends on t-b, which depends on t-a: they never run together, so there is no conflict
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ndepende_de = ["t-b"]\n'
          'toca = ["src/a.py"]')  # fmt: skip
    assert problems(specs.verify(repo, units), "warning") == []


def test_toca_sobreposto_em_raias_diferentes_nao_avisa(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "S"\ntoca = ["src/a.py"]')
    assert problems(specs.verify(repo, units), "warning") == []


def test_proibir_padroes_acha_o_texto_proibido(repo, units):
    config(
        repo, '[[specs.forbidden_patterns]]\npattern = "TODO"\nreason = "feche antes de fundir"\n'
    )
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="Falta fazer o TODO aqui.\n")
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "text")
    assert "'TODO'" in p.message and "feche antes de fundir" in p.message


def test_sem_config_nenhuma_regra_configuravel_roda(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="TODO e src/nao_existe.py\n")
    assert specs.verify(repo, units).problems == ()


def test_exigir_caminhos_acha_caminho_que_nao_existe(repo, units):
    config(repo, "[specs]\nrequired_existing_paths = '`(src/[\\w./-]+)`'\n")
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="Veja `src/sumiu.py`.\n")
    p = unico(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "text")
    assert "src/sumiu.py" in p.message


def test_exigir_caminhos_aceita_o_que_existe_ou_esta_no_toca(repo, units):
    config(repo, "[specs]\nrequired_existing_paths = '`(src/[\\w./-]+)`'\n")
    unit(
        units, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/novo/*.py"]',
        body="Use `src/a.py` e crie `src/novo/x.py`.\n",
    )  # fmt: skip
    assert specs.verify(repo, units).problems == ()


def test_config_com_regex_invalida_e_erro_de_configuracao(repo, units):
    config(repo, '[[specs.forbidden_patterns]]\npattern = "("\nreason = "x"\n')
    with pytest.raises(BifrostError, match="forbidden_patterns"):
        specs.verify(repo, units)


def test_config_com_caminhos_sem_grupo_de_captura(repo, units):
    config(repo, '[specs]\nrequired_existing_paths = "src/\\\\w+"\n')
    with pytest.raises(BifrostError, match="exactly one capture group"):
        specs.verify(repo, units)


def test_config_toml_invalido(repo, units):
    config(repo, "[specs\n")
    with pytest.raises(BifrostError, match=r"config\.toml"):
        specs.verify(repo, units)


def test_json_traz_os_mesmos_dados(repo, units):
    unit(units, "c", 'id = "t-c"')
    data = specs.to_json(specs.verify(repo, units))
    assert data["specs"] == 3 and data["errors"] == 1 and data["warnings"] == 0
    (finding,) = data["problems"]
    assert {k: finding[k] for k in ("level", "file", "field")} == {
        "level": "error", "file": "ut-c.md", "field": "title",
    }  # fmt: skip
    assert "ut-c.md" in finding["message"] and "title" in finding["message"]


def test_cli_sai_1_com_erro_e_mostra_o_resumo(repo, units, capsys):
    unit(units, "c", 'id = "t-c"')
    code = cli.main(["--repo", str(repo), "specs", "check", str(units)])
    output = capsys.readouterr().out
    assert code == 1
    assert "error: " in output and "ut-c.md" in output
    assert output.splitlines()[-1] == "3 specs, 1 errors, 0 warnings"


def test_cli_sai_0_com_so_aviso(repo, units, capsys):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/a.py"]')
    code = cli.main(["--repo", str(repo), "specs", "check", str(units)])
    assert code == 0
    assert "warning: " in capsys.readouterr().out


def test_cli_json_e_codigo_de_saida(repo, units, capsys):
    assert cli.main(["--repo", str(repo), "specs", "check", str(units), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "specs": 2, "errors": 0, "warnings": 0, "problems": [],
    }  # fmt: skip


def test_cli_specs_repetivel_e_erro_de_config_sai_1(repo, units, tmp_path, capsys):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-x"\ntitulo = "X"')
    assert cli.main(["--repo", str(repo), "specs", "check", str(units), "--specs", str(s)]) == 0
    assert "3 specs" in capsys.readouterr().out
    config(repo, "[specs\n")
    assert cli.main(["--repo", str(repo), "specs", "check", str(units)]) == 1
    assert "bifrost: " in capsys.readouterr().err


def test_subcomando_specs_aparece_no_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "specs" in capsys.readouterr().out


def test_toca_sobreposto_ignora_unidade_ja_mesclada(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    assert len(problems(specs.verify(repo, units), "warning")) == 1
    assert problems(specs.verify(repo, units, merged={"t-a"}), "warning") == []


def test_mesclada_nao_esconde_erro_de_outra_regra(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-nada"]')
    rel = specs.verify(repo, units, merged={"t-a", "t-c"})
    assert unico(rel).field_name == "depende_de"


def test_cli_ignora_fases_mescladas_do_banco(repo, units, tmp_path, capsys):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    db = tmp_path / "state.db"
    con = core.open_db(db)
    con.execute(
        "INSERT INTO phases (id, plan, phase, slug, title, instructions, branch, base_branch,"
        " merged_sha) VALUES ('t-a','t','a','a','A','x','feat/t-a','main','abc')"
    )
    con.commit()
    con.close()
    args = ["--repo", str(repo), "--db", str(db), "specs", "check", str(units)]
    assert cli.main(args) == 0
    assert capsys.readouterr().out.splitlines()[-1].endswith("0 warnings")
    sem_banco = ["--repo", str(repo), "--db", str(tmp_path / "nao-existe.db"), *args[4:]]
    assert cli.main(sem_banco) == 0
    assert "1 warnings" in capsys.readouterr().out
    assert not (tmp_path / "nao-existe.db").exists()


# --- English canonical keys, old spellings as aliases ---------------------------------------


def test_chaves_em_ingles_valem_como_as_antigas(repo, tmp_path):
    d = repo / "plano" / "unidades"
    unit(d, "a", 'id = "t-a"\ntitle = "A"\nlane = "R"\ntouches = ["src/a.py"]\npriority = 1')
    unit(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]\nlane = "R"')
    rel = specs.verify(repo, d)
    assert rel.units == 2 and rel.problems == ()


def test_chaves_em_ingles_sao_validadas_como_as_antigas(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\ndepends_on = ["t-zero"]')
    p = unico(specs.verify(repo, units))
    assert p.field_name == "depends_on" and "field depends_on cites 't-zero'" in p.message


def test_mensagem_cita_a_grafia_que_o_usuario_escreveu(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = unico(specs.verify(repo, units))
    assert p.field_name == "prioridade" and "field prioridade must be integer" in p.message


def test_campo_nas_duas_grafias_e_erro(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\ntitulo = "C"')
    p = unico(specs.verify(repo, units))
    assert p.field_name == "titulo" and "duplicate field: title and titulo" in p.message


def test_ciclo_e_conflito_de_toca_com_chaves_em_ingles(repo):
    d = repo / "plano" / "unidades"
    d.mkdir(parents=True)
    unit(d, "a", 'id = "t-a"\ntitle = "A"\ndepends_on = ["t-b"]')
    unit(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]')
    unit(d, "c", 'id = "t-c"\ntitle = "C"\nlane = "R"\ntouches = ["src/a.py"]')
    unit(d, "d", 'id = "t-d"\ntitle = "D"\nlane = "R"\ntouches = ["src/a.py"]')
    rel = specs.verify(repo, d)
    assert "forms a cycle" in unico(rel).message
    assert "conflicts with t-d" in unico(rel, "warning").message


def test_campos_do_padrao_nao_sao_desconhecidos(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\nkind = "unit"\nstatus = "draft"\narea = "x"')
    assert specs.verify(repo, units).problems == ()
