"""`[docs]` of config.toml: globs of `ponte docs check`, all optional."""

from pathlib import Path

import pytest

from ponte import config
from ponte.erros import ErroPonte


def escrever(repo: Path, texto: str) -> None:
    (repo / ".ponte").mkdir(exist_ok=True)
    (repo / ".ponte" / "config.toml").write_text(texto)


def test_sem_tabela_docs_valem_os_padroes(tmp_path):
    d = config.carregar(tmp_path).docs
    assert d.plans_glob == ("docs/plans/*.md",)
    assert d.units_glob == ("docs/plans/unidades/ut-*.md",)
    assert d.specs_glob == ("docs/specs/*/SPEC-*.md",)
    assert d.decisions_glob == ("docs/decisions/*.md",)
    assert d.runbooks_glob == ("docs/runbooks/*.md",)
    assert d.path_roots == ("backend", "frontend", "docs", "infra")


def test_le_texto_ou_lista_e_mantem_os_demais_padroes(tmp_path):
    escrever(tmp_path, '[docs]\nplans_glob = "p/*.md"\nunits_glob = ["u/*.md", "v/*.md"]\n')
    d = config.carregar(tmp_path).docs
    assert d.plans_glob == ("p/*.md",)
    assert d.units_glob == ("u/*.md", "v/*.md")
    assert d.specs_glob == ("docs/specs/*/SPEC-*.md",)


def test_path_roots_configuravel(tmp_path):
    escrever(tmp_path, '[docs]\npath_roots = ["src"]\n')
    assert config.carregar(tmp_path).docs.path_roots == ("src",)


@pytest.mark.parametrize(
    ("corpo", "chave"),
    [
        ('foo = "x"', "docs.foo"),
        ("plans_glob = 3", "docs.plans_glob"),
        ('plans_glob = ["a", 3]', "docs.plans_glob"),
        ('plans_glob = [""]', "docs.plans_glob"),
        ('specs_glob = ""', "docs.specs_glob"),
    ],
)
def test_erro_cita_a_chave_e_o_arquivo(tmp_path, corpo, chave):
    escrever(tmp_path, f"[docs]\n{corpo}\n")
    with pytest.raises(ErroPonte, match=chave) as e:
        config.carregar(tmp_path)
    assert "config.toml" in str(e.value)


def test_docs_que_nao_e_tabela_e_erro(tmp_path):
    escrever(tmp_path, 'docs = "x"\n')
    with pytest.raises(ErroPonte, match="docs"):
        config.carregar(tmp_path)
