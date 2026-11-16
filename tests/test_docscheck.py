"""`bifrost docs check`: validation of plans, units, specs, decisions and runbooks by `kind`."""

from pathlib import Path

import pytest

from bifrost import docscheck
from bifrost.errors import BifrostError

PLANO = (
    'id = "pjc"\ntitle = "Plano"\nkind = "plan"\nstatus = "active"\nowner = "dono"\n'
    "updated_at = 2026-11-04"
)


def write(repo: Path, rel: str, meta: str | None, body: str = "Texto.\n") -> Path:
    file_path = repo / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    head = "" if meta is None else f"+++\n{meta.strip()}\n+++\n\n"
    file_path.write_text(head + body)
    return file_path


def plan(repo: Path, meta: str = PLANO, name: str = "pjc.md", body: str = "Texto.\n") -> Path:
    return write(repo, f"docs/plans/{name}", meta, body)


def unit(repo: Path, name: str, meta: str, body: str = "Texto.\n") -> Path:
    return write(repo, f"docs/plans/unidades/ut-{name}.md", meta, body)


def spec(repo: Path, name: str, meta: str, body: str = "Texto.\n") -> Path:
    return write(repo, f"docs/specs/pjc/SPEC-{name}.md", meta, body)


def u(id_: str, extra: str = "", status: str = "draft") -> str:
    return f'id = "{id_}"\ntitle = "T {id_}"\nkind = "unit"\nstatus = "{status}"\n{extra}'


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "projeto"
    r.mkdir()
    return r


def findings(rel: docscheck.Report, rule: str | None = None, level: str | None = None):
    return [
        a for a in rel.findings
        if (rule is None or a.rule == rule) and (level is None or a.level == level)
    ]  # fmt: skip


def um(rel: docscheck.Report, rule: str, level: str):
    r = findings(rel, rule, level)
    assert len(r) == 1, rel.findings
    return r[0]


def verify(repo: Path, **kw):
    return docscheck.verify(repo, **kw)


# --- the happy path and the counts per kind -----------------------------------------------


def test_clean_set_counts_documents_by_kind(repo):
    plan(repo)
    unit(repo, "a", u("pjc-1"))
    spec(repo, "b", u("pjc-2", status="active").replace('kind = "unit"', 'kind = "spec"'))
    write(
        repo,
        "docs/decisions/d.md",
        'id = "adr-1"\ntitle = "D"\nkind = "decision"\nstatus = "accepted"',
    )
    write(repo, "docs/runbooks/r.md", 'id = "rb-1"\ntitle = "R"\nkind = "runbook"')
    rel = verify(repo)
    assert rel.findings == ()
    assert rel.documents == {"plan": 1, "unit": 1, "spec": 1, "decision": 1, "runbook": 1}
    assert rel.code(strict=True) == 0


def test_repo_without_documents(repo):
    rel = verify(repo)
    assert rel.documents == {} and rel.findings == ()


# --- front matter ------------------------------------------------------------------------


def test_front_matter_without_closing_is_error(repo):
    (repo / "docs/plans").mkdir(parents=True)
    (repo / "docs/plans/p.md").write_text('+++\nid = "x"\n')
    a = um(verify(repo), "front-matter", "error")
    assert a.path == "docs/plans/p.md" and "no closing" in a.message


def test_invalid_toml_front_matter_is_error(repo):
    write(repo, "docs/plans/p.md", 'id = "x')
    assert "invalid TOML" in um(verify(repo), "front-matter", "error").message


def test_missing_front_matter_is_warning_not_error(repo):
    write(repo, "docs/plans/p.md", None)
    rel = verify(repo)
    a = um(rel, "front-matter", "warning")
    assert a.path == "docs/plans/p.md" and rel.errors == 0
    assert rel.documents == {"plan": 1}


# --- id ----------------------------------------------------------------------------------


def test_missing_id_is_error(repo):
    plan(repo, 'title = "x"\nkind = "plan"')
    a = um(verify(repo), "id", "error")
    assert a.field_name == "id" and "missing" in a.message


def test_repeated_id_in_same_kind_is_error(repo):
    plan(repo, name="a.md")
    plan(repo, name="b.md")
    a = um(verify(repo), "id", "error")
    assert a.path == "docs/plans/b.md" and "also in docs/plans/a.md" in a.message


