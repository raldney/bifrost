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


@pytest.mark.parametrize(("old", "new"), ANTIGAS.items())
def test_apelido_vira_o_nome_canonico_com_aviso(old, new):
    r = frontmatter.normalize({"id": "x", old: "v"})
    assert r.meta == {"id": "x", new: "v"}
    assert r.warnings == ((old, new),)
    assert r.written == {new: old}
    assert r.duplicates == ()


@pytest.mark.parametrize("new", ANTIGAS.values())
def test_nome_canonico_passa_sem_aviso(new):
    r = frontmatter.normalize({new: "v"})
    assert r.meta == {new: "v"}
    assert r.warnings == () and r.written == {} and r.duplicates == ()


def test_campo_nas_duas_grafias_e_duplicado_e_fica_o_canonico():
    r = frontmatter.normalize({"title": "novo", "titulo": "velho"})
    assert r.meta == {"title": "novo"}
    assert r.duplicates == (("title", "titulo"),)
    assert r.warnings == ()


def test_campo_desconhecido_nao_e_tocado():
    assert frontmatter.normalize({"foo": 1}).meta == {"foo": 1}


def test_nao_muda_o_dicionario_de_entrada():
    meta = {"titulo": "a"}
    frontmatter.normalize(meta)
    assert meta == {"titulo": "a"}


def test_separar_devolve_meta_e_corpo():
    meta, error, body = frontmatter.split_front_matter('+++\nid = "a"\n+++\n\nTexto\n')
    assert (meta, error) == ({"id": "a"}, None)
    assert body == "\nTexto\n"


def test_separar_sem_front_matter():
    assert frontmatter.split_front_matter("# Titulo\n") == (None, None, "# Titulo\n")


def test_separar_sem_fechamento():
    text = '+++\nid = "a"\n'
    assert frontmatter.split_front_matter(text) == (None, "no closing '+++' line", text)


def test_separar_toml_invalido():
    error = frontmatter.split_front_matter("+++\nid = \n+++\n")[1]
    assert error is not None and error.startswith("invalid TOML")
