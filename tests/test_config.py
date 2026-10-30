"""`.ponte/config.toml`: valores por repositório no lugar das constantes presas a um projeto."""

import re
from pathlib import Path

import pytest

from ponte import config
from ponte.core import ErroPonte


def escrever(repo: Path, texto: str) -> None:
    (repo / ".ponte").mkdir(exist_ok=True)
    (repo / ".ponte" / "config.toml").write_text(texto)


# ── carregar: padrões, arquivo, erros ───────────────────────────────────────────────────────


def test_sem_arquivo_valem_os_padroes_genericos(tmp_path):
    c = config.carregar(tmp_path)
    assert c.criticos == ()
    assert c.branches_protegidas == frozenset({"main", "master"})
    assert c.integrar is None
    assert (c.fichas_glob, c.specs_glob) == ("ut-*.md", "SPEC-*.md")
    assert c.limite_agentes == 3 and c.max_rodadas == 3
    assert re.fullmatch(c.branch_padrao, "feat/ut-1.4").group("fase") == "1.4"
    assert re.fullmatch(c.branch_padrao, "feat/t2-a").group("fase") == "a"  # dígito no plano


def test_le_todas_as_chaves(tmp_path):
    escrever(
        tmp_path,
        'criticos = ["db/", "Dockerfile"]\nbranches_protegidas = ["trunk"]\n'
        'integrar = "tools/integrar.sh"\nfichas_glob = "fic-*.md"\nspecs_glob = "S-*.md"\n'
        'branch_padrao = "wip/(?P<fase>.+)"\nlimite_agentes = 5\nmax_rodadas = 2\n',
    )
    c = config.carregar(tmp_path)
    assert c.criticos == ("db/", "Dockerfile")
    assert c.branches_protegidas == frozenset({"trunk"})
    assert c.integrar == Path("tools/integrar.sh")
    assert (c.fichas_glob, c.specs_glob) == ("fic-*.md", "S-*.md")
    assert c.branch_padrao == "wip/(?P<fase>.+)"
    assert (c.limite_agentes, c.max_rodadas) == (5, 2)


def test_config_e_imutavel():
    with pytest.raises(AttributeError):
        config.Config().max_rodadas = 9  # type: ignore[misc]


@pytest.mark.parametrize(
    ("texto", "trecho"),
    [
        ("nada = 1", "nada"),
        ("limite_agentes = 0", "limite_agentes"),
        ('limite_agentes = "3"', "limite_agentes"),
        ("limite_agentes = true", "limite_agentes"),
        ("max_rodadas = 0", "max_rodadas"),
        ("max_rodadas = 1.5", "max_rodadas"),
        ('criticos = "db/"', "criticos"),
        ("criticos = [1]", "criticos"),
        ('branches_protegidas = "main"', "branches_protegidas"),
        ("branches_protegidas = [2]", "branches_protegidas"),
        ("integrar = 3", "integrar"),
        ('integrar = ""', "integrar"),
        ("fichas_glob = 1", "fichas_glob"),
        ('specs_glob = ""', "specs_glob"),
        ('branch_padrao = "feat/("', "branch_padrao"),
        ('branch_padrao = "feat/(.+)"', "fase"),
        ("isto não é toml", "config.toml"),
    ],
)
def test_valor_invalido_cita_a_chave_e_o_arquivo(tmp_path, texto, trecho):
    escrever(tmp_path, texto)
    with pytest.raises(ErroPonte, match=re.escape(trecho)) as e:
        config.carregar(tmp_path)
    assert "config.toml" in str(e.value)
