"""O plano como fonte da fila: fichas com front matter -> fases; estado -> tabela do plano."""

from dataclasses import replace
from pathlib import Path

import pytest

from bifrost import cli, core, plan
from bifrost.config import Config
from bifrost.core import BifrostError


def unit(dir_: Path, name: str, **meta) -> Path:
    body = "\n".join(f"{k} = {v}" for k, v in meta.items())
    file_path = dir_ / f"ut-{name}.md"
    file_path.write_text(f"+++\n{body}\n+++\n\n# Ficha da UT {name}\n\nTexto da ficha.\n")
    return file_path


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    d = tmp_path / "docs" / "plans" / "unidades"
    d.mkdir(parents=True)
    (d / "_comum.md").write_text("# Regras de execução\n")
    unit(d, "0-1", id='"pjc-0.1"', titulo='"Base"', raia='"A"', prioridade=1)
    unit(d, "1-4", id='"pjc-1.4"', titulo='"Pontos"', raia='"C"', depende_de='["pjc-0.1"]',
          toca='["backend/x.py", "backend/y/**"]')  # fmt: skip
    unit(d, "9", id='"pjc-9"', titulo='"Depois"', depende_de='["pjc-1.4"]', prioridade=3)
    return d


def test_le_a_ficha_com_todos_os_campos(docs):
    f = plan.read_unit(docs / "ut-1-4.md")
    assert f is not None
    assert (f.id, f.title, f.lane, f.depends_on, f.touches, f.phase) == (
        "pjc-1.4", "Pontos", "C", ("pjc-0.1",), ("backend/x.py", "backend/y/**"), "1.4",
    )  # fmt: skip
    assert f.priority == 2 and f.critical is False


def test_arquivo_sem_front_matter_nao_e_unidade(tmp_path):
    file_path = tmp_path / "ut-x.md"
    file_path.write_text("# só um texto\n")
    assert plan.read_unit(file_path) is None


@pytest.mark.parametrize(
    ("content", "msg"),
    [
        ('+++\nid = "a"\ntitulo = "b"\n', "without the closing"),
        ('+++\nid = "a\n+++\n', "invalid front matter"),
        ('+++\nid = "a"\ntitulo = "b"\nfoo = 1\n+++\n', "unknown field: foo"),
        ('+++\nid = "a"\n+++\n', "missing title"),
    ],
)
def test_front_matter_invalido_diz_o_que_esta_errado(tmp_path, content, msg):
    file_path = tmp_path / "ut-z.md"
    file_path.write_text(content)
    with pytest.raises(BifrostError, match=msg):
        plan.read_unit(file_path)


def test_id_repetido_e_recusado(docs):
    unit(docs, "dup", id='"pjc-1.4"', titulo='"Outra"')
    with pytest.raises(BifrostError, match=r"duplicate id: pjc-1\.4"):
        plan.read_units(docs)


def test_sincronizar_cria_a_fila_com_dependencias_escopo_e_instrucao(con, repo, docs):
    units = plan.read_units(docs)
    r = plan.synchronize(con, repo, units, base_branch="integ", plan="docs/plano.md")
    assert r["fases"] == 3 and sorted(r["novas"]) == ["pjc-0.1", "pjc-1.4", "pjc-9"]
    f = con.execute("SELECT * FROM phases WHERE id='pjc-1.4'").fetchone()
    assert f["lane"] == "C" and f["base_branch"] == "integ" and f["branch"] == "feat/pjc-1-4"
    assert f["touches"] == '["backend/x.py", "backend/y/**"]'
    assert (
        str(docs / "ut-1-4.md") in f["instructions"]
        and str(docs / "_comum.md") in f["instructions"]
    )
    assert core.blockers(con, "pjc-1.4") == ["pjc-0.1"]
    assert [x["fase"] for x in core.ready_work(con, "g1")["fila"]] == ["pjc-0.1"]


def test_sincronizar_e_idempotente_e_nao_toca_no_estado(con, repo, docs):
    units = plan.read_units(docs)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    core.start_phase(con, repo, "g1", "pjc-0.1", now=1_000_000.0, fetch=False)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    assert core.phase_status(con, "pjc-0.1", 1_000_000.0) == "IN_PROGRESS"


def test_editar_a_ficha_muda_a_fila(con, repo, docs):
    plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    unit(docs, "1-4", id='"pjc-1.4"', titulo='"Pontos v2"', raia='"D"', depende_de="[]")
    plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    f = con.execute("SELECT title, lane FROM phases WHERE id='pjc-1.4'").fetchone()
    assert (f["title"], f["lane"]) == ("Pontos v2", "D")
    assert core.blockers(con, "pjc-1.4") == []


