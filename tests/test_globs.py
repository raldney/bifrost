"""Glob de caminho com semântica de segmentos: `*` e `?` não cruzam `/`; `**` cruza."""

import pytest

from bifrost.globs import casa


@pytest.mark.parametrize(
    ("caminho", "padrao", "esperado"),
    [
        ("a/c.py", "a/*.py", True),
        ("a/b/c.py", "a/*.py", False),
        ("c.py", "*.py", True),
        ("a/c.py", "*.py", False),
        ("a/b/c.py", "a/**", True),
        ("a/c.py", "a/**", True),
        ("ab/c.py", "a/**", False),
        ("a", "a/**", False),
        ("x.py", "**/x.py", True),
        ("a/b/x.py", "**/x.py", True),
        ("a/bx.py", "**/x.py", False),
        ("a/b/c.py", "a/**/c.py", True),
        ("a/c.py", "a/**/c.py", True),
        ("a/x.py", "a/?.py", True),
        ("a/b", "a?b", False),
        ("a/xy.py", "a/?.py", False),
        ("a/b/c", "a/?/c", True),
        ("a/[x].py", "a/[x].py", True),
        ("a/x.py", "a/[x].py", False),
        ("/a/c.py", "a/*.py", False),
        ("a/c.py", "a/c.py", True),
        ("a/c.pyx", "a/c.py", False),
        ("a/bzz/c.py", "a/b**/c.py", True),
        ("a/b/z/c.py", "a/b**/c.py", False),
    ],
)
def test_casa(caminho, padrao, esperado):
    assert casa(caminho, padrao) is esperado
