"""`bifrost.evidence`: skipped tests and changed check settings, read from `git diff` text."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from bifrost.evidence import scan_diff
from tests.conftest import commit_file, git

FLAGS = ("-M", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")


def diff(repo: Path) -> str:
    """The raw diff of the last commit (`conftest.git` strips it, which cuts context lines)."""
    r = subprocess.run(
        ["git", "-C", str(repo), "diff", *FLAGS, "HEAD~1", "HEAD"],
        capture_output=True, check=True,
    )  # fmt: skip
    return r.stdout.decode("utf-8", "replace")


def change(repo: Path, name: str, before: str | None, after: str) -> str:
    if before is not None:
        commit_file(repo, name, before)
    commit_file(repo, name, after)
    return diff(repo)


def skips(text: str) -> list[tuple[str, int, str]]:
    return [(e["file"], e["line"], e["kind"]) for e in scan_diff(text).get("added_skips", [])]


def settings(text: str) -> list[tuple[str, int, str, str]]:
    found: list[dict[str, Any]] = scan_diff(text).get("check_changes", [])
    return [(e["file"], e["line"], e["side"], e["text"]) for e in found]


# ── skip markers ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "line", "kind"),
    [
        ("t.py", "@pytest.mark.skip", "mark.skip"),
        ("t.py", "@pytest.mark.skipif(x, reason='y')", "mark.skipif"),
        ("t.py", "@pytest.mark.xfail", "mark.xfail"),
        ("t.py", "pytestmark = pytest.mark.skip", "mark.skip"),
        ("t.py", "    pytest.skip('later')", "pytest.skip("),
        ("t.py", "yaml = pytest.importorskip('yaml')", "pytest.importorskip("),
        ("t.py", "@unittest.skipUnless(x, 'y')", "unittest.skipUnless"),
        ("t.py", "@expectedFailure", "@expectedFailure"),
        ("t.py", "    self.skipTest('no')", ".skipTest("),
        ("t.py", "    raise SkipTest", "raise SkipTest"),
        ("a.test.ts", "it.skip('x', () => {})", "it.skip"),
        ("a.test.js", "describe.only('x', f)", "describe.only"),
        ("a.test.tsx", "test.concurrent.todo('x')", "test.concurrent.todo"),
        ("a.test.js", "xit('x', f)", "xit("),
        ("a.test.js", "  fdescribe('x', f)", "fdescribe("),
        ("a.test.js", "it.skipIf(ci)('x', f)", "it.skipIf"),
        ("ATest.java", "  @Disabled(\"flaky\")", "@Disabled"),
        ("ATest.kt", "@Ignore", "@Ignore"),
    ],
)
def test_each_marker_family_is_reported_with_file_and_line(repo, name, line, kind):
    text = change(repo, name, "a\nb\n", f"a\n{line}\nb\n")
    assert skips(text) == [(name, 2, kind)]


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("t.py", "x = '@pytest.mark.skip'"),
        ("t.py", "# @pytest.mark.skip"),
        ("t.py", '"""Use pytest.skip( to skip."""'),
        ("t.py", '    """Never call pytest.skip( here.'),
        ("a.test.js", "const s = `it.skip('x')`"),
        ("a.test.js", "// xit('x', f)"),
        ("a.test.js", "profit(1); model.fit(x)"),
        ("NOTES.md", "@pytest.mark.skip"),
    ],
)
def test_a_marker_inside_a_string_a_comment_or_a_document_is_not_reported(repo, name, line):
    assert scan_diff(change(repo, name, "a\n", f"a\n{line}\n")) == {}


SKIPPED = "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    pass\n"


def test_an_existing_skip_is_not_reported(repo):
    assert skips(change(repo, "t.py", SKIPPED, SKIPPED + "\nX = 1\n")) == []


def test_a_removed_skip_is_not_reported(repo):
    after = SKIPPED.replace("@pytest.mark.skip\n", "")
    assert scan_diff(change(repo, "t.py", SKIPPED, after)) == {}


def test_a_reindented_or_moved_skip_is_not_reported(repo):
    body = "@pytest.mark.skip\ndef test_a():\n    pass\n"
    other = "".join(f"def test_{i}():\n    pass\n" for i in range(6))
    assert skips(change(repo, "t.py", body + other, other + body)) == []
    indented = "class TestA:\n" + "".join(f"    {x}\n" for x in body.splitlines())
    assert skips(change(repo, "u.py", body, indented)) == []