def test_repeated_id_across_kinds_is_error(repo):
    plan(repo)
    write(repo, "docs/decisions/d.md", 'id = "pjc"\nkind = "decision"')
    a = um(verify(repo), "id", "error")  # the later path in sorted order is the repeat
    assert a.path == "docs/plans/pjc.md" and "docs/decisions/d.md" in a.message


def test_different_ids_are_not_duplicates(repo):
    plan(repo, name="a.md")
    plan(repo, PLANO.replace('"pjc"', '"ocr"'), name="b.md")
    assert findings(verify(repo), "id") == []


# --- kind --------------------------------------------------------------------------------


def test_kind_outside_enum_is_error(repo):
    plan(repo, PLANO.replace('kind = "plan"', 'kind = "plano"'))
    a = um(verify(repo), "kind", "error")
    assert a.field_name == "kind" and "plano" in a.message


@pytest.mark.parametrize("kind", ["plan", "unit", "spec", "decision", "runbook", "session"])
def test_kinds_valid(repo, kind):
    write(repo, "docs/plans/p.md", f'id = "x"\nkind = "{kind}"')
    assert findings(verify(repo), "kind") == []


def test_missing_kind_inferred_from_path_warns_only_in_strict(repo):
    plan(repo, PLANO.replace('kind = "plan"\n', ""))
    unit(repo, "a", u("pjc-1").replace('kind = "unit"\n', ""))
    rel = verify(repo)
    assert rel.documents == {"plan": 1, "unit": 1} and findings(rel, "kind") == []
    strict = verify(repo, strict=True)
    assert len(findings(strict, "kind", "warning")) == 2
    assert strict.code(strict=True) == 1


def test_declared_kind_overrides_path(repo):
    write(repo, "docs/plans/x.md", 'id = "x"\nkind = "runbook"')
    assert verify(repo).documents == {"runbook": 1}


# --- status ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["draft", "active", "done", "abandoned", "archived"])
def test_valid_status_for_plan_unit_and_spec(repo, status):
    plan(repo, PLANO.replace('"active"', f'"{status}"'))
    assert findings(verify(repo), "status") == []


def test_plan_status_outside_enum_is_error(repo):
    plan(repo, PLANO.replace('"active"', '"accepted"'))
    assert um(verify(repo), "status", "error").field_name == "status"


@pytest.mark.parametrize("status", ["proposed", "accepted", "superseded", "rejected"])
def test_valid_status_for_decision(repo, status):
    write(repo, "docs/decisions/d.md", f'id = "d"\nkind = "decision"\nstatus = "{status}"')
    assert findings(verify(repo), "status") == []


def test_decision_status_outside_enum_is_error(repo):
    write(repo, "docs/decisions/d.md", 'id = "d"\nkind = "decision"\nstatus = "draft"')
    assert um(verify(repo), "status", "error")


@pytest.mark.parametrize("kind", ["runbook", "session"])
def test_runbook_and_session_have_no_status(repo, kind):
    write(repo, "docs/runbooks/r.md", f'id = "r"\nkind = "{kind}"\nstatus = "active"')
    assert "has no status" in um(verify(repo), "status", "error").message


@pytest.mark.parametrize("kind", ["plan", "unit", "spec"])
def test_missing_status_in_plan_unit_spec_warns(repo, kind):
    write(
        repo,
        "docs/x/a.md",
        f'id = "a"\ntitle = "t"\nkind = "{kind}"\nowner = "o"\nupdated_at = 2026-01-01',
    )
    assert um(verify(repo, paths=[repo / "docs/x/a.md"]), "status", "warning")


@pytest.mark.parametrize("kind", ["decision", "runbook", "session"])
def test_missing_status_in_other_kinds_does_not_warn(repo, kind):
    write(repo, "docs/x/a.md", f'id = "a"\nkind = "{kind}"')
    assert findings(verify(repo, paths=[repo / "docs/x/a.md"]), "status") == []


# --- owner and updated_at of the plan ------------------------------------------------------


def test_plan_without_owner_or_updated_at_warns_each(repo):
    plan(repo, 'id = "pjc"\nkind = "plan"\nstatus = "active"')
    rel = verify(repo)
    assert {a.field_name for a in findings(rel, "missing-field", "warning")} == {
        "owner",
        "updated_at",
    }


def test_owner_and_updated_at_are_only_required_in_plan(repo):
    unit(repo, "a", u("pjc-1"))
    assert findings(verify(repo), "missing-field") == []


