"""Uma fase nunca tem mais de 1 review aberto + trava de qualidade (`[review_gate]`) no pedido."""

import sys
from pathlib import Path

import pytest

from bifrost import conectar, config, core
from bifrost.config import Config, ReviewGate
from bifrost.erros import ErroBifrost
from tests.conftest import commitar, fase
from tests.test_core import T0, entregar


def abertos(con, fid):
    return [
        r["id"]
        for r in con.execute(
            "SELECT id FROM reviews WHERE phase_id=? AND verdict IS NULL ORDER BY id", (fid,)
        )
    ]


def _inserir_aberto(con, fid, quando):
    """Reproduz um banco antigo/inconsistente: outro review aberto na mesma fase."""
    con.execute("DROP INDEX IF EXISTS idx_reviews_um_aberto")
    return con.execute(
        "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests, changed_files,"
        " commits, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (fid, "g1", "abc", "s", "t", "[]", 1, quando),
    ).lastrowid


# ── A: invariante ──────────────────────────────────────────────────────────────────────────


def test_banco_novo_nao_aceita_dois_reviews_abertos_na_mesma_fase(con, repo):
    import sqlite3

    fase(con, "a")
    entregar(con, repo, "g1", "a")
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO reviews (phase_id, implemented_by, head_sha, summary, tests,"
            " changed_files, commits, created_at) VALUES ('a','g1','x','s','t','[]',1,1)"
        )


def test_pedido_novo_com_review_pendente_mantem_um_so_aberto(con, repo):
    fase(con, "a")
    wt, _r1 = entregar(con, repo, "g1", "a")
    commitar(wt, "b.txt")
    r2 = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert abertos(con, "a") == [r2["review"]]


def test_pedido_novo_marca_extras_legados_como_superseded_sem_apagar(con, repo):
    fase(con, "a")
    wt, _r1 = entregar(con, repo, "g1", "a")
    velho = _inserir_aberto(con, "a", T0 - 100)
    commitar(wt, "b.txt")
    novo = core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert abertos(con, "a") == [novo["review"]]
    linha = con.execute("SELECT status, verdict FROM reviews WHERE id=?", (velho,)).fetchone()
    assert (linha["status"], linha["verdict"]) == ("SUPERSEDED", "superseded")
    assert con.execute("SELECT count(*) FROM reviews").fetchone()[0] == 2  # nada apagado


def test_pedido_novo_com_review_em_curso_e_recusado(con, repo):
    fase(con, "a")
    wt, r1 = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r1["review"], T0)
    commitar(wt, "b.txt")
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert e.value.codigo == "REVIEW_IN_PROGRESS"
    assert abertos(con, "a") == [r1["review"]]


@pytest.mark.parametrize("veredito", ["changes_requested", "approved"])
def test_veredito_fecha_o_review(con, repo, veredito):
    fase(con, "a")
    _, r = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r["review"], T0)
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r["review"], veredito,
                       findings=achados if veredito == "changes_requested" else None, agora=T0)  # fmt: skip  # noqa: E501
    assert abertos(con, "a") == []


def test_novo_pedido_reconhece_os_vereditos_antigos_do_autor_na_fase(con, repo):
    """Causa real do 68+76: o veredito changes_requested nunca foi ack e seguiu na caixa de
    entrada ao lado do review seguinte. Pedir de novo prova que o autor já leu o anterior."""
    fase(con, "a")
    wt, r1 = entregar(con, repo, "g1", "a")
    core.claim_review(con, "c1", r1["review"], T0)
    achados = [{"file": "a.txt", "line": 1, "problem": "p", "expected": "e"}]
    core.submit_review(con, repo, "c1", r1["review"], "changes_requested", findings=achados, agora=T0)  # fmt: skip  # noqa: E501
    assert [x["review"] for x in core.inbox(con, "g1", T0)] == [r1["review"]]
    commitar(wt, "b.txt")
    core.request_review(con, wt, "g1", "r", "ok", agora=T0)
    assert core.inbox(con, "g1", T0) == []


def test_doctor_acusa_fase_com_mais_de_um_review_aberto_e_reparo_corrige(con, repo):
    fase(con, "a")
    _, r1 = entregar(con, repo, "g1", "a")
    extra = _inserir_aberto(con, "a", T0 + 5)  # o mais novo vence
    assert core.fases_com_review_duplicado(con) == {"a": [r1["review"], extra]}
    assert core.reparar_reviews_abertos(con) == {"a": [r1["review"]]}
    assert abertos(con, "a") == [extra]
    assert core.fases_com_review_duplicado(con) == {}
    assert con.execute("SELECT status FROM reviews WHERE id=?", (r1["review"],)).fetchone()[0] == "SUPERSEDED"  # fmt: skip  # noqa: E501
    # o índice único volta a existir depois do reparo
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='idx_reviews_um_aberto'").fetchone()


def test_verificacao_do_doctor_sobre_reviews_abertos(tmp_path, con, repo):
    fase(con, "a")
    entregar(con, repo, "g1", "a")
    banco = Path(con.execute("PRAGMA database_list").fetchone()["file"])
    assert conectar._reviews_abertos(banco).ok
    _inserir_aberto(con, "a", T0 + 5)
    v = conectar._reviews_abertos(banco)
    assert not v.ok and "a" in v.detalhe and "doctor --reparar" in v.dica


def test_superseded_nao_aparece_como_pendente_nem_vira_status_da_fase(con, repo):
    fase(con, "a")
    _, _r1 = entregar(con, repo, "g1", "a")
    extra = _inserir_aberto(con, "a", T0 + 5)
    core.reparar_reviews_abertos(con)
    assert [p["review"] for p in core.list_pending(con, T0)] == [extra]
    assert core.status_da_fase(con, "a", T0) == "IN_REVIEW"