def test_dependencia_fora_das_fichas_e_erro(con, repo, docs):
    unit(docs, "7", id='"pjc-7"', titulo='"X"', depende_de='["pjc-nao-existe"]')
    with pytest.raises(BifrostError, match=r"depends on 'pjc-nao-existe'"):
        plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")


def test_tabela_mostra_o_estado_de_cada_unidade(con, repo, docs):
    units = plan.read_units(docs)
    before = plan.table(con, units)
    assert before.count("? not synced") == 3
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    t = plan.table(con, units)
    lines = {
        ln.split("|")[2].strip(): ln.split("|")[1].strip()
        for ln in t.splitlines()
        if ln.startswith("| ") and "UT" not in ln
    }
    assert lines == {"0.1": "⏳ queued", "1.4": "🔒 waits for 0.1", "9": "🔒 waits for 1.4"}
    assert "docs/plans/unidades/ut-1-4.md" in t and str(docs.parent.parent.parent) not in t
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='pjc-0.1'")
    t2 = plan.table(con, units)
    assert "✅ merged" in t2 and "⏳ queued" in t2  # a 1.4 destravou
    assert t2.splitlines()[-1] == "_1 of 3 units merged._"


def test_tabela_distingue_andamento_review_e_correcao(con, repo, docs):
    units = plan.read_units(docs)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    core.start_phase(con, repo, "g1", "pjc-0.1", now=1_000_000.0, fetch=False)
    assert "🔄 in progress" in plan.table(con, units, 1_000_000.0)
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, created_at) VALUES ('pjc-0.1','g1','h','s','t','[]',1,1)"
    )
    assert "👀 in review" in plan.table(con, units, 1_000_000.0)
    con.execute("UPDATE reviews SET verdict='changes_requested', status='DONE', findings='[]'")
    assert "🔁 being fixed" in plan.table(con, units, 1_000_000.0)


def test_gravar_tabela_troca_so_o_que_esta_entre_os_marcadores(tmp_path):
    md = tmp_path / "plano.md"
    md.write_text(f"# Plano\n\nantes\n\n{plan.MARKER_START}\nvelho\n{plan.MARKER_END}\n\ndepois\n")
    assert plan.write_table(md, "NOVA TABELA") is True
    assert (
        md.read_text()
        == f"# Plano\n\nantes\n\n{plan.MARKER_START}\nNOVA TABELA\n{plan.MARKER_END}\n\ndepois\n"
    )
    assert plan.write_table(md, "NOVA TABELA") is False  # idempotente


def test_gravar_tabela_sem_marcadores_diz_o_que_falta(tmp_path):
    md = tmp_path / "plano.md"
    md.write_text("# Plano sem fila\n")
    with pytest.raises(BifrostError, match="are missing"):
        plan.write_table(md, "x")


def test_cli_plan_sync_de_ponta_a_ponta(repo, docs, tmp_path, capsys):
    md = tmp_path / "plano.md"
    md.write_text(f"# Plano\n{plan.MARKER_START}\n{plan.MARKER_END}\n")
    db = tmp_path / "s.db"
    base = ["--repo", str(repo), "--db", str(db)]
    assert (
        cli.main([*base, "plan", "sync", str(docs), "--plan", str(md), "--base-branch", "integ"])
        == 0
    )
    assert '"plano_atualizado": true' in capsys.readouterr().out
    text = md.read_text()
    assert "⏳ queued" in text and "🔒 waits for 0.1" in text
    assert cli.main([*base, "plan", "show", str(docs)]) == 0
    assert "| State | UT |" in capsys.readouterr().out
    assert (
        cli.main([*base, "plan", "sync", str(docs), "--plan", str(md), "--base-branch", "integ"])
        == 0
    )
    assert '"plano_atualizado": false' in capsys.readouterr().out  # nada mudou


def test_fichas_saem_em_ordem_natural_do_id(tmp_path):
    for name in ("3-10", "3-2", "3-1", "4-1r", "4-1w", "10"):
        unit(tmp_path, name, id=f'"pjc-{name.replace("-", ".")}"', titulo='"x"')
    ids = [f.id for f in plan.read_units(tmp_path)]
    assert ids == ["pjc-3.1", "pjc-3.2", "pjc-3.10", "pjc-4.1r", "pjc-4.1w", "pjc-10"]


def spec(dir_: Path, name: str, **meta) -> Path:
    body = "\n".join(f"{k} = {v}" for k, v in meta.items())
    file_path = dir_ / f"SPEC-{name}.md"
    file_path.write_text(f"+++\n{body}\n+++\n\n# SPEC {name}\n")
    return file_path


