"""The Docs read model: `documents` and `read_document` in overview.py. Pure filesystem reads on a
temporary repository; nothing here touches a database or writes a file."""

import os
from pathlib import Path

import pytest

from bifrost import overview
from bifrost.errors import BifrostError

UNIT = '+++\nid = "pjc-1.4"\ntitle = "Unidade de teste"\nstatus = "active"\n+++\n# ignorado\n'


def project_for(repo: Path | None, tmp_path: Path) -> overview.Project:
    return overview.Project(
        id="alpha-1a2b3c4d", name="alpha", db=tmp_path / "state.db", has_db=False, repo=repo
    )


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def tree_snapshot(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    write(root / "docs/plans/roadmap.md", "# Roteiro\n\ncorpo\n")
    write(root / "docs/plans/unidades/ut-1.md", UNIT)
    write(root / "docs/specs/area/SPEC-a.md", "# Especificação A\n")
    write(root / "docs/decisions/0001-dec.md", "# Decisão\n")
    write(root / "docs/runbooks/deploy.md", "# Deploy\n")
    return root


def test_documents_grouped_by_kind_in_kind_order(repo: Path, tmp_path: Path):
    docs = overview.documents(project_for(repo, tmp_path))

    assert [(d.kind, d.path) for d in docs] == [
        ("plan", "docs/plans/roadmap.md"),
        ("unit", "docs/plans/unidades/ut-1.md"),
        ("spec", "docs/specs/area/SPEC-a.md"),
        ("decision", "docs/decisions/0001-dec.md"),
        ("runbook", "docs/runbooks/deploy.md"),
    ]


def test_configured_globs_replace_the_defaults(repo: Path, tmp_path: Path):
    write(repo / ".bifrost/config.toml", '[docs]\nplans_glob = ["notas/*.md"]\n')
    write(repo / "notas/ideia.md", "# Ideia\n")

    docs = overview.documents(project_for(repo, tmp_path))

    plans = [d.path for d in docs if d.kind == "plan"]
    assert plans == ["notas/ideia.md"]  # docs/plans/roadmap.md is no longer a plan glob


def test_title_is_front_matter_then_first_heading_then_file_name(repo: Path, tmp_path: Path):
    write(repo / "docs/plans/sem-titulo.md", "texto\n# Depois do texto\n")
    write(repo / "docs/plans/sem-nada.md", "apenas corpo\n")
    write(repo / "docs/plans/com-fence.md", "```\n# dentro do bloco\n```\n# Real\n")
    write(
        repo / "docs/plans/com-titulo.md",
        '+++\nid = "x-1"\ntitle = "Do front matter"\n+++\n# Outro\n',
    )

    titles = {d.path: d.title for d in overview.documents(project_for(repo, tmp_path))}

    assert titles["docs/plans/unidades/ut-1.md"] == "Unidade de teste"
    assert titles["docs/plans/com-titulo.md"] == "Do front matter"
    assert titles["docs/plans/sem-titulo.md"] == "Depois do texto"
    assert titles["docs/plans/sem-nada.md"] == "sem-nada.md"
    assert titles["docs/plans/com-fence.md"] == "Real"


def test_status_owner_and_updated_at_come_from_the_normalized_front_matter(
    repo: Path, tmp_path: Path
):
    write(
        repo / "docs/plans/campos.md",
        '+++\ntitle = "Campos"\nstatus = "active"\ndono = "time-a"\nupdated_at = 2026-11-01\n+++\n',
    )

    doc = next(d for d in overview.documents(project_for(repo, tmp_path)) if d.title == "Campos")

    assert (doc.status, doc.owner, doc.updated_at) == ("active", "time-a", "2026-11-01")


def test_absent_front_matter_fields_are_none(repo: Path, tmp_path: Path):
    doc = next(
        d for d in overview.documents(project_for(repo, tmp_path)) if d.path.endswith("roadmap.md")
    )

    assert (doc.status, doc.owner, doc.updated_at, doc.phases) == (None, None, None, ())


def test_a_unit_names_its_phase_id_and_a_plan_names_none(repo: Path, tmp_path: Path):
    docs = {d.path: d for d in overview.documents(project_for(repo, tmp_path))}

    assert docs["docs/plans/unidades/ut-1.md"].phases == ("pjc-1.4",)
    assert docs["docs/plans/roadmap.md"].phases == ()


def test_broken_front_matter_still_lists_the_document(repo: Path, tmp_path: Path):
    write(repo / "docs/plans/quebrado.md", '+++\ntitle = "sem fechamento\n# Cabeçalho\n')

    doc = next(
        d for d in overview.documents(project_for(repo, tmp_path)) if d.path.endswith("quebrado.md")
    )

    assert doc.title == "Cabeçalho"


def test_repo_unknown_lists_nothing(tmp_path: Path):
    assert overview.documents(project_for(None, tmp_path)) == []


def test_invalid_config_is_an_error_not_an_empty_list(repo: Path, tmp_path: Path):
    write(repo / ".bifrost/config.toml", "[docs]\nplans_glob = 3\n")

    with pytest.raises(BifrostError):
        overview.documents(project_for(repo, tmp_path))


def test_symlink_escaping_the_repo_is_not_listed(repo: Path, tmp_path: Path):
    outside = write(tmp_path / "fora.md", "# Segredo\n")
    os.symlink(outside, repo / "docs/plans/atalho.md")

    paths = [d.path for d in overview.documents(project_for(repo, tmp_path))]

    assert "docs/plans/atalho.md" not in paths


def test_read_document_returns_the_body_without_front_matter(repo: Path, tmp_path: Path):
    body = overview.read_document(project_for(repo, tmp_path), "docs/plans/unidades/ut-1.md")

    assert body == "# ignorado\n"


def test_read_document_without_front_matter_returns_the_whole_text(repo: Path, tmp_path: Path):
    assert overview.read_document(project_for(repo, tmp_path), "docs/plans/roadmap.md") == (
        "# Roteiro\n\ncorpo\n"
    )


@pytest.mark.parametrize("path", ["../fora.md", "docs/../../fora.md"])
def test_read_document_refuses_parent_traversal(repo: Path, tmp_path: Path, path: str):
    write(tmp_path / "fora.md", "# fora\n")

    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(repo, tmp_path), path)

    assert info.value.code == "DOC_OUTSIDE_REPO"