def test_a_skip_moved_to_another_test_is_reported(repo):
    before = "@pytest.mark.skip\ndef test_a():\n    pass\n\n\ndef test_b():\n    pass\n"
    after = "def test_a():\n    pass\n\n\n@pytest.mark.skip\ndef test_b():\n    pass\n"
    assert skips(change(repo, "t.py", before, after)) == [("t.py", 5, "mark.skip")]


def test_a_changed_skip_condition_is_reported(repo):
    before = "@pytest.mark.skipif(a, reason='r')\ndef test_a():\n    pass\n"
    assert skips(change(repo, "t.py", before, before.replace("(a,", "(True,"))) == [
        ("t.py", 1, "mark.skipif")
    ]


# ── check settings ───────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "ruff.toml", ".ruff.toml", "pytest.ini", "mypy.ini", ".flake8", "pyrightconfig.json",
        "web/tsconfig.build.json", ".eslintrc.json", "eslint.config.mjs", "jest.config.ts",
        "vitest.config.ts", ".coveragerc", ".bifrost/config.toml",
    ],
)  # fmt: skip
def test_a_dedicated_settings_file_reports_every_changed_line(repo, name):
    text = change(repo, name, "a\nstrict = true\n", "a\nstrict = false\n")
    assert settings(text) == [
        (name, 2, "removed", "strict = true"),
        (name, 2, "added", "strict = false"),
    ]


@pytest.mark.parametrize(("after", "said"), [(None, "deleted"), ("docs/x.txt", "renamed to")])
def test_a_deleted_or_renamed_settings_file_is_reported(repo, after, said):
    commit_file(repo, "ruff.toml", "line-length = 100\n")
    if after is None:
        git(repo, "rm", "-q", "ruff.toml")
    else:
        (repo / "docs").mkdir()
        git(repo, "mv", "ruff.toml", after)
    git(repo, "commit", "-q", "-m", "gone")
    ((file, line, side, text),) = settings(diff(repo))
    assert (file, line, side) == ("ruff.toml", 0, "removed") and text.startswith(said)


PYPROJECT = """[project]
name = "x"
version = "1"
dependencies = [
    "a>=1",
]

[tool.ruff.lint]
select = ["E"]
ignore = [
    "B1",
]
"""


def test_a_shared_file_reports_only_its_check_sections(repo):
    after = PYPROJECT.replace('version = "1"', 'version = "2"').replace("a>=1", "a>=2")
    after = after.replace('    "B1",', '    "B1",\n    "E501",')
    text = change(repo, "pyproject.toml", PYPROJECT, after)
    assert settings(text) == [("pyproject.toml", 12, "added", '"E501",')]


def test_a_known_key_counts_when_the_section_is_out_of_the_hunk(repo):
    filler = "".join(f"k{i} = {i}\n" for i in range(10))
    before = f"[tool.ruff]\n{filler}line-length = 100\n"
    text = change(repo, "pyproject.toml", before, before.replace("= 100", "= 200"))
    assert [s[2:] for s in settings(text)] == [
        ("removed", "line-length = 100"),
        ("added", "line-length = 200"),
    ]


def test_package_json_reports_scripts_not_dependency_bumps(repo):
    before = '{\n  "scripts": {"a": "b"},\n  "test": "jest",\n  "jest": "^28.0.0"\n}\n'
    after = before.replace('"test": "jest"', '"test": "jest || true"').replace("^28", "^29")
    assert [s[2:] for s in settings(change(repo, "package.json", before, after))] == [
        ("removed", '"test": "jest",'),
        ("added", '"test": "jest || true",'),
    ]


# ── what must not break the reading ──────────────────────────────────────────────────────────


def test_paths_with_spaces_and_accents(repo):
    name = "pasta nova/teste ç.py"
    assert skips(change(repo, name, "a\n", "a\n@pytest.mark.skip\n")) == [(name, 2, "mark.skip")]


def test_a_rename_with_a_change_uses_the_new_path(repo):
    body = "".join(f"x{i} = {i}\n" for i in range(20))
    commit_file(repo, "old.py", body)
    git(repo, "mv", "old.py", "new.py")
    (repo / "new.py").write_text(body + "pytest.skip('x')\n")
    git(repo, "commit", "-q", "-am", "rename")
    assert skips(diff(repo)) == [("new.py", 21, "pytest.skip(")]


