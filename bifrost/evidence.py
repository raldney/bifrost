"""What a change does to the tests and checks that judge it: skip markers it adds and lint, type
and test settings it touches. Pure functions over the text of `git diff`; they inform the
reviewer and refuse nothing.

The diff is expected from `git diff -M --no-color --no-ext-diff --src-prefix=a/ --dst-prefix=b/`
(combined diffs of a merge are not read).

Limits, on purpose:
- strings and comments are blanked one line at a time. A hunk does not show whether it starts
  inside a multi-line string, so a marker written in one may be reported;
- in `pyproject.toml`, `setup.cfg`, `tox.ini` and `package.json`, a section header outside the
  hunk is unknown: only well-known keys count then, and an item of a list whose key is also
  outside the hunk is missed. The same goes for a `package.json` rule nested under
  `eslintConfig` or `jest`: its own key decides;
- a condition changed on its own line inside a multi-line `skipif(` is not seen;
- a skipped test moved to another file is reported as added;
- inline suppressions (`# noqa`, `# type: ignore`, `eslint-disable`) are not looked for.
"""

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

_TEXT_LIMIT = 200


@dataclass(frozen=True)
class _Line:
    side: str  # "added", "removed" or "context"
    number: int  # in the new file; in the old one for a removed line
    text: str


@dataclass
class _File:
    old: str | None = None
    new: str | None = None
    renamed: bool = False
    hunks: list[list[_Line]] = field(default_factory=list[list[_Line]])

    @property
    def path(self) -> str:
        return self.new or self.old or ""


# ── reading the diff ─────────────────────────────────────────────────────────────────────────

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ESCAPE = re.compile(rb"\\([0-7]{3}|.)")
_ESCAPES = {b"t": b"\t", b"n": b"\n", b"r": b"\r"}


def _unescape(m: re.Match[bytes]) -> bytes:
    code = m.group(1)
    return bytes([int(code, 8)]) if len(code) == 3 else _ESCAPES.get(code, code)


def _path(raw: str, prefix: str = "") -> str | None:
    """A path as git writes it: C-quoted (octal bytes) when accented, followed by a tab in a
    `---`/`+++` line when it has spaces."""
    raw = raw.rstrip("\t")
    if raw.startswith('"'):
        raw = _ESCAPE.sub(_unescape, raw[1:-1].encode()).decode("utf-8", "replace")
    return None if raw == "/dev/null" else raw.removeprefix(prefix)


def _header(current: _File, line: str) -> None:
    if line.startswith("--- "):
        current.old = _path(line[4:], "a/")
    elif line.startswith("+++ "):
        current.new = _path(line[4:], "b/")
    elif line.startswith("rename from "):
        current.old, current.renamed = _path(line[12:]), True
    elif line.startswith("rename to "):
        current.new = _path(line[10:])


def _hunk(header: re.Match[str], lines: Iterator[str]) -> list[_Line]:
    """Consumes exactly the lines the `@@` header counts, so content that looks like a header
    (`++ x` added reads `+++ x`) stays content."""
    old, old_left = int(header[1]), int(header[2] or 1)
    new, new_left = int(header[3]), int(header[4] or 1)
    hunk: list[_Line] = []
    while old_left > 0 or new_left > 0:
        line = next(lines, None)
        if line is None:
            break
        mark, text = line[:1], line[1:].removesuffix("\r")
        if mark == "\\":  # "No newline at end of file"
            continue
        if mark == "-":
            hunk.append(_Line("removed", old, text))
        else:
            hunk.append(_Line("added" if mark == "+" else "context", new, text))
        if mark != "+":
            old, old_left = old + 1, old_left - 1
        if mark != "-":
            new, new_left = new + 1, new_left - 1
    return hunk


def _files(diff: str) -> list[_File]:
    files: list[_File] = []
    lines = iter(diff.split("\n"))  # not splitlines(): a form feed is content, not a new line
    for line in lines:
        if line.startswith("diff --git "):
            files.append(_File())
        elif files:
            if m := _HUNK.match(line):
                files[-1].hunks.append(_hunk(m, lines))
            else:
                _header(files[-1], line)
    return files


# ── skip markers ─────────────────────────────────────────────────────────────────────────────

_PYTHON = (
    r"\bmark\.(?:skipif|skip|xfail)\b",
    r"\bpytest\.(?:skip|xfail|importorskip)\s*\(",
    r"\bunittest\.(?:skipIf|skipUnless|skip|expectedFailure)\b",
    r"^\s*@(?:skipIf|skipUnless|skip|expectedFailure)\b",
    r"\.skipTest\s*\(",
    r"\braise\s+(?:unittest\.)?SkipTest\b",
)
# `.only`, `fit` and `fdescribe` turn every other test off
_JAVASCRIPT = (
    r"\b(?:it|test|describe|suite|bench)(?:\.\w+)*\.(?:skipIf|skip|todo|runIf|fixme|only)\b",
    r"(?<![\w.])(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(",
)
_JVM = (r"@(?:Disabled\w*|Ignore)\b",)