def test_read_document_refuses_an_absolute_path_outside_the_repo(repo: Path, tmp_path: Path):
    outside = write(tmp_path / "fora.md", "# fora\n")

    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(repo, tmp_path), str(outside))

    assert info.value.code == "DOC_OUTSIDE_REPO"


def test_read_document_refuses_a_symlink_that_escapes(repo: Path, tmp_path: Path):
    outside = write(tmp_path / "fora.md", "# fora\n")
    os.symlink(outside, repo / "docs/plans/atalho.md")

    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(repo, tmp_path), "docs/plans/atalho.md")

    assert info.value.code == "DOC_OUTSIDE_REPO"


def test_read_document_size_cap_refuses_only_above_one_megabyte(repo: Path, tmp_path: Path):
    limit = 1024 * 1024
    write(repo / "docs/plans/no-limite.md", "a" * limit)
    write(repo / "docs/plans/acima.md", "a" * (limit + 1))
    project = project_for(repo, tmp_path)

    assert len(overview.read_document(project, "docs/plans/no-limite.md")) == limit

    with pytest.raises(BifrostError) as info:
        overview.read_document(project, "docs/plans/acima.md")
    assert info.value.code == "DOC_TOO_LARGE"


def test_read_document_refuses_bytes_that_are_not_utf8(repo: Path, tmp_path: Path):
    (repo / "docs/plans/binario.md").write_bytes(b"\xff\xfe\x00bad")

    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(repo, tmp_path), "docs/plans/binario.md")

    assert info.value.code == "DOC_NOT_UTF8"


def test_read_document_missing_file_is_a_bifrost_error(repo: Path, tmp_path: Path):
    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(repo, tmp_path), "docs/plans/nao-existe.md")

    assert info.value.code == "DOC_NOT_FOUND"


def test_read_document_repo_unknown(tmp_path: Path):
    with pytest.raises(BifrostError) as info:
        overview.read_document(project_for(None, tmp_path), "docs/plans/roadmap.md")

    assert info.value.code == "REPO_UNKNOWN"


def test_reading_and_listing_write_nothing(repo: Path, tmp_path: Path):
    project = project_for(repo, tmp_path)
    before = tree_snapshot(tmp_path)

    overview.documents(project)
    overview.read_document(project, "docs/plans/roadmap.md")

    assert tree_snapshot(tmp_path) == before
    assert not (repo / ".bifrost").exists()
