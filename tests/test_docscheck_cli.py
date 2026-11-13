"""`bifrost docs check` from the command line: output, exit code, state read, no writes."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core
from tests.conftest import phase

UNIDADE = 'id = "pjc-1"\ntitle = "T"\nkind = "unit"\nstatus = "active"'


@pytest.fixture
def projeto(tmp_path: Path, monkeypatch) -> Path:
    r = tmp_path / "projeto"
    (r / "docs/plans/unidades").mkdir(parents=True)
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "estado.db"))
    return r


def doc(projeto: Path, text: str, name: str = "ut-a.md") -> Path:
    file_path = projeto / "docs/plans/unidades" / name
    file_path.write_text(text)
    return file_path


def run(projeto: Path, *args: str) -> int:
    return cli.main(["--repo", str(projeto), "docs", "check", *args])


def test_human_output_one_line_per_finding_and_summary(projeto, capsys):
    doc(projeto, f'+++\n{UNIDADE}\ndepends_on = ["x"]\n+++\n\n`abcdef1`\n')
    assert run(projeto) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == (
        "docs/plans/unidades/ut-a.md: ERROR: depends_on: "
        "field depends_on cites 'x', which does not exist"
    )
    assert lines[1].startswith("docs/plans/unidades/ut-a.md: WARNING: text: commit anchor")
    assert lines[-1] == "1 documents (unit 1); 1 errors, 1 warnings"


def test_warning_exits_0_and_strict_exits_1(projeto, capsys):
    doc(projeto, f"+++\n{UNIDADE}\n+++\n\n`abcdef1`\n")
    assert run(projeto) == 0
    assert run(projeto, "--strict") == 1
    capsys.readouterr()


def test_json_output_has_findings_and_counts(projeto, capsys):
    doc(projeto, f"+++\n{UNIDADE}\n+++\n\n`abcdef1`\n")
    assert run(projeto, "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["documents"] == {"unit": 1} and data["errors"] == 0 and data["warnings"] == 1
    assert data["by_rule"] == {"warning:anchor-sha": 1}
    (a,) = data["findings"]
    assert (a["level"], a["path"], a["rule"]) == (
        "warning", "docs/plans/unidades/ut-a.md", "anchor-sha",
    )  # fmt: skip


def test_paths_given_on_command_line(projeto, capsys):
    a = doc(projeto, f"+++\n{UNIDADE}\n+++\n", "ut-a.md")
    doc(projeto, '+++\nid = "pjc-2"\nkind = "unit"\nfoo = 1\n+++\n', "ut-b.md")
    assert run(projeto, str(a)) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("1 documents (unit 1); 0 errors")


def test_phase_merged_in_bifrost_db_becomes_warning(projeto, tmp_path, capsys):
    doc(projeto, f"+++\n{UNIDADE}\n+++\n")
    con = core.open_db(tmp_path / "estado.db")
    phase(con, "pjc-1")
    assert run(projeto) == 0 and "merged" not in capsys.readouterr().out
    con.execute("UPDATE phases SET merged_sha='abc1234' WHERE id='pjc-1'")
    con.commit()
    con.close()
    assert run(projeto) == 0
    assert "already merged in bifrost" in capsys.readouterr().out


def test_without_db_does_not_create_db(projeto, tmp_path):
    doc(projeto, f"+++\n{UNIDADE}\n+++\n")
    run(projeto)
    assert not (tmp_path / "estado.db").exists()


def test_unknown_key_in_docs_is_error_with_file(projeto, capsys):
    (projeto / ".bifrost").mkdir()
    (projeto / ".bifrost/config.toml").write_text('[docs]\nfoo = "x"\n')
    assert run(projeto) == 1
    err = capsys.readouterr().err
    assert "docs.foo" in err and "config.toml" in err


def test_does_not_write_anything_in_repo(projeto):
    doc(projeto, f"+++\n{UNIDADE}\n+++\n\n`abcdef1` [x](y.md)\n")
    before = {p: p.read_bytes() for p in projeto.rglob("*") if p.is_file()}
    run(projeto, "--strict", "--json")
    assert {p: p.read_bytes() for p in projeto.rglob("*") if p.is_file()} == before


def test_specs_check_keeps_working(projeto, capsys):
    doc(projeto, '+++\nid = "t-a"\ntitulo = "A"\n+++\n')
    assert (
        cli.main(["--repo", str(projeto), "specs", "check", str(projeto / "docs/plans/unidades")])
        == 0
    )
    assert capsys.readouterr().out.strip() == "1 specs, 0 errors, 0 warnings"
