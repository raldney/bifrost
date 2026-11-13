"""O plano como fonte da fila: fichas com front matter -> fases; estado -> tabela do plano."""

from dataclasses import replace
from pathlib import Path

import pytest

from bifrost import cli, core, plano
from bifrost.config import Config
from bifrost.core import ErroBifrost


def ficha(dir_: Path, nome: str, **meta) -> Path:
    corpo = "\n".join(f"{k} = {v}" for k, v in meta.items())
    arq = dir_ / f"ut-{nome}.md"
    arq.write_text(f"+++\n{corpo}\n+++\n\n# Ficha da UT {nome}\n\nTexto da ficha.\n")
    return arq


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    d = tmp_path / "docs" / "plans" / "unidades"
    d.mkdir(parents=True)
    (d / "_comum.md").write_text("# Regras de execução\n")
    ficha(d, "0-1", id='"pjc-0.1"', titulo='"Base"', raia='"A"', prioridade=1)
    ficha(d, "1-4", id='"pjc-1.4"', titulo='"Pontos"', raia='"C"', depende_de='["pjc-0.1"]',
          toca='["backend/x.py", "backend/y/**"]')  # fmt: skip
    ficha(d, "9", id='"pjc-9"', titulo='"Depois"', depende_de='["pjc-1.4"]', prioridade=3)
    return d


def test_le_a_ficha_com_todos_os_campos(docs):
    f = plano.ler_ficha(docs / "ut-1-4.md")
    assert f is not None
    assert (f.id, f.titulo, f.raia, f.depende_de, f.toca, f.fase) == (
        "pjc-1.4", "Pontos", "C", ("pjc-0.1",), ("backend/x.py", "backend/y/**"), "1.4",
    )  # fmt: skip
    assert f.prioridade == 2 and f.critica is False


def test_arquivo_sem_front_matter_nao_e_unidade(tmp_path):
    arq = tmp_path / "ut-x.md"
    arq.write_text("# só um texto\n")
    assert plano.ler_ficha(arq) is None


@pytest.mark.parametrize(
    ("conteudo", "msg"),
    [
        ('+++\nid = "a"\ntitulo = "b"\n', "without the closing"),
        ('+++\nid = "a\n+++\n', "invalid front matter"),
        ('+++\nid = "a"\ntitulo = "b"\nfoo = 1\n+++\n', "unknown field: foo"),
        ('+++\nid = "a"\n+++\n', "missing title"),
    ],
)
def test_front_matter_invalido_diz_o_que_esta_errado(tmp_path, conteudo, msg):
    arq = tmp_path / "ut-z.md"
    arq.write_text(conteudo)
    with pytest.raises(ErroBifrost, match=msg):
        plano.ler_ficha(arq)


def test_id_repetido_e_recusado(docs):
    ficha(docs, "dup", id='"pjc-1.4"', titulo='"Outra"')
    with pytest.raises(ErroBifrost, match=r"duplicate id: pjc-1\.4"):
        plano.ler_fichas(docs)


def test_sincronizar_cria_a_fila_com_dependencias_escopo_e_instrucao(con, repo, docs):
    fichas = plano.ler_fichas(docs)
    r = plano.sincronizar(con, repo, fichas, base_branch="integ", plano="docs/plano.md")
    assert r["fases"] == 3 and sorted(r["novas"]) == ["pjc-0.1", "pjc-1.4", "pjc-9"]
    f = con.execute("SELECT * FROM phases WHERE id='pjc-1.4'").fetchone()
    assert f["lane"] == "C" and f["base_branch"] == "integ" and f["branch"] == "feat/pjc-1-4"
    assert f["touches"] == '["backend/x.py", "backend/y/**"]'
    assert (
        str(docs / "ut-1-4.md") in f["instructions"]
        and str(docs / "_comum.md") in f["instructions"]
    )
    assert core.bloqueios(con, "pjc-1.4") == ["pjc-0.1"]
    assert [x["fase"] for x in core.ready_work(con, "g1")["fila"]] == ["pjc-0.1"]


def test_sincronizar_e_idempotente_e_nao_toca_no_estado(con, repo, docs):
    fichas = plano.ler_fichas(docs)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    core.start_phase(con, repo, "g1", "pjc-0.1", agora=1_000_000.0, fetch=False)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    assert core.status_da_fase(con, "pjc-0.1", 1_000_000.0) == "IN_PROGRESS"


def test_editar_a_ficha_muda_a_fila(con, repo, docs):
    plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    ficha(docs, "1-4", id='"pjc-1.4"', titulo='"Pontos v2"', raia='"D"', depende_de="[]")
    plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    f = con.execute("SELECT title, lane FROM phases WHERE id='pjc-1.4'").fetchone()
    assert (f["title"], f["lane"]) == ("Pontos v2", "D")
    assert core.bloqueios(con, "pjc-1.4") == []


