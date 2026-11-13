"""`bifrost docs check`: validation of plans, units, specs, decisions and runbooks by `kind`."""

from pathlib import Path

import pytest

from bifrost import docscheck
from bifrost.errors import BifrostError

PLANO = (
    'id = "pjc"\ntitle = "Plano"\nkind = "plan"\nstatus = "active"\nowner = "dono"\n'
    "updated_at = 2026-11-04"
)


def escrever(repo: Path, rel: str, meta: str | None, body: str = "Texto.\n") -> Path:
    file_path = repo / rel
    file_path.parent.mkdir(parents=True, exist_ok=True)
    cabeca = "" if meta is None else f"+++\n{meta.strip()}\n+++\n\n"
    file_path.write_text(cabeca + body)
    return file_path


def plan(repo: Path, meta: str = PLANO, name: str = "pjc.md", body: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/plans/{name}", meta, body)


def unidade(repo: Path, name: str, meta: str, body: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/plans/unidades/ut-{name}.md", meta, body)


def spec(repo: Path, name: str, meta: str, body: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/specs/pjc/SPEC-{name}.md", meta, body)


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


def test_conjunto_limpo_conta_os_documentos_por_kind(repo):
    plan(repo)
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "b", u("pjc-2", status="active").replace('kind = "unit"', 'kind = "spec"'))
    escrever(
        repo,
        "docs/decisions/d.md",
        'id = "adr-1"\ntitle = "D"\nkind = "decision"\nstatus = "accepted"',
    )
    escrever(repo, "docs/runbooks/r.md", 'id = "rb-1"\ntitle = "R"\nkind = "runbook"')
    rel = verify(repo)
    assert rel.findings == ()
    assert rel.documents == {"plan": 1, "unit": 1, "spec": 1, "decision": 1, "runbook": 1}
    assert rel.code(strict=True) == 0


def test_repo_sem_documentos(repo):
    rel = verify(repo)
    assert rel.documents == {} and rel.findings == ()


# --- front matter ------------------------------------------------------------------------


def test_front_matter_sem_fechamento_e_erro(repo):
    (repo / "docs/plans").mkdir(parents=True)
    (repo / "docs/plans/p.md").write_text('+++\nid = "x"\n')
    a = um(verify(repo), "front-matter", "error")
    assert a.path == "docs/plans/p.md" and "no closing" in a.message


def test_front_matter_toml_invalido_e_erro(repo):
    escrever(repo, "docs/plans/p.md", 'id = "x')
    assert "invalid TOML" in um(verify(repo), "front-matter", "error").message


def test_sem_front_matter_e_aviso_nao_erro(repo):
    escrever(repo, "docs/plans/p.md", None)
    rel = verify(repo)
    a = um(rel, "front-matter", "warning")
    assert a.path == "docs/plans/p.md" and rel.errors == 0
    assert rel.documents == {"plan": 1}


# --- id ----------------------------------------------------------------------------------


def test_id_ausente_e_erro(repo):
    plan(repo, 'title = "x"\nkind = "plan"')
    a = um(verify(repo), "id", "error")
    assert a.field_name == "id" and "missing" in a.message


def test_id_repetido_no_mesmo_kind_e_erro(repo):
    plan(repo, name="a.md")
    plan(repo, name="b.md")
    a = um(verify(repo), "id", "error")
    assert a.path == "docs/plans/b.md" and "also in docs/plans/a.md" in a.message


def test_id_repetido_entre_kinds_diferentes_e_erro(repo):
    plan(repo)
    escrever(repo, "docs/decisions/d.md", 'id = "pjc"\nkind = "decision"')
    a = um(verify(repo), "id", "error")  # the later path in sorted order is the repeat
    assert a.path == "docs/plans/pjc.md" and "docs/decisions/d.md" in a.message


def test_id_diferentes_nao_sao_duplicados(repo):
    plan(repo, name="a.md")
    plan(repo, PLANO.replace('"pjc"', '"ocr"'), name="b.md")
    assert findings(verify(repo), "id") == []


# --- kind --------------------------------------------------------------------------------


def test_kind_fora_do_enum_e_erro(repo):
    plan(repo, PLANO.replace('kind = "plan"', 'kind = "plano"'))
    a = um(verify(repo), "kind", "error")
    assert a.field_name == "kind" and "plano" in a.message


@pytest.mark.parametrize("kind", ["plan", "unit", "spec", "decision", "runbook", "session"])
def test_kinds_validos(repo, kind):
    escrever(repo, "docs/plans/p.md", f'id = "x"\nkind = "{kind}"')
    assert findings(verify(repo), "kind") == []


def test_kind_ausente_e_inferido_pelo_caminho_e_so_avisa_no_estrito(repo):
    plan(repo, PLANO.replace('kind = "plan"\n', ""))
    unidade(repo, "a", u("pjc-1").replace('kind = "unit"\n', ""))
    rel = verify(repo)
    assert rel.documents == {"plan": 1, "unit": 1} and findings(rel, "kind") == []
    strict = verify(repo, strict=True)
    assert len(findings(strict, "kind", "warning")) == 2
    assert strict.code(strict=True) == 1


def test_kind_declarado_vale_mais_que_o_caminho(repo):
    escrever(repo, "docs/plans/x.md", 'id = "x"\nkind = "runbook"')
    assert verify(repo).documents == {"runbook": 1}


# --- status ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["draft", "active", "done", "abandoned", "archived"])
def test_status_validos_de_plan_unit_e_spec(repo, status):
    plan(repo, PLANO.replace('"active"', f'"{status}"'))
    assert findings(verify(repo), "status") == []


def test_status_de_plan_fora_do_enum_e_erro(repo):
    plan(repo, PLANO.replace('"active"', '"accepted"'))
    assert um(verify(repo), "status", "error").field_name == "status"


@pytest.mark.parametrize("status", ["proposed", "accepted", "superseded", "rejected"])
def test_status_validos_de_decision(repo, status):
    escrever(repo, "docs/decisions/d.md", f'id = "d"\nkind = "decision"\nstatus = "{status}"')
    assert findings(verify(repo), "status") == []


def test_status_de_decision_fora_do_enum_e_erro(repo):
    escrever(repo, "docs/decisions/d.md", 'id = "d"\nkind = "decision"\nstatus = "draft"')
    assert um(verify(repo), "status", "error")


@pytest.mark.parametrize("kind", ["runbook", "session"])
def test_runbook_e_session_nao_tem_status(repo, kind):
    escrever(repo, "docs/runbooks/r.md", f'id = "r"\nkind = "{kind}"\nstatus = "active"')
    assert "has no status" in um(verify(repo), "status", "error").message


@pytest.mark.parametrize("kind", ["plan", "unit", "spec"])
def test_status_ausente_em_plan_unit_spec_avisa(repo, kind):
    escrever(
        repo,
        "docs/x/a.md",
        f'id = "a"\ntitle = "t"\nkind = "{kind}"\nowner = "o"\nupdated_at = 2026-01-01',
    )
    assert um(verify(repo, paths=[repo / "docs/x/a.md"]), "status", "warning")


@pytest.mark.parametrize("kind", ["decision", "runbook", "session"])
def test_status_ausente_nos_outros_kinds_nao_avisa(repo, kind):
    escrever(repo, "docs/x/a.md", f'id = "a"\nkind = "{kind}"')
    assert findings(verify(repo, paths=[repo / "docs/x/a.md"]), "status") == []


# --- owner and updated_at of the plan ------------------------------------------------------


def test_plan_sem_owner_e_sem_updated_at_avisa_cada_um(repo):
    plan(repo, 'id = "pjc"\nkind = "plan"\nstatus = "active"')
    rel = verify(repo)
    assert {a.field_name for a in findings(rel, "missing-field", "warning")} == {
        "owner",
        "updated_at",
    }


def test_owner_e_updated_at_so_sao_cobrados_no_plan(repo):
    unidade(repo, "a", u("pjc-1"))
    assert findings(verify(repo), "missing-field") == []


# --- dates -------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ['"2026-11-04"', "2026-11-04", '"2024-02-29"'])
def test_datas_validas(repo, value):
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
def test_datas_invalidas_sao_erro(repo, value):
    plan(repo, PLANO + f"\ncreated_at = {value}")
    a = um(verify(repo), "date", "error")
    assert a.field_name == "created_at"


# --- types and unknown fields --------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    ["title = 3", 'depends_on = "x"', 'touches = ["a", 1]', 'priority = "alta"', "priority = true",
     "owner = 3", "critica = 1", "area = 2", 'lane = ["a"]'],
)  # fmt: skip
def test_tipo_errado_e_erro(repo, line):
    key = line.split(" ")[0]
    base = [ln for ln in u("pjc-1").splitlines() if not ln.startswith(f"{key} ")]
    unidade(repo, "a", "\n".join([*base, line]))
    assert um(verify(repo), "type", "error").field_name == key


