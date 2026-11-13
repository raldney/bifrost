"""`bifrost docs check`: validation of plans, units, specs, decisions and runbooks by `kind`."""

from pathlib import Path

import pytest

from bifrost import docscheck
from bifrost.erros import ErroBifrost

PLANO = (
    'id = "pjc"\ntitle = "Plano"\nkind = "plan"\nstatus = "active"\nowner = "dono"\n'
    "updated_at = 2026-11-04"
)


def escrever(repo: Path, rel: str, meta: str | None, corpo: str = "Texto.\n") -> Path:
    arq = repo / rel
    arq.parent.mkdir(parents=True, exist_ok=True)
    cabeca = "" if meta is None else f"+++\n{meta.strip()}\n+++\n\n"
    arq.write_text(cabeca + corpo)
    return arq


def plano(repo: Path, meta: str = PLANO, nome: str = "pjc.md", corpo: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/plans/{nome}", meta, corpo)


def unidade(repo: Path, nome: str, meta: str, corpo: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/plans/unidades/ut-{nome}.md", meta, corpo)


def spec(repo: Path, nome: str, meta: str, corpo: str = "Texto.\n") -> Path:
    return escrever(repo, f"docs/specs/pjc/SPEC-{nome}.md", meta, corpo)


def u(id_: str, extra: str = "", status: str = "draft") -> str:
    return f'id = "{id_}"\ntitle = "T {id_}"\nkind = "unit"\nstatus = "{status}"\n{extra}'


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "projeto"
    r.mkdir()
    return r


def achados(rel: docscheck.Relatorio, regra: str | None = None, nivel: str | None = None):
    return [
        a for a in rel.achados
        if (regra is None or a.regra == regra) and (nivel is None or a.nivel == nivel)
    ]  # fmt: skip


def um(rel: docscheck.Relatorio, regra: str, nivel: str):
    r = achados(rel, regra, nivel)
    assert len(r) == 1, rel.achados
    return r[0]


def verificar(repo: Path, **kw):
    return docscheck.verificar(repo, **kw)


# --- the happy path and the counts per kind -----------------------------------------------


def test_conjunto_limpo_conta_os_documentos_por_kind(repo):
    plano(repo)
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "b", u("pjc-2", status="active").replace('kind = "unit"', 'kind = "spec"'))
    escrever(
        repo,
        "docs/decisions/d.md",
        'id = "adr-1"\ntitle = "D"\nkind = "decision"\nstatus = "accepted"',
    )
    escrever(repo, "docs/runbooks/r.md", 'id = "rb-1"\ntitle = "R"\nkind = "runbook"')
    rel = verificar(repo)
    assert rel.achados == ()
    assert rel.documentos == {"plan": 1, "unit": 1, "spec": 1, "decision": 1, "runbook": 1}
    assert rel.codigo(estrito=True) == 0


def test_repo_sem_documentos(repo):
    rel = verificar(repo)
    assert rel.documentos == {} and rel.achados == ()


# --- front matter ------------------------------------------------------------------------


def test_front_matter_sem_fechamento_e_erro(repo):
    (repo / "docs/plans").mkdir(parents=True)
    (repo / "docs/plans/p.md").write_text('+++\nid = "x"\n')
    a = um(verificar(repo), "front-matter", "erro")
    assert a.caminho == "docs/plans/p.md" and "no closing" in a.mensagem


def test_front_matter_toml_invalido_e_erro(repo):
    escrever(repo, "docs/plans/p.md", 'id = "x')
    assert "invalid TOML" in um(verificar(repo), "front-matter", "erro").mensagem


def test_sem_front_matter_e_aviso_nao_erro(repo):
    escrever(repo, "docs/plans/p.md", None)
    rel = verificar(repo)
    a = um(rel, "front-matter", "aviso")
    assert a.caminho == "docs/plans/p.md" and rel.erros == 0
    assert rel.documentos == {"plan": 1}


# --- id ----------------------------------------------------------------------------------


def test_id_ausente_e_erro(repo):
    plano(repo, 'title = "x"\nkind = "plan"')
    a = um(verificar(repo), "id", "erro")
    assert a.campo == "id" and "missing" in a.mensagem


def test_id_repetido_no_mesmo_kind_e_erro(repo):
    plano(repo, nome="a.md")
    plano(repo, nome="b.md")
    a = um(verificar(repo), "id", "erro")
    assert a.caminho == "docs/plans/b.md" and "also in docs/plans/a.md" in a.mensagem


def test_id_repetido_entre_kinds_diferentes_e_erro(repo):
    plano(repo)
    escrever(repo, "docs/decisions/d.md", 'id = "pjc"\nkind = "decision"')
    a = um(verificar(repo), "id", "erro")  # the later path in sorted order is the repeat
    assert a.caminho == "docs/plans/pjc.md" and "docs/decisions/d.md" in a.mensagem


def test_id_diferentes_nao_sao_duplicados(repo):
    plano(repo, nome="a.md")
    plano(repo, PLANO.replace('"pjc"', '"ocr"'), nome="b.md")
    assert achados(verificar(repo), "id") == []


# --- kind --------------------------------------------------------------------------------


def test_kind_fora_do_enum_e_erro(repo):
    plano(repo, PLANO.replace('kind = "plan"', 'kind = "plano"'))
    a = um(verificar(repo), "kind", "erro")
    assert a.campo == "kind" and "plano" in a.mensagem


@pytest.mark.parametrize("kind", ["plan", "unit", "spec", "decision", "runbook", "session"])
def test_kinds_validos(repo, kind):
    escrever(repo, "docs/plans/p.md", f'id = "x"\nkind = "{kind}"')
    assert achados(verificar(repo), "kind") == []


def test_kind_ausente_e_inferido_pelo_caminho_e_so_avisa_no_estrito(repo):
    plano(repo, PLANO.replace('kind = "plan"\n', ""))
    unidade(repo, "a", u("pjc-1").replace('kind = "unit"\n', ""))
    rel = verificar(repo)
    assert rel.documentos == {"plan": 1, "unit": 1} and achados(rel, "kind") == []
    estrito = verificar(repo, estrito=True)
    assert len(achados(estrito, "kind", "aviso")) == 2
    assert estrito.codigo(estrito=True) == 1


def test_kind_declarado_vale_mais_que_o_caminho(repo):
    escrever(repo, "docs/plans/x.md", 'id = "x"\nkind = "runbook"')
    assert verificar(repo).documentos == {"runbook": 1}


# --- status ------------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["draft", "active", "done", "abandoned", "archived"])
def test_status_validos_de_plan_unit_e_spec(repo, status):
    plano(repo, PLANO.replace('"active"', f'"{status}"'))
    assert achados(verificar(repo), "status") == []


def test_status_de_plan_fora_do_enum_e_erro(repo):
    plano(repo, PLANO.replace('"active"', '"accepted"'))
    assert um(verificar(repo), "status", "erro").campo == "status"


@pytest.mark.parametrize("status", ["proposed", "accepted", "superseded", "rejected"])
def test_status_validos_de_decision(repo, status):
    escrever(repo, "docs/decisions/d.md", f'id = "d"\nkind = "decision"\nstatus = "{status}"')
    assert achados(verificar(repo), "status") == []


def test_status_de_decision_fora_do_enum_e_erro(repo):
    escrever(repo, "docs/decisions/d.md", 'id = "d"\nkind = "decision"\nstatus = "draft"')
    assert um(verificar(repo), "status", "erro")


@pytest.mark.parametrize("kind", ["runbook", "session"])
def test_runbook_e_session_nao_tem_status(repo, kind):
    escrever(repo, "docs/runbooks/r.md", f'id = "r"\nkind = "{kind}"\nstatus = "active"')
    assert "has no status" in um(verificar(repo), "status", "erro").mensagem


@pytest.mark.parametrize("kind", ["plan", "unit", "spec"])
def test_status_ausente_em_plan_unit_spec_avisa(repo, kind):
    escrever(
        repo,
        "docs/x/a.md",
        f'id = "a"\ntitle = "t"\nkind = "{kind}"\nowner = "o"\nupdated_at = 2026-01-01',
    )
    assert um(verificar(repo, caminhos=[repo / "docs/x/a.md"]), "status", "aviso")


@pytest.mark.parametrize("kind", ["decision", "runbook", "session"])
def test_status_ausente_nos_outros_kinds_nao_avisa(repo, kind):
    escrever(repo, "docs/x/a.md", f'id = "a"\nkind = "{kind}"')
    assert achados(verificar(repo, caminhos=[repo / "docs/x/a.md"]), "status") == []


# --- owner and updated_at of the plan ------------------------------------------------------


def test_plan_sem_owner_e_sem_updated_at_avisa_cada_um(repo):
    plano(repo, 'id = "pjc"\nkind = "plan"\nstatus = "active"')
    rel = verificar(repo)
    assert {a.campo for a in achados(rel, "missing-field", "aviso")} == {"owner", "updated_at"}


def test_owner_e_updated_at_so_sao_cobrados_no_plan(repo):
    unidade(repo, "a", u("pjc-1"))
    assert achados(verificar(repo), "missing-field") == []


# --- dates -------------------------------------------------------------------------------


@pytest.mark.parametrize("valor", ['"2026-11-04"', "2026-11-04", '"2024-02-29"'])
def test_datas_validas(repo, valor):
    plano(repo, PLANO + f"\ncreated_at = {valor}")
    assert achados(verificar(repo), "date") == []


@pytest.mark.parametrize(
    "valor",
    [
        '"04/11/2026"',
        '"2026-13-40"',
        '"2026-1-4"',
        '"2023-02-29"',
        "20261104",
        '"2026-11-04T10:00"',
    ],
)
def test_datas_invalidas_sao_erro(repo, valor):
    plano(repo, PLANO + f"\ncreated_at = {valor}")
    a = um(verificar(repo), "date", "erro")
    assert a.campo == "created_at"


# --- types and unknown fields --------------------------------------------------------------


@pytest.mark.parametrize(
    "linha",
    ["title = 3", 'depends_on = "x"', 'touches = ["a", 1]', 'priority = "alta"', "priority = true",
     "owner = 3", "critica = 1", "area = 2", 'lane = ["a"]'],
)  # fmt: skip
def test_tipo_errado_e_erro(repo, linha):
    chave = linha.split(" ")[0]
    base = [ln for ln in u("pjc-1").splitlines() if not ln.startswith(f"{chave} ")]
    unidade(repo, "a", "\n".join([*base, linha]))
    assert um(verificar(repo), "type", "erro").campo == chave


def test_campo_desconhecido_e_erro_em_unit_e_aviso_nos_outros(repo):
    unidade(repo, "a", u("pjc-1") + "\nfoo = 1")
    plano(repo, PLANO + "\nbar = 1")
    rel = verificar(repo)
    assert um(rel, "unknown-field", "erro").caminho.endswith("ut-a.md")
    assert um(rel, "unknown-field", "aviso").caminho.endswith("pjc.md")


def test_unit_sem_title_e_erro(repo):
    unidade(repo, "a", 'id = "pjc-1"\nkind = "unit"\nstatus = "draft"')
    assert um(verificar(repo), "missing-field", "erro").campo == "title"


def test_area_fora_do_formato_avisa(repo):
    unidade(repo, "a", u("pjc-1") + '\narea = "PJC Calc"')
    assert um(verificar(repo), "area", "aviso")
    unidade(repo, "a", u("pjc-1") + '\narea = "pjc-calc"')
    assert achados(verificar(repo), "area") == []


# --- aliases -------------------------------------------------------------------------------


def test_apelido_antigo_avisa_depreciacao(repo):
    unidade(repo, "a", 'id = "pjc-1"\ntitulo = "T"\nkind = "unit"\nstatus = "draft"')
    a = um(verificar(repo), "deprecated-alias", "aviso")
    assert a.campo == "titulo" and '"title"' in a.mensagem


def test_campo_nas_duas_grafias_e_erro(repo):
    unidade(repo, "a", u("pjc-1") + '\ntitulo = "T"')
    a = um(verificar(repo), "duplicate-field", "erro")
    assert "duplicate field: title and titulo" in a.mensagem


def test_erro_cita_a_grafia_escrita(repo):
    unidade(repo, "a", u("pjc-1") + '\ndepende_de = ["zzz"]')
    a = um(verificar(repo), "reference", "erro")
    assert a.campo == "depende_de" and "depende_de" in a.mensagem


# --- references and cycles ---------------------------------------------------------------


def test_depends_on_e_absorbs_inexistentes_sao_erro(repo):
    unidade(repo, "a", u("pjc-1", 'depends_on = ["pjc-9"]\nabsorbs = ["pjc-8"]'))
    assert {a.campo for a in achados(verificar(repo), "reference", "erro")} == {
        "depends_on",
        "absorbs",
    }


def test_referencia_existente_e_ok(repo):
    unidade(repo, "a", u("pjc-1"))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert achados(verificar(repo), "reference") == []


def test_plan_deve_apontar_para_um_plano_existente(repo):
    plano(repo)
    unidade(repo, "a", u("pjc-1", 'plan = "pjc"'))
    unidade(repo, "b", u("pjc-2", 'plan = "nao-existe"'))
    unidade(repo, "c", u("pjc-3", 'plan = "pjc-1"'))  # exists, but is a unit
    erros = achados(verificar(repo), "reference", "erro")
    assert sorted(Path(a.caminho).name for a in erros) == ["ut-b.md", "ut-c.md"]


def test_ciclo_de_dependencia_e_erro(repo):
    unidade(repo, "a", u("pjc-1", 'depends_on = ["pjc-2"]'))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    assert "pjc-1 -> pjc-2 -> pjc-1" in um(verificar(repo), "cycle", "erro").mensagem


def test_dependencia_em_cadeia_sem_ciclo(repo):
    unidade(repo, "a", u("pjc-1"))
    unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]'))
    unidade(repo, "c", u("pjc-3", 'depends_on = ["pjc-2", "pjc-1"]'))
    assert achados(verificar(repo), "cycle") == []


