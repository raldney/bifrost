"""`bifrost specs check`: generic rules and the ones in `[specs]` of `.bifrost/config.toml`."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core, specs
from bifrost.errors import BifrostError


def write(dir_: Path, name: str, meta: str, body: str = "Texto da unidade.\n") -> Path:
    file_path = dir_ / name
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(f"+++\n{meta.strip()}\n+++\n\n{body}")
    return file_path


def unit(dir_: Path, name: str, meta: str, body: str = "Texto da unidade.\n") -> Path:
    return write(dir_, f"ut-{name}.md", meta, body)


def spec(dir_: Path, name: str, meta: str, body: str = "Texto da spec.\n") -> Path:
    return write(dir_, f"SPEC-{name}.md", meta, body)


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


def single(rel: specs.Report, level: str = "error") -> specs.Problem:
    findings = problems(rel, level)
    assert len(findings) == 1, rel.problems
    return findings[0]


def test_valid_set_has_no_problem_and_exits_0(repo, units):
    rel = specs.verify(repo, units)
    assert rel.units == 2 and rel.problems == ()
    assert rel.code() == 0


def test_missing_required_field(repo, units):
    unit(units, "c", 'id = "t-c"')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "title")
    assert "ut-c.md" in p.message and "title" in p.message


def test_priority_that_is_not_integer(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "prioridade")


def test_depends_on_that_is_not_list_of_texts(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = "t-a"')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "depende_de")


def test_touches_item_that_is_not_text(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/a.py", 3]')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "toca")


def test_critical_that_is_not_boolean(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ncritica = "sim"')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "critica")


def test_field_unknown_in_front_matter(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nfoo = 1')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "foo")
    assert "unknown field: foo" in p.message


def test_front_matter_without_closing(repo, units):
    (units / "ut-c.md").write_text('+++\nid = "t-c"\ntitulo = "C"\n')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "front matter")
    assert "no closing '+++' line" in p.message


def test_front_matter_that_is_not_toml(repo, units):
    (units / "ut-c.md").write_text('+++\nid = "t-c\n+++\n')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "front matter")
    assert "invalid TOML" in p.message


def test_id_repeated_between_cards(repo, units):
    unit(units, "dup", 'id = "t-a"\ntitulo = "Outra"')
    p = single(specs.verify(repo, units))
    assert p.field_name == "id" and "t-a" in p.message and "ut-dup.md" in p.message


def test_id_repeated_between_specs(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-a"\ntitulo = "X"')
    spec(s, "y", 'id = "t-a"\ntitulo = "Y"')
    p = single(specs.verify(repo, units, [s]))
    assert p.field_name == "id" and "t-a" in p.message


def test_spec_with_id_of_one_card_replaces_card(repo, units, tmp_path):
    # as in `plan sync`: the spec wins over the card with the same id; it is not a repeated id
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A pela spec"\nraia = "R"')
    rel = specs.verify(repo, units, [s])
    assert rel.problems == () and rel.units == 3


def test_depends_on_cites_nonexistent_id(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-zero"]')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "depende_de")
    assert "'t-zero'" in p.message and "does not exist" in p.message


def test_absorbs_cites_nonexistent_id(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-zero"]')
    p = single(specs.verify(repo, units, [s]))
    assert (p.file, p.field_name) == ("SPEC-a.md", "absorve")
    assert "'t-zero'" in p.message


def test_dependency_cycle_is_shown(repo, units):
    unit(units, "a", 'id = "t-a"\ntitulo = "A"\ndepende_de = ["t-b"]')
    p = single(specs.verify(repo, units))
    assert p.field_name == "depende_de"
    assert "t-a -> t-b -> t-a" in p.message or "t-b -> t-a -> t-b" in p.message


def test_unit_that_absorbs_itself(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-a"]')
    p = single(specs.verify(repo, units, [s]))
    assert (p.file, p.field_name) == ("SPEC-a.md", "absorve")
    assert "the unit itself" in p.message


def test_two_units_that_absorb_each_other(repo, units, tmp_path):
    s = tmp_path / "specs"
    spec(s, "a", 'id = "t-a"\ntitulo = "A"\nabsorve = ["t-b"]')
    spec(s, "b", 'id = "t-b"\ntitulo = "B"\nabsorve = ["t-a"]')
    p = single(specs.verify(repo, units, [s]))
    assert p.field_name == "absorve" and "t-a" in p.message and "t-b" in p.message
    assert "absorb each other" in p.message


def test_overlapping_touches_in_same_lane_without_dependency_warn(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    rel = specs.verify(repo, units)
    assert rel.code() == 0
    p = single(rel, "warning")
    assert p.field_name == "toca"
    assert "t-a" in p.message and "t-c" in p.message and "src/a.py" in p.message


def test_overlapping_touches_with_indirect_dependency_do_not_warn(repo, units):
    # t-c depends on t-b, which depends on t-a: they never run together, so there is no conflict
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ndepende_de = ["t-b"]\n'
          'toca = ["src/a.py"]')  # fmt: skip
    assert problems(specs.verify(repo, units), "warning") == []


def test_overlapping_touches_in_different_lanes_do_not_warn(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "S"\ntoca = ["src/a.py"]')
    assert problems(specs.verify(repo, units), "warning") == []


def test_default_forbid_rule_finds_forbidden_text(repo, units):
    config(
        repo, '[[specs.forbidden_patterns]]\npattern = "TODO"\nreason = "feche antes de fundir"\n'
    )
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="Falta fazer o TODO aqui.\n")
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "text")
    assert "'TODO'" in p.message and "feche antes de fundir" in p.message


def test_without_config_no_configurable_rule_runs(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="TODO e src/nao_existe.py\n")
    assert specs.verify(repo, units).problems == ()


def test_require_paths_finds_missing_path(repo, units):
    config(repo, "[specs]\nrequired_existing_paths = '`(src/[\\w./-]+)`'\n")
    unit(units, "c", 'id = "t-c"\ntitulo = "C"', body="Veja `src/sumiu.py`.\n")
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "text")
    assert "src/sumiu.py" in p.message


def test_require_paths_accepts_existing_or_touched_path(repo, units):
    config(repo, "[specs]\nrequired_existing_paths = '`(src/[\\w./-]+)`'\n")
    unit(
        units, "c", 'id = "t-c"\ntitulo = "C"\ntoca = ["src/novo/*.py"]',
        body="Use `src/a.py` e crie `src/novo/x.py`.\n",
    )  # fmt: skip
    assert specs.verify(repo, units).problems == ()


def test_invalid_regex_in_config_is_configuration_error(repo, units):
    config(repo, '[[specs.forbidden_patterns]]\npattern = "("\nreason = "x"\n')
    with pytest.raises(BifrostError, match="forbidden_patterns"):
        specs.verify(repo, units)


def test_config_paths_without_capture_group(repo, units):
    config(repo, '[specs]\nrequired_existing_paths = "src/\\\\w+"\n')
    with pytest.raises(BifrostError, match="exactly one capture group"):
        specs.verify(repo, units)


def test_config_toml_invalid(repo, units):
    config(repo, "[specs\n")
    with pytest.raises(BifrostError, match=r"config\.toml"):
        specs.verify(repo, units)


def test_json_output_has_same_findings_as_text(repo, units):
    unit(units, "c", 'id = "t-c"')
    data = specs.to_json(specs.verify(repo, units))
    assert data["specs"] == 3 and data["errors"] == 1 and data["warnings"] == 0
    (finding,) = data["problems"]
    assert {k: finding[k] for k in ("level", "file", "field")} == {
        "level": "error", "file": "ut-c.md", "field": "title",
    }  # fmt: skip
    assert "ut-c.md" in finding["message"] and "title" in finding["message"]


def test_cli_exits_1_on_error_and_shows_summary(repo, units, capsys):
    unit(units, "c", 'id = "t-c"')
    code = cli.main(["--repo", str(repo), "specs", "check", str(units)])
    output = capsys.readouterr().out
    assert code == 1
    assert "error: " in output and "ut-c.md" in output
    assert output.splitlines()[-1] == "3 specs, 1 errors, 0 warnings"


def test_cli_exits_0_with_only_warnings(repo, units, capsys):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/a.py"]')
    code = cli.main(["--repo", str(repo), "specs", "check", str(units)])
    assert code == 0
    assert "warning: " in capsys.readouterr().out


def test_cli_json_output_and_exit_code(repo, units, capsys):
    assert cli.main(["--repo", str(repo), "specs", "check", str(units), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "specs": 2, "errors": 0, "warnings": 0, "problems": [],
    }  # fmt: skip


def test_cli_specs_is_repeatable_and_config_error_exits_1(repo, units, tmp_path, capsys):
    s = tmp_path / "specs"
    spec(s, "x", 'id = "t-x"\ntitulo = "X"')
    assert cli.main(["--repo", str(repo), "specs", "check", str(units), "--specs", str(s)]) == 0
    assert "3 specs" in capsys.readouterr().out
    config(repo, "[specs\n")
    assert cli.main(["--repo", str(repo), "specs", "check", str(units)]) == 1
    assert "bifrost: " in capsys.readouterr().err


def test_specs_subcommand_appears_in_help(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "specs" in capsys.readouterr().out


def test_overlapping_touches_ignore_already_merged_unit(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nraia = "R"\ntoca = ["src/*.py"]')
    assert len(problems(specs.verify(repo, units), "warning")) == 1
    assert problems(specs.verify(repo, units, merged={"t-a"}), "warning") == []


def test_merged_unit_does_not_hide_other_rule_error(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\ndepende_de = ["t-nada"]')
    rel = specs.verify(repo, units, merged={"t-a", "t-c"})
    assert single(rel).field_name == "depende_de"


def test_cli_ignores_merged_phases_in_db(repo, units, tmp_path, capsys):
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
    without_db = ["--repo", str(repo), "--db", str(tmp_path / "nao-existe.db"), *args[4:]]
    assert cli.main(without_db) == 0
    assert "1 warnings" in capsys.readouterr().out
    assert not (tmp_path / "nao-existe.db").exists()


# --- English canonical keys, old spellings as aliases ---------------------------------------


def test_english_keys_pass_verification(repo, tmp_path):
    d = repo / "plano" / "unidades"
    unit(d, "a", 'id = "t-a"\ntitle = "A"\nlane = "R"\ntouches = ["src/a.py"]\npriority = 1')
    unit(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]\nlane = "R"')
    rel = specs.verify(repo, d)
    assert rel.units == 2 and rel.problems == ()


def test_english_keys_are_validated(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\ndepends_on = ["t-zero"]')
    p = single(specs.verify(repo, units))
    assert p.field_name == "depends_on" and "field depends_on cites 't-zero'" in p.message


def test_message_cites_spelling_user_wrote(repo, units):
    unit(units, "c", 'id = "t-c"\ntitulo = "C"\nprioridade = "alta"')
    p = single(specs.verify(repo, units))
    assert p.field_name == "prioridade" and "field prioridade must be integer" in p.message


def test_field_in_two_spellings_is_error(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\ntitulo = "C"')
    p = single(specs.verify(repo, units))
    assert p.field_name == "titulo" and "duplicate field: title and titulo" in p.message


def test_cycle_and_touches_conflict_with_english_keys(repo):
    d = repo / "plano" / "unidades"
    d.mkdir(parents=True)
    unit(d, "a", 'id = "t-a"\ntitle = "A"\ndepends_on = ["t-b"]')
    unit(d, "b", 'id = "t-b"\ntitle = "B"\ndepends_on = ["t-a"]')
    unit(d, "c", 'id = "t-c"\ntitle = "C"\nlane = "R"\ntouches = ["src/a.py"]')
    unit(d, "d", 'id = "t-d"\ntitle = "D"\nlane = "R"\ntouches = ["src/a.py"]')
    rel = specs.verify(repo, d)
    assert "forms a cycle" in single(rel).message
    assert "conflicts with t-d" in single(rel, "warning").message


def test_default_fields_are_not_unknown(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\nkind = "unit"\nstatus = "draft"\narea = "x"')
    assert specs.verify(repo, units).problems == ()


def test_checks_is_a_list_of_commands(repo, units):
    unit(units, "c", 'id = "t-c"\ntitle = "C"\nchecks = ["pytest -q"]')
    assert specs.verify(repo, units).problems == ()
    unit(units, "c", 'id = "t-c"\ntitle = "C"\nchecks = "pytest -q"')
    p = single(specs.verify(repo, units))
    assert (p.file, p.field_name) == ("ut-c.md", "checks")