def test_campo_desconhecido_e_erro_em_unit_e_aviso_nos_outros(repo):
    unidade(repo, "a", u("pjc-1") + "\nfoo = 1")
    plan(repo, PLANO + "\nbar = 1")
    rel = verify(repo)
    assert um(rel, "unknown-field", "error").path.endswith("ut-a.md")
    assert um(rel, "unknown-field", "warning").path.endswith("pjc.md")


def test_unit_sem_title_e_erro(repo):
    unidade(repo, "a", 'id = "pjc-1"\nkind = "unit"\nstatus = "draft"')
    assert um(verify(repo), "missing-field", "error").field_name == "title"


def test_area_fora_do_formato_avisa(repo):
    unidade(repo, "a", u("pjc-1") + '\narea = "PJC Calc"')
    assert um(verify(repo), "area", "warning")
    unidade(repo, "a", u("pjc-1") + '\narea = "pjc-calc"')
    assert findings(verify(repo), "area") == []


# --- aliases -------------------------------------------------------------------------------


def test_apelido_antigo_avisa_depreciacao(repo):
    unidade(repo, "a", 'id = "pjc-1"\ntitulo = "T"\nkind = "unit"\nstatus = "draft"')
    a = um(verify(repo), "deprecated-alias", "warning")
    assert a.field_name == "titulo" and '"title"' in a.message