# --- dates -------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ['"2026-11-04"', "2026-11-04", '"2024-02-29"'])
def test_dates_valid(repo, value):
    plan(repo, PLANO + f"\ncreated_at = {value}")
    assert findings(verify(repo), "date") == []


@pytest.mark.parametrize(
    "value",
    [
        '"04/11/2026"',
        '"2026-13-40"',
        '"2026-1-4"',
        '"2023-02-29"',
        "20261104",
        '"2026-11-04T10:00"',
    ],
)
def test_dates_invalid_are_error(repo, value):
    plan(repo, PLANO + f"\ncreated_at = {value}")
    a = um(verify(repo), "date", "error")
    assert a.field_name == "created_at"


# --- types and unknown fields --------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    ["title = 3", 'depends_on = "x"', 'touches = ["a", 1]', 'priority = "alta"', "priority = true",
     "owner = 3", "critica = 1", "area = 2", 'lane = ["a"]'],
)  # fmt: skip
def test_wrong_type_is_error(repo, line):
    key = line.split(" ")[0]
    base = [ln for ln in u("pjc-1").splitlines() if not ln.startswith(f"{key} ")]
    unit(repo, "a", "\n".join([*base, line]))
    assert um(verify(repo), "type", "error").field_name == key


def test_unknown_field_is_error_in_unit_and_warning_elsewhere(repo):
    unit(repo, "a", u("pjc-1") + "\nfoo = 1")
    plan(repo, PLANO + "\nbar = 1")
    rel = verify(repo)
    assert um(rel, "unknown-field", "error").path.endswith("ut-a.md")
    assert um(rel, "unknown-field", "warning").path.endswith("pjc.md")


def test_unit_without_title_is_error(repo):
    unit(repo, "a", 'id = "pjc-1"\nkind = "unit"\nstatus = "draft"')
    assert um(verify(repo), "missing-field", "error").field_name == "title"


def test_area_outside_format_warns(repo):
    unit(repo, "a", u("pjc-1") + '\narea = "PJC Calc"')
    assert um(verify(repo), "area", "warning")
    unit(repo, "a", u("pjc-1") + '\narea = "pjc-calc"')
    assert findings(verify(repo), "area") == []


# --- aliases -------------------------------------------------------------------------------


def test_old_alias_warns_deprecation(repo):
    unit(repo, "a", 'id = "pjc-1"\ntitulo = "T"\nkind = "unit"\nstatus = "draft"')
    a = um(verify(repo), "deprecated-alias", "warning")
    assert a.field_name == "titulo" and '"title"' in a.message


def test_field_in_two_spellings_is_error(repo):
    unit(repo, "a", u("pjc-1") + '\ntitulo = "T"')
    a = um(verify(repo), "duplicate-field", "error")
    assert "duplicate field: title and titulo" in a.message


def test_error_cites_spelling_written_by_user(repo):
    unit(repo, "a", u("pjc-1") + '\ndepende_de = ["zzz"]')
    a = um(verify(repo), "reference", "error")
    assert a.field_name == "depende_de" and "depende_de" in a.message


# --- references and cycles ---------------------------------------------------------------


def test_depends_on_and_absorbs_nonexistent_id_is_error(repo):
    unit(repo, "a", u("pjc-1", 'depends_on = ["pjc-9"]\nabsorbs = ["pjc-8"]'))
    assert {a.field_name for a in findings(verify(repo), "reference", "error")} == {
        "depends_on",
        "absorbs",
    }