_PY_BLANK = re.compile(
    r"""(?:\"\"\"|''').*?(?:\"\"\"|'''|$)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\#.*"""
)
_C_BLANK = re.compile(
    r"""`(?:\\.|[^`\\])*`|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|//.*|/\*.*?(?:\*/|$)"""
)


@dataclass(frozen=True)
class _Language:
    blank: re.Pattern[str]
    markers: tuple[re.Pattern[str], ...]


def _language(blank: re.Pattern[str], markers: tuple[str, ...]) -> _Language:
    return _Language(blank, tuple(re.compile(m) for m in markers))


_LANGUAGES = {
    **dict.fromkeys((".py",), _language(_PY_BLANK, _PYTHON)),
    **dict.fromkeys(
        (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"), _language(_C_BLANK, _JAVASCRIPT)
    ),
    **dict.fromkeys((".java", ".kt"), _language(_C_BLANK, _JVM)),
}


_DEFINITION = re.compile(r"(?:async\s+)?def\s|class\s")
_CONDITIONAL = re.compile(r"skipif|skipIf|skipUnless|xfail|importorskip")
_REASON = re.compile(r""",?\s*\breason\s*=\s*(?:"[^"]*"|'[^']*')""")


def _target(lines: list[_Line], i: int, python: bool, hunk: int) -> str:
    """What the marker at `i` applies to: it tells a moved test from a skip that jumped to
    another one."""
    text = lines[i].text.strip()
    after = (x.text.strip() for x in lines[i + 1 :])
    if text.startswith("@"):
        if python:
            return next((x for x in after if _DEFINITION.match(x)), "")
        return next((x for x in after if x and not x.startswith("@")), "")
    if python:  # a call in a body: the function around it
        before = (x.text.strip() for x in reversed(lines[:i]))
        return next((x for x in before if _DEFINITION.match(x)), f"hunk {hunk}")
    return next(after, "") if text.endswith("(") else ""  # the title is on the next line


def _identity(text: str, kind: str, python: bool) -> str:
    """What has to match for two markers to be the same one. In Python the reason is not part of
    it: an unconditional skip is its kind, a conditional one its line without `reason=`."""
    if not python:
        return text
    return _REASON.sub("", text) if _CONDITIONAL.search(kind) else kind


def _marked(file: _File, language: _Language, side: str) -> Iterator[tuple[str, str, _Line]]:
    """The markers on `side`, each with what identifies it."""
    python = language is _LANGUAGES[".py"]
    for number, hunk in enumerate(file.hunks):
        lines = [x for x in hunk if x.side in (side, "context")]
        for i, line in enumerate(lines):
            if line.side != side:
                continue
            code = language.blank.sub("", line.text)
            found = next((m for p in language.markers if (m := p.search(code))), None)
            if found:
                kind = found[0].strip()
                identity = _identity(line.text.strip(), kind, python)
                yield f"{identity}\n{_target(lines, i, python, number)}", kind, line


def _added_skips(file: _File) -> Iterator[dict[str, Any]]:
    language = _LANGUAGES.get(PurePosixPath(file.path).suffix)
    if language is None:
        return
    # a skip that only moved or was reindented shows on both sides: those cancel, one for one
    before = Counter(key for key, _, _ in _marked(file, language, "removed"))
    for key, kind, line in _marked(file, language, "added"):
        if before[key]:
            before[key] -= 1
            continue
        yield _entry(file.path, line, kind)


# ── check settings ───────────────────────────────────────────────────────────────────────────

_DEDICATED = re.compile(
    r"\.?ruff\.toml|pytest\.ini|\.?mypy\.ini|\.flake8|\.?pylintrc|pyrightconfig\.json"
    r"|tsconfig[\w.-]*\.json|\.eslintrc[\w.]*|\.eslintignore|eslint\.config\.\w+"
    r"|jest\.config\.\w+|vitest\.(?:config|workspace)\.\w+|\.coveragerc|biome\.jsonc?"
)
_SHARED = frozenset({"pyproject.toml", "setup.cfg", "tox.ini", "package.json"})
_SECTION = re.compile(r"\s*\[\[?\s*([^\]=,\"']+?)\s*\]\]?\s*(?:#.*)?$")
_CHECK_SECTION = re.compile(
    r"(?:tool[.:])?(?:ruff|pytest|pyright|basedpyright|mypy|coverage|pylint|flake8)\b|testenv"
)
_KEY = re.compile(r"\s*\"?([\w:.-]+)\"?\s*[=:]")
_CHECK_KEY = re.compile(
    r"(?:extend-)?(?:select|ignore|exclude)|(?:extend-)?per-file-ignores|addopts|testpaths"
    r"|norecursedirs|filterwarnings|python_files|strict|typeCheckingMode|report[A-Z]\w+"
    r"|max-complexity|max-line-length|line-length|max-args|fail_under|disallow_\w+"
    r"|ignore_errors|ignore_missing_imports"
)
_JSON_KEY = re.compile(
    r"(?:test|lint|type-?check|coverage)(?::[\w-]+)?|jest|vitest|eslintConfig|eslintIgnore"
    r"|testMatch|testPathIgnorePatterns|coverageThreshold|branches|functions|lines|statements"
)
_VERSION = re.compile(r":\s*\"(?:workspace:|npm:)?[\^~<>=v ]*\d")  # a dependency, not a setting


def _entry(path: str, line: _Line, kind: str) -> dict[str, Any]:
    text = line.text.strip()[:_TEXT_LIMIT]
    return {"file": path, "line": line.number, "kind": kind, "text": text}


def _setting(path: str, line: _Line, side: str) -> dict[str, Any]:
    return {**_entry(path, line, "line"), "side": side}


def _is_dedicated(path: str) -> bool:
    name = PurePosixPath(path).name
    return path == ".bifrost/config.toml" or _DEDICATED.fullmatch(name) is not None


def _says_something(text: str) -> bool:
    return bool(text.strip()) and not text.lstrip().startswith(("#", "//"))


def _counts(name: str, text: str, section: str | None, key: str | None) -> bool:
    """Whether a changed line of a shared file is a check setting."""
    if name == "package.json":
        return bool(key and _JSON_KEY.fullmatch(key)) and not _VERSION.search(text)
    if section is not None:
        return _CHECK_SECTION.match(section) is not None
    return bool(key and _CHECK_KEY.fullmatch(key))


def _shared_changes(file: _File, name: str, side: str) -> Iterator[dict[str, Any]]:
    for hunk in file.hunks:
        section: str | None = None
        key: str | None = None
        for line in hunk:
            if line.side not in (side, "context"):
                continue
            if name != "package.json" and (header := _SECTION.match(line.text)):
                section, key = header[1].strip("\"'"), None
            elif found := _KEY.match(line.text):
                key = found[1]
            changed = line.side == side and _says_something(line.text)
            if changed and _counts(name, line.text, section, key):
                yield _setting(file.path, line, side)


def _gone(file: _File) -> dict[str, Any] | None:
    """A dedicated settings file that left its place, or a file that became one."""
    old, new = file.old, file.new
    if not old or (new and not file.renamed):
        return None
    if _is_dedicated(old):
        said = f"renamed to {new}" if new else "deleted"
        return {"file": old, "line": 0, "kind": "file", "text": said, "side": "removed"}
    if new and _is_dedicated(new):  # a settings file switched on by its new name
        said = f"renamed from {old}"
        return {"file": new, "line": 0, "kind": "file", "text": said, "side": "added"}
    return None


def _changed_lines(file: _File) -> list[dict[str, Any]]:
    name = PurePosixPath(file.path).name
    if _is_dedicated(file.path):
        found = [
            _setting(file.path, x, x.side)
            for hunk in file.hunks
            for x in hunk
            if x.side != "context" and _says_something(x.text)
        ]
    elif name in _SHARED:
        found = [*_shared_changes(file, name, "removed"), *_shared_changes(file, name, "added")]
    else:
        return []
    return sorted(found, key=lambda e: (e["line"], e["side"] != "removed"))


def _check_changes(file: _File) -> list[dict[str, Any]]:
    gone = _gone(file)
    if gone is None:
        return _changed_lines(file)
    # a renamed file may also be edited; a deleted one is said once, not line by line
    return [gone, *_changed_lines(file)] if file.renamed else [gone]


def scan_diff(diff: str) -> dict[str, list[dict[str, Any]]]:
    """`added_skips`: skip markers the change adds. `check_changes`: changed lines of lint, type
    and test settings, on either side (removing `strict` loosens as much as adding an ignore),
    without judging the direction. Each entry has `file`, `line` (in the new file; in the old one
    when `side` is "removed"; 0 for a whole file), `kind` and `text`. Empty keys are left out."""
    files = _files(diff)
    found = {
        "added_skips": [e for f in files for e in _added_skips(f)],
        "check_changes": [e for f in files for e in _check_changes(f)],
    }
    return {k: v for k, v in found.items() if v}
