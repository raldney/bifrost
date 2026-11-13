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
def test_alias_becomes_canonical_name_with_warning(old, new):
    r = frontmatter.normalize({"id": "x", old: "v"})
    assert r.meta == {"id": "x", new: "v"}
    assert r.warnings == ((old, new),)
    assert r.written == {new: old}
    assert r.duplicates == ()


@pytest.mark.parametrize("new", ANTIGAS.values())
def test_canonical_name_passes_without_warning(new):
    r = frontmatter.normalize({new: "v"})
    assert r.meta == {new: "v"}
    assert r.warnings == () and r.written == {} and r.duplicates == ()


def test_field_in_two_spellings_is_duplicate_and_stays_canonical():
    r = frontmatter.normalize({"title": "novo", "titulo": "velho"})
    assert r.meta == {"title": "novo"}
    assert r.duplicates == (("title", "titulo"),)
    assert r.warnings == ()


def test_unknown_field_is_not_touched():
    assert frontmatter.normalize({"foo": 1}).meta == {"foo": 1}


def test_does_not_change_entry_dict():
    meta = {"titulo": "a"}
    frontmatter.normalize(meta)
    assert meta == {"titulo": "a"}


def test_split_returns_meta_and_body():
    meta, error, body = frontmatter.split_front_matter('+++\nid = "a"\n+++\n\nTexto\n')
    assert (meta, error) == ({"id": "a"}, None)
    assert body == "\nTexto\n"


def test_split_without_front_matter():
    assert frontmatter.split_front_matter("# Titulo\n") == (None, None, "# Titulo\n")


def test_split_without_closing_marker():
    text = '+++\nid = "a"\n'
    assert frontmatter.split_front_matter(text) == (None, "no closing '+++' line", text)


def test_split_invalid_toml():
    error = frontmatter.split_front_matter("+++\nid = \n+++\n")[1]
    assert error is not None and error.startswith("invalid TOML")