def test_dependencia_fora_das_fichas_e_erro(con, repo, docs):
    ficha(docs, "7", id='"pjc-7"', titulo='"X"', depende_de='["pjc-nao-existe"]')
    with pytest.raises(ErroBifrost, match=r"depends on 'pjc-nao-existe'"):
        plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")


def test_tabela_mostra_o_estado_de_cada_unidade(con, repo, docs):
    fichas = plano.ler_fichas(docs)
    antes = plano.tabela(con, fichas)
    assert antes.count("? not synced") == 3
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    t = plano.tabela(con, fichas)
    linhas = {
        ln.split("|")[2].strip(): ln.split("|")[1].strip()
        for ln in t.splitlines()
        if ln.startswith("| ") and "UT" not in ln
    }
    assert linhas == {"0.1": "⏳ queued", "1.4": "🔒 waits for 0.1", "9": "🔒 waits for 1.4"}
    assert "docs/plans/unidades/ut-1-4.md" in t and str(docs.parent.parent.parent) not in t
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='pjc-0.1'")
    t2 = plano.tabela(con, fichas)
    assert "✅ merged" in t2 and "⏳ queued" in t2  # a 1.4 destravou
    assert t2.splitlines()[-1] == "_1 of 3 units merged._"


def test_tabela_distingue_andamento_review_e_correcao(con, repo, docs):
    fichas = plano.ler_fichas(docs)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    core.start_phase(con, repo, "g1", "pjc-0.1", agora=1_000_000.0, fetch=False)
    assert "🔄 in progress" in plano.tabela(con, fichas, 1_000_000.0)
    con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, created_at) VALUES ('pjc-0.1','g1','h','s','t','[]',1,1)"
    )
    assert "👀 in review" in plano.tabela(con, fichas, 1_000_000.0)
    con.execute("UPDATE reviews SET verdict='changes_requested', status='DONE', findings='[]'")
    assert "🔁 being fixed" in plano.tabela(con, fichas, 1_000_000.0)


def test_gravar_tabela_troca_so_o_que_esta_entre_os_marcadores(tmp_path):
    md = tmp_path / "plano.md"
    md.write_text(f"# Plano\n\nantes\n\n{plano.MARCA_INICIO}\nvelho\n{plano.MARCA_FIM}\n\ndepois\n")
    assert plano.gravar_tabela(md, "NOVA TABELA") is True
    assert (
        md.read_text()
        == f"# Plano\n\nantes\n\n{plano.MARCA_INICIO}\nNOVA TABELA\n{plano.MARCA_FIM}\n\ndepois\n"
    )
    assert plano.gravar_tabela(md, "NOVA TABELA") is False  # idempotente


def test_gravar_tabela_sem_marcadores_diz_o_que_falta(tmp_path):
    md = tmp_path / "plano.md"
    md.write_text("# Plano sem fila\n")
    with pytest.raises(ErroBifrost, match="are missing"):
        plano.gravar_tabela(md, "x")


def test_cli_plan_sync_de_ponta_a_ponta(repo, docs, tmp_path, capsys):
    md = tmp_path / "plano.md"
    md.write_text(f"# Plano\n{plano.MARCA_INICIO}\n{plano.MARCA_FIM}\n")
    db = tmp_path / "s.db"
    base = ["--repo", str(repo), "--db", str(db)]
    assert (
        cli.main([*base, "plan", "sync", str(docs), "--plan", str(md), "--base-branch", "integ"])
        == 0
    )
    assert '"plano_atualizado": true' in capsys.readouterr().out
    texto = md.read_text()
    assert "⏳ queued" in texto and "🔒 waits for 0.1" in texto
    assert cli.main([*base, "plan", "show", str(docs)]) == 0
    assert "| State | UT |" in capsys.readouterr().out
    assert (
        cli.main([*base, "plan", "sync", str(docs), "--plan", str(md), "--base-branch", "integ"])
        == 0
    )
    assert '"plano_atualizado": false' in capsys.readouterr().out  # nada mudou


def test_fichas_saem_em_ordem_natural_do_id(tmp_path):
    for nome in ("3-10", "3-2", "3-1", "4-1r", "4-1w", "10"):
        ficha(tmp_path, nome, id=f'"pjc-{nome.replace("-", ".")}"', titulo='"x"')
    ids = [f.id for f in plano.ler_fichas(tmp_path)]
    assert ids == ["pjc-3.1", "pjc-3.2", "pjc-3.10", "pjc-4.1r", "pjc-4.1w", "pjc-10"]


