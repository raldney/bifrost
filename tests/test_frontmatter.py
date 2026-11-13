"""Normalization of the front matter keys: English canonical names, old spellings as aliases."""

import pytest

from bifrost import frontmatter

ANTIGAS = {
    "titulo": "title",
    "depende_de": "depends_on",
    "absorve": "absorbs",
    "toca": "touches",
    "raia": "lane",
    "prioridade": "priority",
    "dono": "owner",
}


@pytest.mark.parametrize(("antigo", "novo"), ANTIGAS.items())
def test_apelido_vira_o_nome_canonico_com_aviso(antigo, novo):
    r = frontmatter.normalizar({"id": "x", antigo: "v"})
    assert r.meta == {"id": "x", novo: "v"}
    assert r.avisos == ((antigo, novo),)
    assert r.escrito == {novo: antigo}
    assert r.duplicados == ()


@pytest.mark.parametrize("novo", ANTIGAS.values())
def test_nome_canonico_passa_sem_aviso(novo):
    r = frontmatter.normalizar({novo: "v"})
    assert r.meta == {novo: "v"}
    assert r.avisos == () and r.escrito == {} and r.duplicados == ()


def test_campo_nas_duas_grafias_e_duplicado_e_fica_o_canonico():
    r = frontmatter.normalizar({"title": "novo", "titulo": "velho"})
    assert r.meta == {"title": "novo"}
    assert r.duplicados == (("title", "titulo"),)
    assert r.avisos == ()


def test_campo_desconhecido_nao_e_tocado():
    assert frontmatter.normalizar({"foo": 1}).meta == {"foo": 1}


def test_nao_muda_o_dicionario_de_entrada():
    meta = {"titulo": "a"}
    frontmatter.normalizar(meta)
    assert meta == {"titulo": "a"}


def test_separar_devolve_meta_e_corpo():
    meta, erro, corpo = frontmatter.separar('+++\nid = "a"\n+++\n\nTexto\n')
    assert (meta, erro) == ({"id": "a"}, None)
    assert corpo == "\nTexto\n"


def test_separar_sem_front_matter():
    assert frontmatter.separar("# Titulo\n") == (None, None, "# Titulo\n")


def test_separar_sem_fechamento():
    texto = '+++\nid = "a"\n'
    assert frontmatter.separar(texto) == (None, "no closing '+++' line", texto)


def test_separar_toml_invalido():
    erro = frontmatter.separar("+++\nid = \n+++\n")[1]
    assert erro is not None and erro.startswith("invalid TOML")