def test_campo_nas_duas_grafias_e_erro(repo):
    unidade(repo, "a", u("pjc-1") + '\ntitulo = "T"')
    a = um(verify(repo), "duplicate-field", "error")
    assert "duplicate field: title and titulo" in a.message


def test_erro_cita_a_grafia_escrita(repo):
    unidade(repo, "a", u("pjc-1") + '\ndepende_de = ["zzz"]')
    a = um(verify(repo), "reference", "error")
    assert a.field_name == "depende_de" and "depende_de" in a.message


# --- references and cycles ---------------------------------------------------------------


def test_depends_on_e_absorbs_inexistentes_sao_erro(repo):
    unidade(repo, "a", u("pjc-1", 'depends_on = ["pjc-9"]\nabsorbs = ["pjc-8"]'))
    assert {a.field_name for a in findings(verify(repo), "reference", "error")} == {
        "depends_on",
        "absorbs",
    }


def test_referencia_existente_e_ok(repo):
    unidade(repo, "a", u("pjc-1"))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert findings(verify(repo), "reference") == []


def test_plan_deve_apontar_para_um_plano_existente(repo):
    plan(repo)
    unidade(repo, "a", u("pjc-1", 'plan = "pjc"'))
    unidade(repo, "b", u("pjc-2", 'plan = "nao-existe"'))
    unidade(repo, "c", u("pjc-3", 'plan = "pjc-1"'))  # exists, but is a unit
    errors = findings(verify(repo), "reference", "error")
    assert sorted(Path(a.path).name for a in errors) == ["ut-b.md", "ut-c.md"]


def test_ciclo_de_dependencia_e_erro(repo):
    unidade(repo, "a", u("pjc-1", 'depends_on = ["pjc-2"]'))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert "pjc-1 -> pjc-2 -> pjc-1" in um(verify(repo), "cycle", "error").message


def test_dependencia_em_cadeia_sem_ciclo(repo):
    unidade(repo, "a", u("pjc-1"))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    unidade(repo, "c", u("pjc-3", 'depends_on = ["pjc-2", "pjc-1"]'))
    assert findings(verify(repo), "cycle") == []


# --- warnings: merged phase, unit and spec at once ------------------------------------------


@pytest.mark.parametrize(
    ("status", "avisa"),
    [("draft", True), ("active", True), ("done", False), ("abandoned", False), ("archived", False)],
)
def test_status_aberto_com_fase_mesclada_avisa(repo, status, avisa):
    unidade(repo, "a", u("pjc-1", status=status))
    rel = verify(repo, merged={"pjc-1"})
    assert bool(findings(rel, "merged", "warning")) is avisa