def spec(dir_: Path, nome: str, **meta) -> Path:
    corpo = "\n".join(f"{k} = {v}" for k, v in meta.items())
    arq = dir_ / f"SPEC-{nome}.md"
    arq.write_text(f"+++\n{corpo}\n+++\n\n# SPEC {nome}\n")
    return arq


def test_spec_absorve_a_ficha_e_herda_as_dependencias(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(
        s, "1.4", id='"pjc-1.4"', titulo='"Pontos+9"', absorve='["pjc-9"]', depende_de='["pjc-0.1"]'
    )
    fichas = plano.ler_fichas(docs, s)
    assert [f.id for f in fichas] == ["pjc-0.1", "pjc-1.4"]
    assert fichas[1].arquivo.name == "SPEC-1.4.md" and fichas[1].absorve == ("pjc-9",)


def test_dependencia_da_absorvida_vira_a_da_dona(docs, tmp_path):
    ficha(docs, "10", id='"pjc-10"', titulo='"Fim"', depende_de='["pjc-9"]')
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"Pontos"', absorve='["pjc-9"]')
    fim = next(f for f in plano.ler_fichas(docs, s) if f.id == "pjc-10")
    assert fim.depende_de == ("pjc-1.4",)


def test_absorcao_mutua_e_erro(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"A"', absorve='["pjc-9"]')
    spec(s, "9", id='"pjc-9"', titulo='"B"', absorve='["pjc-1.4"]')
    with pytest.raises(ErroBifrost, match="absorb each other"):
        plano.ler_fichas(docs, s)


def test_tabela_mostra_as_absorvidas_na_dona(docs, tmp_path):
    s = tmp_path / "specs"
    s.mkdir()
    spec(s, "1.4", id='"pjc-1.4"', titulo='"Pontos"', absorve='["pjc-9"]')
    con = core.abrir(tmp_path / "x.db")
    assert "1.4 (+9)" in plano.tabela(con, plano.ler_fichas(docs, s))


def test_varias_pastas_de_specs_e_prefixos_diferentes(docs, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    spec(a, "1.4", id='"pjc-1.4"', titulo='"Pontos"')
    spec(b, "1.1", id='"ocr-1.1"', titulo='"OCR"', depende_de='["pjc-1.4"]')
    fichas = plano.ler_fichas(docs, [a, b])
    assert {f.id for f in fichas} == {"pjc-0.1", "pjc-1.4", "pjc-9", "ocr-1.1"}
    con = core.abrir(tmp_path / "x.db")
    t = plano.tabela(con, fichas)
    assert "| 1.1 | OCR |" in t and "| 1.4 |" in t


def test_indice_lista_as_specs_de_todas_as_areas(tmp_path):
    raiz = tmp_path / "specs"
    for area, id_ in (("pjc", "pjc-1.4"), ("ocr", "ocr-1.1")):
        (raiz / area).mkdir(parents=True)
        spec(raiz / area, id_.split("-")[1], id=f'"{id_}"', titulo=f'"T {area}"')
        (raiz / area / f"SPEC-{id_.split('-')[1]}.md").write_text(
            f'+++\nid = "{id_}"\ntitulo = "T {area}"\n+++\n\n| **Estado** | aprovada |\n'
        )
    con = core.abrir(tmp_path / "x.db")
    t = plano.indice(con, raiz)
    assert "| ocr | [SPEC-1.1](ocr/SPEC-1.1.md) | T ocr | aprovada |" in t
    assert "| pjc | [SPEC-1.4]" in t and "_2 specs._" in t


def test_podar_apaga_so_a_fase_que_saiu_do_plano_e_esta_livre(con, repo, docs):
    plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    core.upsert_phase(con, "pjc-velha", plan="pjc", phase="velha", slug="v", title="V",
                      instructions="i", base_branch="integ", blocked_by=["pjc-0.1"])  # fmt: skip
    core.upsert_phase(con, "outro-1", plan="outro", phase="1", slug="o", title="O",
                      instructions="i", base_branch="integ")  # fmt: skip
    assert plano.podar(con, plano.ler_fichas(docs)) == ["pjc-velha"]
    ids = {r["id"] for r in con.execute("SELECT id FROM phases")}
    assert "pjc-velha" not in ids and "outro-1" in ids and "pjc-0.1" in ids
    assert not con.execute(
        "SELECT 1 FROM edges WHERE from_id='pjc-0.1' AND to_id='pjc-velha'"
    ).fetchone()


def test_podar_preserva_fase_reservada_e_mesclada(con, repo, docs):
    plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    for i in ("a", "b"):
        core.upsert_phase(con, f"pjc-{i}", plan="pjc", phase=i, slug=i, title=i,
                          instructions="i", base_branch="integ")  # fmt: skip
    con.execute("UPDATE phases SET merged_sha='abc' WHERE id='pjc-a'")
    core.start_phase(con, repo, "g1", "pjc-b", agora=1_000_000.0, fetch=False)
    assert plano.podar(con, plano.ler_fichas(docs), agora=1_000_000.0) == []


def test_descobrir_specs_acha_as_pastas_de_area_ao_lado_do_plano(tmp_path):
    unidades = tmp_path / "docs" / "plans" / "unidades"
    unidades.mkdir(parents=True)
    (tmp_path / "docs" / "specs" / "pjc").mkdir(parents=True)
    (tmp_path / "docs" / "specs" / "pjc" / "SPEC-1.md").write_text("x")
    (tmp_path / "docs" / "specs" / "vazia").mkdir()
    assert plano.descobrir_specs(unidades) == [tmp_path / "docs" / "specs" / "pjc"]
    assert plano.descobrir_specs(tmp_path / "outro" / "a") == []


def test_sync_informa_novas_e_atualizadas(con, repo, docs):
    r1 = plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    assert sorted(r1["novas"]) == ["pjc-0.1", "pjc-1.4", "pjc-9"] and r1["atualizadas"] == []
    r2 = plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    assert r2["novas"] == [] and r2["atualizadas"] == []
    ficha(
        docs, "9", id='"pjc-9"', titulo='"Depois, mudado"', depende_de='["pjc-1.4"]', prioridade=3
    )
    r3 = plano.sincronizar(con, repo, plano.ler_fichas(docs), base_branch="integ", plano="p.md")
    assert r3["atualizadas"] == ["pjc-9"]


def test_tabela_mostra_fase_aprovada_sem_quebrar(con, repo, docs):
    from tests.test_core import T0, entregar

    fichas = plano.ler_fichas(docs)
    plano.sincronizar(con, repo, fichas, base_branch="integ", plano="p.md")
    _, r = entregar(con, repo, "g1", "pjc-0.1", config=Config(touches_vazio="livre"))
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", agora=T0)
    assert "approved" in plano.tabela(con, fichas, T0)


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


def _plano_em(base: Path, fichas: dict[str, str], spec: str) -> tuple[Path, Path]:
    unidades, specs = base / "docs" / "plans" / "unidades", base / "docs" / "specs" / "x"
    unidades.mkdir(parents=True)
    specs.mkdir(parents=True)
    for nome, meta in fichas.items():
        (unidades / f"ut-{nome}.md").write_text(f"+++\n{meta}\n+++\n\ntexto\n")
    (specs / "SPEC-s.md").write_text(f"+++\n{spec}\n+++\n\ntexto\n")
    return unidades, specs


def test_fila_identica_nas_duas_grafias(con, repo, tmp_path):
    ant, spec_ant = _plano_em(tmp_path / "antigo", ANTIGAS, SPEC_ANTIGA)
    nov, spec_nov = _plano_em(tmp_path / "novo", NOVAS, SPEC_NOVA)
    f_ant = plano.ler_fichas(ant, spec_ant)
    f_nov = plano.ler_fichas(nov, spec_nov)
    assert [f.id for f in f_ant] == ["p-a", "p-b", "p-s"]
    assert [replace(f, arquivo=Path()) for f in f_ant] == [
        replace(f, arquivo=Path()) for f in f_nov
    ]
    plano.sincronizar(con, repo, f_ant, base_branch="integ", plano="p.md")
    r = plano.sincronizar(con, repo, f_nov, base_branch="integ", plano="p.md")
    assert r["novas"] == [] and r["atualizadas"] == []


def test_campo_nas_duas_grafias_e_erro(tmp_path):
    arq = tmp_path / "ut-x.md"
    arq.write_text('+++\nid = "a"\ntitle = "t"\ntitulo = "t"\n+++\n')
    with pytest.raises(ErroBifrost, match=r"duplicate field: title and titulo"):
        plano.ler_ficha(arq)


def test_ficha_aceita_os_campos_novos_do_padrao(tmp_path):
    arq = tmp_path / "ut-x.md"
    arq.write_text(
        '+++\nid = "a"\ntitle = "t"\nkind = "unit"\nstatus = "active"\nowner = "o"\n'
        'area = "pjc"\ncreated_at = 2026-11-04\nupdated_at = "2026-11-04"\nplan = "pjc"\n+++\n'
    )
    f = plano.ler_ficha(arq)
    assert f is not None and f.id == "a" and f.titulo == "t"