def test_binary_files_mode_changes_and_missing_newlines(repo):
    (repo / "blob.py").write_bytes(b"\x00\x01pytest.skip(")
    (repo / "run.py").write_text("a")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one")
    (repo / "blob.py").write_bytes(b"\x00\x02pytest.skip(")
    (repo / "run.py").chmod(0o755)
    git(repo, "commit", "-q", "-am", "two")
    assert scan_diff(diff(repo)) == {}
    commit_file(repo, "run.py", "a\npytest.skip('x')")
    assert skips(diff(repo)) == [("run.py", 2, "pytest.skip(")]


def test_added_text_that_looks_like_a_header_stays_a_line(repo):
    after = "a\n++ b/other.py\npytest.skip('x')\n\x0c\u2028\npytest.skip('y')\n"
    assert [s[:2] for s in skips(change(repo, "t.py", "a\n", after))] == [("t.py", 3), ("t.py", 5)]


def test_an_empty_diff_says_nothing():
    assert scan_diff("") == {}


def test_a_settings_file_renamed_and_loosened_reports_both(repo):
    body = "".join(f"a{i} = 1\n" for i in range(20))
    commit_file(repo, "ruff.toml", body)
    git(repo, "mv", "ruff.toml", ".ruff.toml")
    (repo / ".ruff.toml").write_text(body + "preview = false\n")
    git(repo, "commit", "-q", "-am", "rename")
    assert settings(diff(repo)) == [
        ("ruff.toml", 0, "removed", "renamed to .ruff.toml"),
        (".ruff.toml", 21, "added", "preview = false"),
    ]


def two_tests(first: str, second: str) -> str:
    return f"def test_a():\n{first}    pass\n\n\ndef test_b():\n{second}    pass\n"


@pytest.mark.parametrize("call", ["pytest.skip('x')", "self.skipTest('x')", "raise SkipTest"])
def test_a_body_skip_that_jumps_to_another_test_is_reported(repo, call):
    line = f"    {call}\n"
    text = change(repo, "t.py", two_tests(line, ""), two_tests("", line))
    assert [s[:2] for s in skips(text)] == [("t.py", 6)]


def test_a_multiline_decorator_that_jumps_to_another_test_is_reported(repo):
    mark = "@pytest.mark.skipif(\n    COND,\n    reason='r',\n)\n"
    plain_a, plain_b = "def test_a():\n    pass\n", "def test_b():\n    pass\n"
    before = f"{mark}{plain_a}\n\n{plain_b}"
    after = f"{plain_a}\n\n{mark}{plain_b}"
    assert [s[2] for s in skips(change(repo, "t.py", before, after))] == ["mark.skipif"]


def test_a_js_skip_with_the_title_on_the_next_line_is_told_apart(repo):
    before = "it.skip(\n  'a', f)\nit(\n  'b', f)\n"
    after = "it(\n  'a', f)\nit.skip(\n  'b', f)\n"
    assert [s[2] for s in skips(change(repo, "a.test.js", before, after))] == ["it.skip"]


@pytest.mark.parametrize(
    "line",
    [
        "@pytest.mark.skip(reason='{}')",
        "@unittest.skip(reason='{}')",
        "@pytest.mark.skipif(x, reason='{}')",
        "@pytest.mark.skip('{}')",
    ],
)
def test_a_new_reason_on_an_existing_skip_is_not_reported(repo, line):
    before = f"{line.format('a')}\ndef test_a():\n    pass\n"
    after = f"{line.format('b')}\ndef test_a():\n    pass\n"
    assert skips(change(repo, "t.py", before, after)) == []


def test_another_module_in_importorskip_is_reported(repo):
    before = "yaml = pytest.importorskip('yaml')\n"
    assert len(skips(change(repo, "t.py", before, before.replace("('yaml", "('toml")))) == 1


def test_a_file_renamed_into_a_settings_name_is_reported(repo):
    commit_file(repo, "ruff.toml.off", "line-length = 200\n")
    git(repo, "mv", "ruff.toml.off", "ruff.toml")
    git(repo, "commit", "-q", "-m", "on")
    assert settings(diff(repo)) == [("ruff.toml", 0, "added", "renamed from ruff.toml.off")]


def test_a_lowered_coverage_threshold_in_package_json_is_reported(repo):
    before = '{\n  "coverageThreshold": {\n    "branches": 80\n  }\n}\n'
    text = change(repo, "package.json", before, before.replace("80", "10"))
    assert [s[2:] for s in settings(text)] == [
        ("removed", '"branches": 80'),
        ("added", '"branches": 10'),
    ]