def test_fase_que_o_bifrost_nao_conhece_ou_nao_mesclou_nao_avisa(repo):
    unidade(repo, "a", u("pjc-1"))
    assert findings(verify(repo, merged={"pjc-2"}), "merged") == []
    assert findings(verify(repo), "merged") == []


def test_aviso_de_mesclada_cita_o_status_declarado(repo):
    unidade(repo, "a", u("pjc-1", status="active"))
    a = um(verify(repo, merged={"pjc-1"}), "merged", "warning")
    assert a.field_name == "status" and "active" in a.message


def test_unit_e_spec_com_o_mesmo_id_avisa_e_nao_e_erro(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    a = um(rel, "unit-and-spec", "warning")
    assert a.path.endswith("SPEC-a.md") and "ut-a.md" in a.message
    assert rel.errors == 0


def test_dois_specs_com_o_mesmo_id_continua_erro(repo):
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    assert um(verify(repo), "id", "error")


# --- warnings: cited paths -----------------------------------------------------------------


def test_caminho_citado_que_nao_existe_avisa(repo):
    unidade(repo, "a", u("pjc-1"), "Veja `backend/x.py` e `docs/y.md`.\n")
    rel = verify(repo)
    assert {a.message.split("'")[1] for a in findings(rel, "path", "warning")} == {
        "backend/x.py",
        "docs/y.md",
    }


def test_caminho_citado_que_existe_nao_avisa(repo):
    escrever(repo, "backend/x.py", "x = 1\n")
    unidade(repo, "a", u("pjc-1"), "Veja `backend/x.py`.\n")
    assert findings(verify(repo), "path") == []


def test_caminho_novo_listado_em_touches_nao_avisa(repo):
    unidade(repo, "a", u("pjc-1", 'touches = ["backend/novo.py", "frontend/**"]'),
            "Cria `backend/novo.py` e `frontend/a/b.tsx`.\n")  # fmt: skip
    assert findings(verify(repo), "path") == []


def test_touches_com_apelido_antigo_tambem_isenta(repo):
    unidade(repo, "a", u("pjc-1", 'toca = ["backend/novo.py"]'), "Cria `backend/novo.py`.\n")
    assert findings(verify(repo), "path") == []


def test_glob_e_raiz_desconhecida_sao_ignorados(repo):
    unidade(repo, "a", u("pjc-1"), "`backend/*.py` `backend/{a,b}.py` `outro/x.py` `src/x.py`\n")
    assert findings(verify(repo), "path") == []


def test_raizes_vem_da_configuracao(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost/config.toml").write_text('[docs]\npath_roots = ["src"]\n')
    unidade(repo, "a", u("pjc-1"), "`src/x.py` `backend/y.py`\n")
    assert [a.message.split("'")[1] for a in findings(verify(repo), "path")] == ["src/x.py"]


# --- warnings: anchors that age ------------------------------------------------------------


@pytest.mark.parametrize(("text", "avisa"), [
    ("`abcdef1`", True), ("`abcdef`", False), ("`" + "a" * 40 + "`", True),
    ("`" + "a" * 41 + "`", False),
    ("abcdef1 sem crase", False), ("`ABCDEF1`", False),
])  # fmt: skip
def test_sha_em_crase(repo, text, avisa):
    unidade(repo, "a", u("pjc-1"), f"Commit {text}.\n")
    assert bool(findings(verify(repo), "anchor-sha", "warning")) is avisa


@pytest.mark.parametrize(("text", "avisa"), [
    ("`a.py:123`", True), ("a.py:7", True), ("`x.tsx:1`", True), ("`a.py`", False),
    ("`a.py:abc`", False), ("`a.rs:3`", False),
])  # fmt: skip
def test_numero_de_linha(repo, text, avisa):
    unidade(repo, "a", u("pjc-1"), f"Veja {text}.\n")
    assert bool(findings(verify(repo), "anchor-line", "warning")) is avisa


# --- warnings: relative links --------------------------------------------------------------


def test_link_relativo_que_nao_existe_avisa(repo):
    plan(repo, body="[x](nao-existe.md)\n")
    a = um(verify(repo), "link", "warning")
    assert "nao-existe.md" in a.message


def test_link_relativo_que_existe_nao_avisa(repo):
    escrever(repo, "docs/plans/outro.md", None)
    escrever(repo, "docs/plans/unidades/_comum.md", None)
    plan(
        repo, body="[a](outro.md) [b](outro.md#secao) [c](unidades/) [d](unidades/_comum.md?x=1)\n"
    )
    assert findings(verify(repo), "link") == []


def test_links_externos_ancoras_e_blocos_de_codigo_sao_ignorados(repo):
    plan(
        repo,
        body=(
            "[a](https://x.y/z) [b](#secao) [c](mailto:a@b.c) [d](/abs/x.md)\n\n"
            "```\n[e](nao.md)\n```\n"
        ),
    )
    assert findings(verify(repo), "link") == []


def test_link_e_resolvido_a_partir_da_pasta_do_documento(repo):
    escrever(repo, "docs/plans/unidades/ok.md", None)
    unidade(repo, "a", u("pjc-1"), "[x](ok.md) [y](unidades/ok.md)\n")
    (a,) = findings(verify(repo), "link")
    assert "unidades/ok.md" in a.message


# --- strict, exit code, selection ---------------------------------------------------------


def test_codigo_de_saida(repo):
    unidade(repo, "a", u("pjc-1"), "Commit `abcdef1`.\n")
    rel = verify(repo)
    assert rel.warnings == 1 and rel.errors == 0
    assert rel.code(strict=False) == 0 and rel.code(strict=True) == 1
    unidade(repo, "b", u("pjc-2", 'depends_on = ["x"]'))
    assert verify(repo).code(strict=False) == 1


def test_caminhos_dados_limitam_o_relatorio_mas_a_referencia_vale_para_todos(repo):
    unidade(repo, "a", u("pjc-1"))
    b = unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]') + "\nfoo = 1")
    unidade(repo, "c", u("pjc-3", 'depends_on = ["zz"]'))
    rel = verify(repo, paths=[b])
    assert rel.documents == {"unit": 1}
    assert [a.rule for a in rel.findings] == ["unknown-field"]


def test_caminho_pode_ser_pasta(repo):
    unidade(repo, "a", u("pjc-1"))
    rel = verify(repo, paths=[repo / "docs/plans/unidades"])
    assert rel.documents == {"unit": 1}


def test_arquivo_fora_dos_globs_sem_kind_so_avisa_no_estrito(repo):
    file_path = escrever(repo, "notas/n.md", 'id = "n"')
    assert findings(verify(repo, paths=[file_path]), "kind") == []
    assert findings(verify(repo, paths=[file_path], strict=True), "kind", "warning")


def test_nao_escreve_nada(repo):
    unidade(repo, "a", u("pjc-1"), "`abcdef1` [x](y.md)\n")
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    verify(repo, strict=True)
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before


def test_ficha_substituida_por_spec_nao_tem_as_referencias_conferidas(repo):
    # as in `plan sync`: the spec replaces the ficha with the same id, so only the spec counts
    unidade(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]'))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    assert findings(rel, "reference") == [] and findings(rel, "unit-and-spec", "warning")


def test_spec_que_substitui_a_ficha_tem_as_referencias_conferidas(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]').replace('"unit"', '"spec"'))
    assert um(verify(repo), "reference", "error").path.endswith("SPEC-a.md")


def test_caminho_que_nao_existe_e_erro_claro(repo):
    with pytest.raises(BifrostError, match="does not exist"):
        verify(repo, paths=[repo / "nao-existe.md"])


def test_data_com_hora_do_toml_nao_e_data_valida(repo):
    plan(repo, PLANO + "\ncreated_at = 2026-11-04T10:00:00")
    assert um(verify(repo), "date", "error").field_name == "created_at"


def test_terceiro_documento_com_o_mesmo_id_da_dupla_unit_spec_e_erro(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verify(repo)
    assert um(rel, "id", "error").path.endswith("SPEC-b.md")
    assert len(findings(rel, "unit-and-spec", "warning")) == 1


def test_spec_sem_title_e_erro(repo):
    spec(repo, "a", 'id = "pjc-1"\nkind = "spec"\nstatus = "draft"')
    assert um(verify(repo), "missing-field", "error").field_name == "title"
