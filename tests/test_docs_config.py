"""`[docs]` of config.toml: globs of `bifrost docs check`, all optional."""

from pathlib import Path

import pytest

from bifrost import config
from bifrost.errors import BifrostError


def write(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


def test_without_docs_table_applies_defaults(tmp_path):
    d = config.load(tmp_path).docs
    assert d.plans_glob == ("docs/plans/*.md",)
    assert d.units_glob == ("docs/plans/unidades/ut-*.md",)
    assert d.specs_glob == ("docs/specs/*/SPEC-*.md",)
    assert d.decisions_glob == ("docs/decisions/*.md",)
    assert d.runbooks_glob == ("docs/runbooks/*.md",)
    assert d.path_roots == ("backend", "frontend", "docs", "infra")


def test_reads_text_or_list_and_keeps_other_defaults(tmp_path):
    write(tmp_path, '[docs]\nplans_glob = "p/*.md"\nunits_glob = ["u/*.md", "v/*.md"]\n')
    d = config.load(tmp_path).docs
    assert d.plans_glob == ("p/*.md",)
    assert d.units_glob == ("u/*.md", "v/*.md")
    assert d.specs_glob == ("docs/specs/*/SPEC-*.md",)


def test_path_roots_are_configurable(tmp_path):
    write(tmp_path, '[docs]\npath_roots = ["src"]\n')
    assert config.load(tmp_path).docs.path_roots == ("src",)


@pytest.mark.parametrize(
    ("body", "key"),
    [
        ('foo = "x"', "docs.foo"),
        ("plans_glob = 3", "docs.plans_glob"),
        ('plans_glob = ["a", 3]', "docs.plans_glob"),
        ('plans_glob = [""]', "docs.plans_glob"),
        ('specs_glob = ""', "docs.specs_glob"),
    ],
)
def test_error_cites_key_and_file(tmp_path, body, key):
    write(tmp_path, f"[docs]\n{body}\n")
    with pytest.raises(BifrostError, match=key) as e:
        config.load(tmp_path)
    assert "config.toml" in str(e.value)


def test_docs_that_is_not_a_table_is_error(tmp_path):
    write(tmp_path, 'docs = "x"\n')
    with pytest.raises(BifrostError, match="docs"):
        config.load(tmp_path)
