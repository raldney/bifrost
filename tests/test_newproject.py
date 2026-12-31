"""`bifrost new`: a project from a task, in one step (module and CLI)."""

import json
from pathlib import Path

import pytest

from bifrost import cli, core, newproject
from bifrost import config as config_module
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git


def phases(db: Path) -> list[tuple[str, str, str]]:
    con = core.open_db(db)
    try:
        rows = con.execute("SELECT id, title, base_branch FROM phases ORDER BY id").fetchall()
        return [(r["id"], r["title"], r["base_branch"]) for r in rows]
    finally:
        con.close()


def test_a_bare_repository_becomes_a_project_with_the_task_in_its_queue(repo: Path, tmp_path: Path):
    created = newproject.create(
        repo, title='Add "login"', task="Build it.\nValidate the e-mail.", state_root=tmp_path / "s"
    )

    assert created.repo == repo
    assert created.base_branch == "main"  # the branch the repository is on
    assert created.unit == "projeto-1"
    assert created.db == tmp_path / "s" / created.project / "state.db"
    assert phases(created.db) == [("projeto-1", 'Add "login"', "main")]
    names = sorted(str(path.relative_to(repo)) for path in created.written)
    assert names == [
        ".bifrost/config.toml",
        ".gitignore",
        "docs/plans/units/_common.md",
        "docs/plans/units/ut-1.md",
    ]
    text = created.unit_file.read_text()
    assert 'title = "Add \\"login\\""' in text and 'touches = ["**"]' in text
    assert text.endswith("## Task\n\nBuild it.\nValidate the e-mail.\n")
    # exactly those files were committed, and nothing was pushed
    assert created.committed and created.warnings == ()
    assert git(repo, "status", "--porcelain") == ""
    assert git(repo, "log", "-1", "--format=%s") == "chore(bifrost): add the unit projeto-1"
    assert git(repo, "rev-parse", "origin/main") != git(repo, "rev-parse", "main")


def test_a_second_task_adds_a_unit_and_keeps_the_first(repo: Path, tmp_path: Path):
    first = newproject.create(repo, title="One", task="a", state_root=tmp_path / "s")
    second = newproject.create(
        repo, title="Two", task="b", touches=("src/**", "x.py"), state_root=tmp_path / "s"
    )

    assert (first.unit, second.unit) == ("projeto-1", "projeto-2")
    assert [path.name for path in second.written] == ["ut-2.md"]  # config and rules were there
    assert 'touches = ["src/**", "x.py"]' in second.unit_file.read_text()
    assert [row[0] for row in phases(second.db)] == ["projeto-1", "projeto-2"]


def test_the_owners_other_changes_are_not_committed(repo: Path, tmp_path: Path):
    (repo / "README.md").write_text("edited by the owner\n")
    (repo / "draft.txt").write_text("not ours\n")

    created = newproject.create(repo, title="One", task="a", state_root=tmp_path / "s")

    assert created.committed
    left = [line.split()[-1] for line in git(repo, "status", "--porcelain").splitlines()]
    assert left == ["README.md", "draft.txt"]  # still uncommitted, both of them
    assert "README.md" not in git(repo, "show", "--stat", "--format=", "HEAD")


def test_no_commit_leaves_the_files_in_the_working_tree(repo: Path, tmp_path: Path):
    created = newproject.create(
        repo, title="One", task="a", commit=False, state_root=tmp_path / "s"
    )
    assert not created.committed
    assert "?? docs/" in git(repo, "status", "--porcelain")
    assert phases(created.db)  # the queue has it all the same


def test_an_unpublished_base_branch_and_a_missing_origin_are_warnings(repo: Path, tmp_path: Path):
    git(repo, "checkout", "-q", "-b", "local-only")
    created = newproject.create(repo, title="One", task="a", state_root=tmp_path / "s")
    assert created.base_branch == "local-only"
    assert any("origin has no branch 'local-only'" in w for w in created.warnings)

    git(repo, "remote", "remove", "origin")
    again = newproject.create(repo, title="Two", task="b", state_root=tmp_path / "s")
    assert any("no `origin`" in w for w in again.warnings)


def test_the_existing_units_folder_and_its_ids_are_respected(repo: Path, tmp_path: Path):
    units = repo / "docs" / "plans" / "unidades"
    units.mkdir(parents=True)
    (units / "ut-1.md").write_text('+++\nid = "projeto-1"\ntitle = "Old"\n+++\n\n# Old\n')
    commit_file(repo, "docs/plans/unidades/_common.md", "# rules\n")

    created = newproject.create(repo, title="New", task="a", state_root=tmp_path / "s")

    assert created.unit_file == units / "ut-2.md"
    assert created.unit == "projeto-2"
    assert [path.name for path in created.written if path.parent == units] == ["ut-2.md"]


@pytest.mark.parametrize(
    ("title", "task", "said"),
    [("", "x", "title is required"), ("x", "  ", "task description is required")],
)
def test_a_missing_title_or_task_is_refused_before_anything_is_written(
    repo: Path, tmp_path: Path, title: str, task: str, said: str
):
    with pytest.raises(BifrostError, match=said):
        newproject.create(repo, title=title, task=task, state_root=tmp_path / "s")
    assert not (repo / config_module.FILE).exists()


def test_a_directory_that_is_not_a_repository_is_refused(tmp_path: Path):
    assert "not a directory" in (newproject.problem(str(tmp_path / "no"), "t", "x") or "")
    assert "not a git repository" in (newproject.problem(str(tmp_path), "t", "x") or "")
    assert newproject.problem("", "t", "x") == "the directory is required"


def test_touches_typed_in_one_line():
    assert newproject.parse_touches("src/**, tests/** x.py") == ("src/**", "tests/**", "x.py")
    assert newproject.parse_touches("  ") == ("**",)


def test_the_command_line_is_the_one_that_does_the_same(repo: Path):
    line = newproject.command_line(str(repo), "A title", "do it", "", "")
    assert line == f'bifrost --repo {repo} new "A title" --task "do it"'
    full = newproject.command_line(str(repo), "T", "x", "integ", "src/**")
    assert full.endswith('--task "x" --base-branch integ --touches "src/**"')


def test_cli_new_prints_the_result_and_uses_the_repository_given(
    repo: Path, capsys: pytest.CaptureFixture[str]
):
    code = cli.main(
        ["--repo", str(repo), "new", "From the CLI", "--task", "do it", "--base-branch", "integ"]
    )
    shown = json.loads(capsys.readouterr().out)

    assert code == 0
    assert (shown["unit"], shown["base_branch"], shown["committed"]) == ("projeto-1", "integ", True)
    assert phases(core.state_path(repo)) == [("projeto-1", "From the CLI", "integ")]


def test_cli_new_outside_a_repository_fails_with_the_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    assert cli.main(["--repo", str(tmp_path), "new", "x", "--task", "y"]) != 0
    assert "not a git repository" in capsys.readouterr().err