# --- warnings: merged phase, unit and spec at once ------------------------------------------


@pytest.mark.parametrize(
    ("status", "avisa"),
    [("draft", True), ("active", True), ("done", False), ("abandoned", False), ("archived", False)],
)
def test_status_aberto_com_fase_mesclada_avisa(repo, status, avisa):
    unidade(repo, "a", u("pjc-1", status=status))
    rel = verificar(repo, mescladas={"pjc-1"})
    assert bool(achados(rel, "merged", "aviso")) is avisa


def test_fase_que_o_bifrost_nao_conhece_ou_nao_mesclou_nao_avisa(repo):
    unidade(repo, "a", u("pjc-1"))
    assert achados(verificar(repo, mescladas={"pjc-2"}), "merged") == []
    assert achados(verificar(repo), "merged") == []


def test_aviso_de_mesclada_cita_o_status_declarado(repo):
    unidade(repo, "a", u("pjc-1", status="active"))
    a = um(verificar(repo, mescladas={"pjc-1"}), "merged", "aviso")
    assert a.campo == "status" and "active" in a.mensagem


def test_unit_e_spec_com_o_mesmo_id_avisa_e_nao_e_erro(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verificar(repo)
    a = um(rel, "unit-and-spec", "aviso")
    assert a.caminho.endswith("SPEC-a.md") and "ut-a.md" in a.mensagem
    assert rel.erros == 0


def test_dois_specs_com_o_mesmo_id_continua_erro(repo):
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    assert um(verificar(repo), "id", "erro")


# --- warnings: cited paths -----------------------------------------------------------------


def test_caminho_citado_que_nao_existe_avisa(repo):
    unidade(repo, "a", u("pjc-1"), "Veja `backend/x.py` e `docs/y.md`.\n")
    rel = verificar(repo)
    assert {a.mensagem.split("'")[1] for a in achados(rel, "path", "aviso")} == {
        "backend/x.py",
        "docs/y.md",
    }


def test_caminho_citado_que_existe_nao_avisa(repo):
    escrever(repo, "backend/x.py", "x = 1\n")
    unidade(repo, "a", u("pjc-1"), "Veja `backend/x.py`.\n")
    assert achados(verificar(repo), "path") == []


def test_caminho_novo_listado_em_touches_nao_avisa(repo):
    unidade(repo, "a", u("pjc-1", 'touches = ["backend/novo.py", "frontend/**"]'),
            "Cria `backend/novo.py` e `frontend/a/b.tsx`.\n")  # fmt: skip
    assert achados(verificar(repo), "path") == []


def test_touches_com_apelido_antigo_tambem_isenta(repo):
    unidade(repo, "a", u("pjc-1", 'toca = ["backend/novo.py"]'), "Cria `backend/novo.py`.\n")
    assert achados(verificar(repo), "path") == []


def test_glob_e_raiz_desconhecida_sao_ignorados(repo):
    unidade(repo, "a", u("pjc-1"), "`backend/*.py` `backend/{a,b}.py` `outro/x.py` `src/x.py`\n")
    assert achados(verificar(repo), "path") == []


def test_raizes_vem_da_configuracao(repo):
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost/config.toml").write_text('[docs]\npath_roots = ["src"]\n')
    unidade(repo, "a", u("pjc-1"), "`src/x.py` `backend/y.py`\n")
    assert [a.mensagem.split("'")[1] for a in achados(verificar(repo), "path")] == ["src/x.py"]


# --- warnings: anchors that age ------------------------------------------------------------


@pytest.mark.parametrize(("texto", "avisa"), [
    ("`abcdef1`", True), ("`abcdef`", False), ("`" + "a" * 40 + "`", True),
    ("`" + "a" * 41 + "`", False),
    ("abcdef1 sem crase", False), ("`ABCDEF1`", False),
])  # fmt: skip
def test_sha_em_crase(repo, texto, avisa):
    unidade(repo, "a", u("pjc-1"), f"Commit {texto}.\n")
    assert bool(achados(verificar(repo), "anchor-sha", "aviso")) is avisa


@pytest.mark.parametrize(("texto", "avisa"), [
    ("`a.py:123`", True), ("a.py:7", True), ("`x.tsx:1`", True), ("`a.py`", False),
    ("`a.py:abc`", False), ("`a.rs:3`", False),
])  # fmt: skip
def test_numero_de_linha(repo, texto, avisa):
    unidade(repo, "a", u("pjc-1"), f"Veja {texto}.\n")
    assert bool(achados(verificar(repo), "anchor-line", "aviso")) is avisa


# --- warnings: relative links --------------------------------------------------------------


def test_link_relativo_que_nao_existe_avisa(repo):
    plano(repo, corpo="[x](nao-existe.md)\n")
    a = um(verificar(repo), "link", "aviso")
    assert "nao-existe.md" in a.mensagem


def test_link_relativo_que_existe_nao_avisa(repo):
    escrever(repo, "docs/plans/outro.md", None)
    escrever(repo, "docs/plans/unidades/_comum.md", None)
    plano(
        repo, corpo="[a](outro.md) [b](outro.md#secao) [c](unidades/) [d](unidades/_comum.md?x=1)\n"
    )
    assert achados(verificar(repo), "link") == []


def test_links_externos_ancoras_e_blocos_de_codigo_sao_ignorados(repo):
    plano(
        repo,
        corpo=(
            "[a](https://x.y/z) [b](#secao) [c](mailto:a@b.c) [d](/abs/x.md)\n\n"
            "```\n[e](nao.md)\n```\n"
        ),
    )
    assert achados(verificar(repo), "link") == []


def test_link_e_resolvido_a_partir_da_pasta_do_documento(repo):
    escrever(repo, "docs/plans/unidades/ok.md", None)
    unidade(repo, "a", u("pjc-1"), "[x](ok.md) [y](unidades/ok.md)\n")
    (a,) = achados(verificar(repo), "link")
    assert "unidades/ok.md" in a.mensagem


# --- strict, exit code, selection ---------------------------------------------------------


def test_codigo_de_saida(repo):
    unidade(repo, "a", u("pjc-1"), "Commit `abcdef1`.\n")
    rel = verificar(repo)
    assert rel.avisos == 1 and rel.erros == 0
    assert rel.codigo(estrito=False) == 0 and rel.codigo(estrito=True) == 1
    unidade(repo, "b", u("pjc-2", 'depends_on = ["x"]'))
    assert verificar(repo).codigo(estrito=False) == 1


def test_caminhos_dados_limitam_o_relatorio_mas_a_referencia_vale_para_todos(repo):
    unidade(repo, "a", u("pjc-1"))
    b = unidade(repo, "b", u("pjc-2", 'depends_on = ["pjc-1"]') + "\nfoo = 1")
    unidade(repo, "c", u("pjc-3", 'depends_on = ["zz"]'))
    rel = verificar(repo, caminhos=[b])
    assert rel.documentos == {"unit": 1}
    assert [a.regra for a in rel.achados] == ["unknown-field"]


def test_caminho_pode_ser_pasta(repo):
    unidade(repo, "a", u("pjc-1"))
    rel = verificar(repo, caminhos=[repo / "docs/plans/unidades"])
    assert rel.documentos == {"unit": 1}


def test_arquivo_fora_dos_globs_sem_kind_so_avisa_no_estrito(repo):
    arq = escrever(repo, "notas/n.md", 'id = "n"')
    assert achados(verificar(repo, caminhos=[arq]), "kind") == []
    assert achados(verificar(repo, caminhos=[arq], estrito=True), "kind", "aviso")


def test_nao_escreve_nada(repo):
    unidade(repo, "a", u("pjc-1"), "`abcdef1` [x](y.md)\n")
    antes = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    verificar(repo, estrito=True)
    assert {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()} == antes


def test_ficha_substituida_por_spec_nao_tem_as_referencias_conferidas(repo):
    # as in `plan sync`: the spec replaces the ficha with the same id, so only the spec counts
    unidade(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]'))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verificar(repo)
    assert achados(rel, "reference") == [] and achados(rel, "unit-and-spec", "aviso")


def test_spec_que_substitui_a_ficha_tem_as_referencias_conferidas(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1", 'depends_on = ["fantasma"]').replace('"unit"', '"spec"'))
    assert um(verificar(repo), "reference", "erro").caminho.endswith("SPEC-a.md")


def test_caminho_que_nao_existe_e_erro_claro(repo):
    with pytest.raises(ErroBifrost, match="does not exist"):
        verificar(repo, caminhos=[repo / "nao-existe.md"])


def test_data_com_hora_do_toml_nao_e_data_valida(repo):
    plano(repo, PLANO + "\ncreated_at = 2026-11-04T10:00:00")
    assert um(verificar(repo), "date", "erro").campo == "created_at"


def test_terceiro_documento_com_o_mesmo_id_da_dupla_unit_spec_e_erro(repo):
    unidade(repo, "a", u("pjc-1"))
    spec(repo, "a", u("pjc-1").replace('"unit"', '"spec"'))
    spec(repo, "b", u("pjc-1").replace('"unit"', '"spec"'))
    rel = verificar(repo)
    assert um(rel, "id", "erro").caminho.endswith("SPEC-b.md")
    assert len(achados(rel, "unit-and-spec", "aviso")) == 1


def test_spec_sem_title_e_erro(repo):
    spec(repo, "a", 'id = "pjc-1"\nkind = "spec"\nstatus = "draft"')
    assert um(verificar(repo), "missing-field", "erro").campo == "title"