# ── B: trava de qualidade ──────────────────────────────────────────────────────────────────


def _script(tmp_path, nome, corpo):
    p = tmp_path / nome
    p.write_text(corpo)
    return f"{sys.executable} {p}"


def _gate(tmp_path, **kw):
    # imprime os argumentos recebidos e falha se algum arquivo contiver 'RUIM'
    cmd = _script(
        tmp_path,
        "chk.py",
        "import sys,pathlib\n"
        "print('args:', ' '.join(sys.argv[1:]))\n"
        "bad=[a for a in sys.argv[1:] if 'RUIM' in pathlib.Path(a).read_text()]\n"
        "print('E999 problema em', bad) if bad else None\nsys.exit(1 if bad else 0)\n",
    )
    return Config(review_gate=ReviewGate(comandos=(cmd + " {arquivos}",), **kw))


def test_sem_review_gate_nao_roda_nada(con, repo, tmp_path):
    fase(con, "a")
    entregar(con, repo, "g1", "a", "x.py")  # config=None


def test_gate_recusa_com_comando_e_saida_decisiva(con, repo, tmp_path):
    fase(con, "a")
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "ruim.py", "RUIM\n")
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=_gate(tmp_path))
    assert e.value.codigo == "REVIEW_GATE_FAILED"
    msg = str(e.value)
    assert "chk.py" in msg and "ruim.py" in msg and "E999" in msg
    assert con.execute("SELECT count(*) FROM reviews").fetchone()[0] == 0


def test_gate_passa_quando_o_comando_passa_e_so_recebe_py_alterados(con, repo, tmp_path, capfd):
    fase(con, "a")
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "bom.py", "ok\n")
    commitar(wt, "nota.md", "RUIM\n")
    cfg = _gate(tmp_path)
    r = core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)
    assert r["review"]


def test_gate_nao_roda_sem_py_alterado(con, repo, tmp_path):
    fase(con, "a")
    # um .md "RUIM" nunca chega ao comando, que falharia se chegasse
    entregar(con, repo, "g1", "a", "nota.md", config=_gate(tmp_path))


def test_gate_roda_no_cwd_configurado_com_caminhos_relativos_a_ele(con, repo, tmp_path):
    fase(con, "a")
    cmd = _script(
        tmp_path, "cwd.py",
        "import sys,os\nprint(os.path.basename(os.getcwd()), sys.argv[1:])\nsys.exit(1)\n",
    )  # fmt: skip
    cfg = Config(review_gate=ReviewGate(comandos=(cmd + " {arquivos}",), cwd=Path("backend")))
    dados = core.start_phase(con, repo, "g1", "a", agora=T0)
    wt = repo / dados["worktree"].split("/projeto/")[-1]
    commitar(wt, "backend/pkg/m.py")
    commitar(wt, "fora/n.py")  # fora do cwd configurado: não entra
    with pytest.raises(ErroBifrost) as e:
        core.request_review(con, wt, "g1", "r", "ok", agora=T0, config=cfg)
    assert "backend ['pkg/m.py']" in str(e.value)


def test_gate_comando_inexistente_e_recusa_clara(con, repo):
    fase(con, "a")
    cfg = Config(review_gate=ReviewGate(comandos=("comando-que-nao-existe-xyz {arquivos}",)))
    with pytest.raises(ErroBifrost) as e:
        entregar(con, repo, "g1", "a", "x.py", config=cfg)
    assert e.value.codigo == "REVIEW_GATE_FAILED" and "comando-que-nao-existe-xyz" in str(e.value)


def test_gate_roda_todos_os_comandos_e_lista_cada_falha(con, repo, tmp_path):
    fase(con, "a")
    falha = _script(tmp_path, "f.py", "print('SAIDA-%s')\nraise SystemExit(1)\n")
    ok = _script(tmp_path, "o.py", "")
    cfg = Config(review_gate=ReviewGate(comandos=(ok + " {arquivos}", falha + " {arquivos}")))
    with pytest.raises(ErroBifrost) as e:
        entregar(con, repo, "g1", "a", "x.py", config=cfg)
    assert "f.py" in str(e.value) and "SAIDA-%s" in str(e.value) and "o.py" not in str(e.value)


def test_config_review_gate_le_a_tabela(tmp_path):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(
        '[review_gate]\ncomandos = ["ruff check {arquivos}", "ruff format --check {arquivos}"]\n'
        'cwd = "backend"\nextensoes = [".py"]\ntimeout_s = 60\n'
    )
    g = config.carregar(tmp_path).review_gate
    assert g == ReviewGate(
        comandos=("ruff check {arquivos}", "ruff format --check {arquivos}"),
        cwd=Path("backend"), extensoes=(".py",), timeout_s=60,
    )  # fmt: skip
    assert config.carregar(tmp_path / "vazio").review_gate is None


@pytest.mark.parametrize(
    "texto",
    [
        "[review_gate]\ncomandos = []",
        '[review_gate]\ncomandos = "ruff"',
        '[review_gate]\ncomandos = ["ruff check"]',  # sem {arquivos}
        '[review_gate]\ncomandos = ["x {arquivos}"]\ncwd = "../fora"',
        '[review_gate]\ncomandos = ["x {arquivos}"]\nextra = 1',
        '[review_gate]\ncomandos = ["x {arquivos}"]\ntimeout_s = 0',
    ],
)
def test_config_review_gate_invalida(tmp_path, texto):
    (tmp_path / ".bifrost").mkdir()
    (tmp_path / ".bifrost" / "config.toml").write_text(texto)
    with pytest.raises(ErroBifrost, match="review_gate"):
        config.carregar(tmp_path)