def test_spec_absorve_a_ficha_e_herda_as_dependencias(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(
        s, "1.4", id='"pjc-1.4"', titulo='"Pontos+9"', absorve='["pjc-9"]', depende_de='["pjc-0.1"]'
    )
    units = plan.read_units(docs, s)
    assert [f.id for f in units] == ["pjc-0.1", "pjc-1.4"]
    assert units[1].file.name == "SPEC-1.4.md" and units[1].absorbs == ("pjc-9",)


def test_dependencia_da_absorvida_vira_a_da_dona(docs, tmp_path):
    unit(docs, "10", id='"pjc-10"', titulo='"Fim"', depende_de='["pjc-9"]')
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"Pontos"', absorve='["pjc-9"]')
    end = next(f for f in plan.read_units(docs, s) if f.id == "pjc-10")
    assert end.depends_on == ("pjc-1.4",)


def test_absorcao_mutua_e_erro(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"A"', absorve='["pjc-9"]')
    spec(s, "9", id='"pjc-9"', titulo='"B"', absorve='["pjc-1.4"]')
    with pytest.raises(BifrostError, match="absorb each other"):
        plan.read_units(docs, s)


def test_tabela_mostra_as_absorvidas_na_dona(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"Pontos"', absorve='["pjc-9"]')
    con = core.open_db(tmp_path / "x.db")
    assert "1.4 (+9)" in plan.table(con, plan.read_units(docs, s))


def test_varias_pastas_de_specs_e_prefixos_diferentes(docs, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    spec(a, "1.4", id='"pjc-1.4"', titulo='"Pontos"')
    spec(b, "1.1", id='"ocr-1.1"', titulo='"OCR"', depende_de='["pjc-1.4"]')
    units = plan.read_units(docs, [a, b])
    assert {f.id for f in units} == {"pjc-0.1", "pjc-1.4", "pjc-9", "ocr-1.1"}
    con = core.open_db(tmp_path / "x.db")
    t = plan.table(con, units)
    assert "| 1.1 | OCR |" in t and "| 1.4 |" in t


def test_indice_lista_as_specs_de_todas_as_areas(tmp_path):
    root = tmp_path / "specs"
    for area, id_ in (("pjc", "pjc-1.4"), ("ocr", "ocr-1.1")):
        (root / area).mkdir(parents=True)
        spec(root / area, id_.split("-")[1], id=f'"{id_}"', titulo=f'"T {area}"')
        (root / area / f"SPEC-{id_.split('-')[1]}.md").write_text(
            f'+++\nid = "{id_}"\ntitulo = "T {area}"\n+++\n\n| **Estado** | aprovada |\n'
        )
    con = core.open_db(tmp_path / "x.db")
    t = plan.index(con, root)
    assert "| ocr | [SPEC-1.1](ocr/SPEC-1.1.md) | T ocr | aprovada |" in t
    assert "| pjc | [SPEC-1.4]" in t and "_2 specs._" in t


def test_podar_apaga_so_a_fase_que_saiu_do_plano_e_esta_livre(con, repo, docs):
    plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    core.upsert_phase(con, "pjc-velha", plan="pjc", phase="velha", slug="v", title="V",
                      instructions="i", base_branch="integ", blocked_by=["pjc-0.1"])  # fmt: skip
    core.upsert_phase(con, "outro-1", plan="outro", phase="1", slug="o", title="O",
                      instructions="i", base_branch="integ")  # fmt: skip
    assert plan.prune(con, plan.read_units(docs)) == ["pjc-velha"]
    ids = {r["id"] for r in con.execute("SELECT id FROM phases")}
    assert "pjc-velha" not in ids and "outro-1" in ids and "pjc-0.1" in ids
    assert not con.execute(
        "SELECT 1 FROM edges WHERE from_id='pjc-0.1' AND to_id='pjc-velha'"
    ).fetchone()


def test_podar_preserva_fase_reservada_e_mesclada(con, repo, docs):
    plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    for i in ("a", "b"):
        core.upsert_phase(con, f"pjc-{i}", plan="pjc", phase=i, slug=i, title=i,
                          instructions="i", base_branch="integ")  # fmt: skip
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='pjc-a'")
    core.start_phase(con, repo, "g1", "pjc-b", now=1_000_000.0, fetch=False)
    assert plan.prune(con, plan.read_units(docs), now=1_000_000.0) == []


def test_descobrir_specs_acha_as_pastas_de_area_ao_lado_do_plano(tmp_path):
    units = tmp_path / "docs" / "plans" / "unidades"
    units.mkdir(parents=True)
    (tmp_path / "docs" / "specs" / "pjc").mkdir(parents=True)
    (tmp_path / "docs" / "specs" / "pjc" / "SPEC-1.md").write_text("x")
    (tmp_path / "docs" / "specs" / "vazia").mkdir()
    assert plan.discover_specs(units) == [tmp_path / "docs" / "specs" / "pjc"]
    assert plan.discover_specs(tmp_path / "outro" / "a") == []


def test_sync_informa_novas_e_atualizadas(con, repo, docs):
    r1 = plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    assert sorted(r1["novas"]) == ["pjc-0.1", "pjc-1.4", "pjc-9"] and r1["atualizadas"] == []
    r2 = plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    assert r2["novas"] == [] and r2["atualizadas"] == []
    unit(docs, "9", id='"pjc-9"', titulo='"Depois, mudado"', depende_de='["pjc-1.4"]', prioridade=3)
    r3 = plan.synchronize(con, repo, plan.read_units(docs), base_branch="integ", plan="p.md")
    assert r3["atualizadas"] == ["pjc-9"]


def test_tabela_mostra_fase_aprovada_sem_quebrar(con, repo, docs):
    from tests.test_core import T0, entregar

    units = plan.read_units(docs)
    plan.synchronize(con, repo, units, base_branch="integ", plan="p.md")
    _, r = entregar(con, repo, "g1", "pjc-0.1", config=Config(touches_vazio="livre"))
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    assert "approved" in plan.table(con, units, T0)


# --- English canonical keys, old spellings as aliases ---------------------------------------

ANTIGAS = {
    "a": 'id = "p-a"\ntitulo = "A"\nraia = "R"\nprioridade = 1\ntoca = ["x.py"]',
    "b": 'id = "p-b"\ntitulo = "B"\nraia = "R"\ndepende_de = ["p-a"]\ntoca = ["y.py"]',
    "c": 'id = "p-c"\ntitulo = "C"\ndepende_de = ["p-a"]',
}
NOVAS = {
    "a": 'id = "p-a"\ntitle = "A"\nlane = "R"\npriority = 1\ntouches = ["x.py"]',
    "b": 'id = "p-b"\ntitle = "B"\nlane = "R"\ndepends_on = ["p-a"]\ntouches = ["y.py"]',
    "c": 'id = "p-c"\ntitle = "C"\ndepends_on = ["p-a"]',
}
SPEC_ANTIGA = 'id = "p-s"\ntitulo = "S"\nabsorve = ["p-c"]\ndepende_de = ["p-a"]'
SPEC_NOVA = 'id = "p-s"\ntitle = "S"\nabsorbs = ["p-c"]\ndepends_on = ["p-a"]'


def _plano_em(base: Path, unit_files: dict[str, str], spec: str) -> tuple[Path, Path]:
    units, specs = base / "docs" / "plans" / "unidades", base / "docs" / "specs" / "x"
    units.mkdir(parents=True)
    specs.mkdir(parents=True)
    for name, meta in unit_files.items():
        (units / f"ut-{name}.md").write_text(f"+++\n{meta}\n+++\n\ntexto\n")
    (specs / "SPEC-s.md").write_text(f"+++\n{spec}\n+++\n\ntexto\n")
    return units, specs


def test_fila_identica_nas_duas_grafias(con, repo, tmp_path):
    ant, spec_ant = _plano_em(tmp_path / "antigo", ANTIGAS, SPEC_ANTIGA)
    nov, spec_nov = _plano_em(tmp_path / "novo", NOVAS, SPEC_NOVA)
    f_ant = plan.read_units(ant, spec_ant)
    f_nov = plan.read_units(nov, spec_nov)
    assert [f.id for f in f_ant] == ["p-a", "p-b", "p-s"]
    assert [replace(f, file=Path()) for f in f_ant] == [replace(f, file=Path()) for f in f_nov]
    plan.synchronize(con, repo, f_ant, base_branch="integ", plan="p.md")
    r = plan.synchronize(con, repo, f_nov, base_branch="integ", plan="p.md")
    assert r["novas"] == [] and r["atualizadas"] == []


def test_campo_nas_duas_grafias_e_erro(tmp_path):
    file_path = tmp_path / "ut-x.md"
    file_path.write_text('+++\nid = "a"\ntitle = "t"\ntitulo = "t"\n+++\n')
    with pytest.raises(BifrostError, match=r"duplicate field: title and titulo"):
        plan.read_unit(file_path)


def test_ficha_aceita_os_campos_novos_do_padrao(tmp_path):
    file_path = tmp_path / "ut-x.md"
    file_path.write_text(
        '+++\nid = "a"\ntitle = "t"\nkind = "unit"\nstatus = "active"\nowner = "o"\n'
        'area = "pjc"\ncreated_at = 2026-11-04\nupdated_at = "2026-11-04"\nplan = "pjc"\n+++\n'
    )
    f = plan.read_unit(file_path)
    assert f is not None and f.id == "a" and f.title == "t"