def test_existing_reference_is_ok(repo):
    unit(repo, "a", u("pjc-1"))
    unit(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert findings(verify(repo), "reference") == []


def test_plan_reference_points_to_existing_plan(repo):
    plan(repo)
    unit(repo, "a", u("pjc-1", 'plan = "pjc"'))
    unit(repo, "b", u("pjc-2", 'plan = "nao-existe"'))
    unit(repo, "c", u("pjc-3", 'plan = "pjc-1"'))  # exists, but is a unit
    errors = findings(verify(repo), "reference", "error")
    assert sorted(Path(a.path).name for a in errors) == ["ut-b.md", "ut-c.md"]


def test_dependency_cycle_is_error(repo):
    unit(repo, "a", u("pjc-1", 'depends_on = ["pjc-2"]'))
    unit(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert "pjc-1 -> pjc-2 -> pjc-1" in um(verify(repo), "cycle", "error").message


def test_dependency_in_chain_without_cycle(repo):
    unit(repo, "a", u("pjc-1"))
    unit(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    unit(repo, "c", u("pjc-3", 'depends_on = ["pjc-2", "pjc-1"]'))
    assert findings(verify(repo), "cycle") == []


# --- warnings: merged phase, unit and spec at once ------------------------------------------


@pytest.mark.parametrize(
    ("status", "warns"),
    [("draft", True), ("active", True), ("done", False), ("abandoned", False), ("archived", False)],
)
def test_open_status_with_merged_phase_warns(repo, status, warns):
    unit(repo, "a", u("pjc-1", status=status))
    rel = verify(repo, merged={"pjc-1"})
    assert bool(findings(rel, "merged", "warning")) is warns


def test_phase_unknown_to_bifrost_or_not_merged_does_not_warn(repo):
    unit(repo, "a", u("pjc-1"))
    assert findings(verify(repo, merged={"pjc-2"}), "merged") == []
    assert findings(verify(repo), "merged") == []


def test_merged_warning_cites_declared_status(repo):
    unit(repo, "a", u("pjc-1", status="active"))
    a = um(verify(repo, merged={"pjc-1"}), "merged", "warning")
    assert a.field_name == "status" and "active" in a.message


def test_unit_and_spec_with_same_id_warns_but_is_not_error(repo):
    unit(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    a = um(rel, "unit-and-spec", "warning")
    assert a.path.endswith("SPEC-a.md") and "ut-a.md" in a.message
    assert rel.errors == 0


def test_two_specs_with_same_id_is_error(repo):
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    assert um(verify(repo), "id", "error")


# --- warnings: cited paths -----------------------------------------------------------------


def test_cited_missing_path_warns(repo):
    unit(repo, "a", u("pjc-1"), "Veja `backend/x.py` e `docs/y.md`.\n")
    rel = verify(repo)
    assert {a.message.split("'")[1] for a in findings(rel, "path", "warning")} == {
        "backend/x.py",
        "docs/y.md",
    }


def test_cited_existing_path_does_not_warn(repo):
    write(repo, "backend/x.py", "x = 1\n")
    unit(repo, "a", u("pjc-1"), "Veja `backend/x.py`.\n")
    assert findings(verify(repo), "path") == []


def test_new_path_listed_in_touches_does_not_warn(repo):
    unit(repo, "a", u("pjc-1", 'touches = ["backend/novo.py", "frontend/**"]'),
            "Cria `backend/novo.py` e `frontend/a/b.tsx`.\n")  # fmt: skip
    assert findings(verify(repo), "path") == []


def test_touches_with_old_alias_is_also_exempt(repo):
    unit(repo, "a", u("pjc-1", 'toca = ["backend/novo.py"]'), "Cria `backend/novo.py`.\n")
    assert findings(verify(repo), "path") == []


def test_unknown_glob_and_root_are_ignored(repo):
    unit(repo, "a", u("pjc-1"), "`backend/*.py` `backend/{a,b}.py` `outro/x.py` `src/x.py`\n")
    assert findings(verify(repo), "path") == []


def test_roots_come_from_configuration(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost/config.toml").write_text('[docs]\npath_roots = ["src"]\n')
    unit(repo, "a", u("pjc-1"), "`src/x.py` `backend/y.py`\n")
    assert [a.message.split("'")[1] for a in findings(verify(repo), "path")] == ["src/x.py"]


# --- warnings: anchors that age ------------------------------------------------------------


@pytest.mark.parametrize(("text", "warns"), [
    ("`abcdef1`", True), ("`abcdef`", False), ("`" + "a" * 40 + "`", True),
    ("`" + "a" * 41 + "`", False),
    ("abcdef1 sem crase", False), ("`ABCDEF1`", False),
])  # fmt: skip
def test_sha_in_backticks(repo, text, warns):
    unit(repo, "a", u("pjc-1"), f"Commit {text}.\n")
    assert bool(findings(verify(repo), "anchor-sha", "warning")) is warns


@pytest.mark.parametrize(("text", "warns"), [
    ("`a.py:123`", True), ("a.py:7", True), ("`x.tsx:1`", True), ("`a.py`", False),
    ("`a.py:abc`", False), ("`a.rs:3`", False),
])  # fmt: skip
def test_line_number_reference(repo, text, warns):
    unit(repo, "a", u("pjc-1"), f"Veja {text}.\n")
    assert bool(findings(verify(repo), "anchor-line", "warning")) is warns


# --- warnings: relative links --------------------------------------------------------------


def test_missing_relative_link_warns(repo):
    plan(repo, body="[x](nao-existe.md)\n")
    a = um(verify(repo), "link", "warning")
    assert "nao-existe.md" in a.message


def test_existing_relative_link_does_not_warn(repo):
    write(repo, "docs/plans/outro.md", None)
    write(repo, "docs/plans/unidades/_comum.md", None)
    plan(
        repo, body="[a](outro.md) [b](outro.md#secao) [c](unidades/) [d](unidades/_comum.md?x=1)\n"
    )
    assert findings(verify(repo), "link") == []


def test_external_links_anchors_and_code_blocks_are_ignored(repo):
    plan(
        repo,
        body=(
            "[a](https://x.y/z) [b](#secao) [c](mailto:a@b.c) [d](/abs/x.md)\n\n"
            "```\n[e](nao.md)\n```\n"
        ),
    )
    assert findings(verify(repo), "link") == []


def test_link_resolved_from_document_folder(repo):
    write(repo, "docs/plans/unidades/ok.md", None)
    unit(repo, "a", u("pjc-1"), "[x](ok.md) [y](unidades/ok.md)\n")
    (a,) = findings(verify(repo), "link")
    assert "unidades/ok.md" in a.message


# --- strict, exit code, selection ---------------------------------------------------------


def test_exit_code_and_output(repo):
    unit(repo, "a", u("pjc-1"), "Commit `abcdef1`.\n")
    rel = verify(repo)
    assert rel.warnings == 1 and rel.errors == 0
    assert rel.code(strict=False) == 0 and rel.code(strict=True) == 1
    unit(repo, "b", u("pjc-2", 'depends_on = ["x"]'))
    assert verify(repo).code(strict=False) == 1


def test_given_paths_limit_report_but_references_apply_to_all(repo):
    unit(repo, "a", u("pjc-1"))
    b = unit(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]') + "\nfoo = 1")
    unit(repo, "c", u("pjc-3", 'depends_on = ["zz"]'))
    rel = verify(repo, paths=[b])
    assert rel.documents == {"unit": 1}
    assert [a.rule for a in rel.findings] == ["unknown-field"]


def test_path_can_be_folder(repo):
    unit(repo, "a", u("pjc-1"))
    rel = verify(repo, paths=[repo / "docs/plans/unidades"])
    assert rel.documents == {"unit": 1}


def test_file_outside_globs_without_kind_warns_only_in_strict(repo):
    file_path = write(repo, "notas/n.md", 'id = "n"')
    assert findings(verify(repo, paths=[file_path]), "kind") == []
    assert findings(verify(repo, paths=[file_path], strict=True), "kind", "warning")


def test_does_not_write_anything(repo):
    unit(repo, "a", u("pjc-1"), "`abcdef1` [x](y.md)\n")
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    verify(repo, strict=True)
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before


def test_card_replaced_by_spec_has_no_references_checked(repo):
    # as in `plan sync`: the spec replaces the ficha with the same id, so only the spec counts
    unit(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]'))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    assert findings(rel, "reference") == [] and findings(rel, "unit-and-spec", "warning")


def test_spec_replacing_card_has_references_checked(repo):
    unit(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]').replace('"unit"', '"spec"'))
    assert um(verify(repo), "reference", "error").path.endswith("SPEC-a.md")


def test_missing_path_is_clear_error(repo):
    with pytest.raises(BifrostError, match="does not exist"):
        verify(repo, paths=[repo / "nao-existe.md"])


def test_toml_datetime_is_error_for_date_field(repo):
    plan(repo, PLANO + "\ncreated_at = 2026-11-04T10:00:00")
    assert um(verify(repo), "date", "error").field_name == "created_at"


def test_third_document_with_same_id_as_unit_spec_pair_is_error(repo):
    unit(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    assert um(rel, "id", "error").path.endswith("SPEC-b.md")
    assert len(findings(rel, "unit-and-spec", "warning")) == 1


def test_spec_without_title_is_error(repo):
    spec(repo, "a", 'id = "pjc-1"\nkind = "spec"\nstatus = "draft"')
    assert um(verify(repo), "missing-field", "error").field_name == "title"
