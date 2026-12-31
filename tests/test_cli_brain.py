"""brain-4: `bifrost brain ...` subcommands and the doctor's brain checks."""

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bifrost import brain, cli
from bifrost.brain import cli as brain_cli
from bifrost.brain import git as brain_git
from bifrost.errors import BifrostError
from tests.conftest import git
from tests.test_brain import make_repo, write_user_config


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    return tmp_path / "vault"


@pytest.fixture
def plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory with no .git, as the current directory."""
    where = tmp_path / "plain"
    where.mkdir()
    monkeypatch.chdir(where)
    return where


@pytest.fixture
def ready(vault: Path, plain: Path) -> Path:
    """A configured, initialised vault; the cwd is outside any git repository."""
    assert cli.main(["brain", "init", str(vault)]) == 0
    return vault


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(["brain", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def code_raised(*argv: str) -> str:
    """The BifrostError code of a `brain` command (main would turn it into exit code 1)."""
    args = cli.build_parser().parse_args(["brain", *argv])
    with pytest.raises(BifrostError) as exc:
        cli._NO_DB["brain"](args)  # pyright: ignore[reportPrivateUsage]
    return exc.value.code


def state_dirs() -> list[Path]:
    home = Path(os.environ["HOME"])
    return [p for p in (home / ".local" / "state" / "bifrost",) if p.exists()]


def notes(vault: Path, where: str) -> list[Path]:
    return sorted((vault / where).rglob("*.md"))


# ---------------------------------------------------------------- init / no git / no state


def test_init_works_without_git_and_prints_vault_and_config(
    vault: Path, plain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "init", str(vault))
    assert code == 0
    assert (vault / ".git").exists() and (vault / "inbox").is_dir()
    assert str(vault) in out and "config.toml" in out
    assert str(vault) in brain_cfg_text()
    assert state_dirs() == []


def brain_cfg_text() -> str:
    from bifrost.brain.config import user_config_path

    return user_config_path().read_text()


def test_search_all_digest_reindex_work_without_git_and_create_no_state(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(capsys, "log", "quick thought about caching")[0] == 0
    code, out, _ = run(capsys, "search", "caching", "--all")
    assert code == 0 and "quick thought about caching" in out
    code, out, _ = run(capsys, "digest")
    assert code == 0 and "quick thought" in out
    code, out, _ = run(capsys, "reindex")
    assert code == 0 and "indexed=" in out and "unchanged=" in out
    assert state_dirs() == []


def test_digest_outside_a_repo_spans_every_project(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "--project", "alpha", "in alpha")
    run(capsys, "log", "in the inbox")
    _, out, _ = run(capsys, "digest")
    assert "in alpha" in out and "in the inbox" in out
    _, out, _ = run(capsys, "digest", "--project", "alpha")
    assert "in alpha" in out and "in the inbox" not in out


# ---------------------------------------------------------------- log


def test_log_outside_a_repo_routes_note_to_inbox(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "log", "quick thought")
    assert code == 0
    found = notes(ready, "inbox")
    assert len(found) == 1 and "inbox/" in out
    text = found[0].read_text()
    assert 'kind: "note"' in text and "quick thought" in text and 'source: "cli"' in text
    assert notes(ready, "projects") == []


def test_log_inside_a_repo_routes_to_the_project(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_repo(tmp_path / "myproj"))
    code, _, _ = run(capsys, "log", "quick thought")
    assert code == 0
    found = notes(ready, "projects/myproj")
    assert [p for p in found if p.stem != "myproj"] and notes(ready, "inbox") == []


def test_log_decision_outside_a_repo_without_project_is_refused(
    ready: Path,
) -> None:
    assert code_raised("log", "-k", "d", "decision") == "BRAIN_PROJECT_REQUIRED"
    assert notes(ready, "inbox") == [] and notes(ready, "projects") == []


def test_log_decision_with_explicit_project_outside_a_repo(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, _ = run(capsys, "log", "-k", "decision", "--project", "acme", "use redis")
    assert code == 0
    found = [p for p in notes(ready, "projects/acme") if p.stem != "acme"]
    assert len(found) == 1 and 'kind: "decision"' in found[0].read_text()


def test_log_title_is_first_sentence_truncated_and_flags_apply(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "First line here. Second sentence.\nmore", "--tag", "a", "--tag", "b")
    text = notes(ready, "inbox")[0].read_text()
    assert 'title: "First line here."' in text
    assert 'tags: ["a", "b"]' in text
    run(capsys, "log", "x" * 300)
    titles = [p.read_text() for p in notes(ready, "inbox") if 'title: "xxx' in p.read_text()]
    assert f'title: "{"x" * 160}"' in titles[0]


def test_log_explicit_title_wins(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "log", "body text", "--title", "My Title")
    assert "# My Title\n" in notes(ready, "inbox")[0].read_text()


def test_log_refuses_secrets_and_bad_kind(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    secret = "AKIA" + "A" * 16
    assert code_raised("log", f"key {secret}") == "BRAIN_SECRET_DETECTED"
    code, out, err = run(capsys, "log", f"key {secret}")
    assert code == 1 and secret not in out + err
    assert notes(ready, "inbox") == []
    with pytest.raises(SystemExit):
        cli.main(["brain", "log", "-k", "zzz", "x"])


def test_log_without_text_or_title_is_invalid(ready: Path) -> None:
    assert code_raised("log") == "BRAIN_INVALID_INPUT"


def test_log_commits_the_inbox_note(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "log", "committed note")
    rel = notes(ready, "inbox")[0].relative_to(ready).as_posix()
    tracked = brain_git_ls(ready)
    assert rel in tracked


def brain_git_ls(vault: Path) -> list[str]:
    import subprocess

    r = subprocess.run(["git", "-C", str(vault), "ls-files"], capture_output=True, text=True)
    return r.stdout.split()


def test_not_configured_is_reported(plain: Path) -> None:
    assert code_raised("search", "x", "--all") == "BRAIN_NOT_CONFIGURED"


# ---------------------------------------------------------------- search


def test_search_all_crosses_projects_even_with_recall_opt_in_disabled(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "-k", "p", "--project", "alpha", "needle in alpha")
    run(capsys, "log", "-k", "p", "--project", "beta", "needle in beta")
    code, out, _ = run(capsys, "search", "needle", "--all")
    assert code == 0 and "alpha" in out and "beta" in out
    code, out, _ = run(capsys, "search", "needle", "--project", "alpha")
    assert "needle in alpha" in out and "needle in beta" not in out


def test_search_json_and_kind_and_limit(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "log", "-k", "pitfall", "--project", "alpha", "needle one")
    run(capsys, "log", "-k", "meeting", "--project", "alpha", "needle two")
    run(capsys, "log", "-k", "meeting", "--project", "alpha", "needle three")
    _, out, _ = run(capsys, "search", "needle", "--all", "--json")
    data = json.loads(out)
    assert len(data) == 3 and {"id", "project", "kind", "title", "path"} <= set(data[0])
    _, out, _ = run(capsys, "search", "needle", "--all", "--json", "-k", "m")
    assert {h["kind"] for h in json.loads(out)} == {"meeting"}
    _, out, _ = run(capsys, "search", "needle", "--all", "--json", "--limit", "1")
    assert len(json.loads(out)) == 1


def test_search_invalid_kind(ready: Path) -> None:
    assert code_raised("search", "x", "--all", "--kind", "bogus") == "BRAIN_INVALID_KIND"


def test_search_in_a_repo_defaults_to_that_project(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "--project", "other", "needle other")
    monkeypatch.chdir(make_repo(tmp_path / "myproj"))
    run(capsys, "log", "needle mine")
    _, out, _ = run(capsys, "search", "needle")
    assert "needle mine" in out and "needle other" not in out


def test_search_all_inside_a_repo_still_spans_other_projects(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "--project", "other", "needle other")
    monkeypatch.chdir(make_repo(tmp_path / "myproj"))
    run(capsys, "log", "needle mine")
    _, out, _ = run(capsys, "search", "needle", "--all")
    assert "needle mine" in out and "needle other" in out


# ---------------------------------------------------------------- digest


def test_digest_groups_by_date_project_and_kind(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def put(project: str, kind: str, title: str, day: int) -> None:
        d = brain.NoteDraft(kind=kind, title=title, body="b", source="cli")
        brain.write_note(ready, project, d, now=datetime(2020, 1, day, 10, 0, 0))

    put("alpha", "decision", "first thing", 1)
    put("alpha", "pitfall", "second thing", 1)
    put("beta", "decision", "third thing", 1)
    put("alpha", "decision", "fourth thing", 2)
    assert run(capsys, "reindex")[0] == 0
    code, out, _ = run(capsys, "digest", "--days", "99999", "--project", "alpha")
    assert code == 0
    assert out.index("## 2020-01-01") < out.index("## 2020-01-02")
    assert "### alpha" in out and "#### decision" in out and "#### pitfall" in out
    assert "first thing" in out and "fourth thing" in out and "third thing" not in out
    assert out.count("### alpha") == 2
    assert out.index("first thing") < out.index("fourth thing")


def test_digest_empty_says_so(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "digest", "--project", "nobody")
    assert code == 0 and "No notes" in out


# ---------------------------------------------------------------- wiring


def test_brain_is_a_no_db_command() -> None:
    assert "brain" in cli._NO_DB  # pyright: ignore[reportPrivateUsage]


# ---------------------------------------------------------------- doctor


def test_verify_brain_is_empty_when_unconfigured() -> None:
    assert cli._verify_brain() == []  # pyright: ignore[reportPrivateUsage]


def test_verify_brain_unconfigured_even_with_empty_table() -> None:
    write_user_config("[brain]\n")
    assert cli._verify_brain() == []  # pyright: ignore[reportPrivateUsage]


def test_verify_brain_passes_when_healthy(
    ready: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "healthy note")
    _remote(ready, tmp_path)
    checks = cli._verify_brain()  # pyright: ignore[reportPrivateUsage]
    names = [c.name for c in checks]
    assert {"brain vault", "brain git", "brain index"} <= set(names)
    assert all(c.ok and not c.warning for c in checks)


def test_verify_brain_fails_when_vault_is_missing(ready: Path) -> None:
    shutil.rmtree(ready)
    checks = cli._verify_brain()  # pyright: ignore[reportPrivateUsage]
    assert [c.ok for c in checks] == [False]


def test_verify_brain_fails_without_git_repo(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "reindex")
    shutil.rmtree(ready / ".git")
    checks = {c.name: c for c in cli._verify_brain()}  # pyright: ignore[reportPrivateUsage]
    assert not checks["brain git"].ok


def test_verify_brain_warns_on_duplicate_ids(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "-k", "p", "--project", "alpha", "dup me")
    original = next(p for p in notes(ready, "projects/alpha") if p.stem != "alpha")
    shutil.copy(original, original.with_name("2020-01-01-copy-" + original.name))
    run(capsys, "reindex")
    checks = {c.name: c for c in cli._verify_brain()}  # pyright: ignore[reportPrivateUsage]
    dup = checks["brain ids"]
    assert dup.ok and dup.warning
    assert original.name.rsplit("-", 1)[-1].removesuffix(".md") in dup.detail


def test_verify_brain_warns_on_untracked_notes(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "-k", "p", "--project", "alpha", "tracked one")
    stray = ready / "inbox" / "stray.md"
    stray.write_text("---\nid: zz99zz99\ntitle: stray\nkind: note\n---\nhello\n")
    run(capsys, "reindex")
    checks = {c.name: c for c in cli._verify_brain()}  # pyright: ignore[reportPrivateUsage]
    assert checks["brain untracked"].ok and checks["brain untracked"].warning
    assert "inbox/stray.md" in checks["brain untracked"].detail


def test_doctor_prints_no_brain_lines_when_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_repo(tmp_path / "r"))
    cli.main(["doctor"])
    lines = capsys.readouterr().out.splitlines()
    assert not any(line[4:].startswith("brain ") for line in lines)


def test_doctor_prints_brain_warning_line(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "-k", "p", "--project", "alpha", "tracked one")
    (ready / "inbox" / "stray.md").write_text("---\nid: zz99zz99\ntitle: s\nkind: note\n---\nx\n")
    run(capsys, "reindex")
    monkeypatch.chdir(make_repo(tmp_path / "r"))
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert any(line.startswith("!!  brain untracked") for line in out.splitlines())
    assert any(line.startswith("ok  brain vault") for line in out.splitlines())


# ---------------------------------------------------------------- review fixes


def _created_age_s(path: Path) -> float:
    line = next(ln for ln in path.read_text().splitlines() if ln.startswith("created:"))
    stamp = datetime.fromisoformat(line.split(":", 1)[1].strip().strip('"'))
    return abs((datetime.now().astimezone() - stamp).total_seconds())


@pytest.fixture
def sao_paulo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/Sao_Paulo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_loose_notes_are_stamped_in_local_time_with_offset(
    ready: Path, sao_paulo: None, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "inbox note")
    run(capsys, "log", "--project", "alpha", "project note")
    inbox = notes(ready, "inbox")[0]
    proj = next(p for p in notes(ready, "projects/alpha") if p.stem != "alpha")
    assert _created_age_s(inbox) < 120
    assert _created_age_s(proj) < 120
    assert "-03:00" in inbox.read_text()


def test_inbox_slug_is_ascii_folded(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "log", "Ação & Café")
    assert "acao-cafe-" in notes(ready, "inbox")[0].name


def test_failed_replace_leaves_no_note_and_no_tmp(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        cli.main(["brain", "log", "will fail"])
    assert list((ready / "inbox").iterdir()) == []


def test_inbox_commit_never_targets_a_none_folder_note(
    ready: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[list[str]] = []
    real = brain_git.untracked

    def spy(vault: Path, rels: Sequence[str]) -> list[str]:
        seen.append(list(rels))
        return real(vault, rels)

    monkeypatch.setattr(brain_git, "untracked", spy)
    run(capsys, "log", "inbox only")
    assert seen and all("None" not in r for rels in seen for r in rels)
    assert len(seen[0]) == 1


def test_init_refuses_a_symlinked_vault_and_creates_nothing(plain: Path, tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert code_raised("init", str(link)) == "BRAIN_VAULT_UNSAFE"
    assert list(real.iterdir()) == []


def test_git_check_is_non_interactive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(*_a: object, **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kw)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake)
    brain_cli._git_check(tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert seen["stdin"] == subprocess.DEVNULL
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


# ---------------------------------------------------------------- brain-6: clock, --all-status


def _note_file(vault: Path, rel: str, title: str, status: str, nid: str) -> None:
    meta: dict[str, brain.Value] = {
        "id": nid, "title": title, "project": "alpha", "kind": "decision", "status": status,
        "date": "2026-12-14", "created": "2026-12-14T10:00:00-03:00", "author": "ag", "tags": [],
    }  # fmt: skip
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{brain.dump_frontmatter(meta)}\n# {title}\n\ncorpo\n", encoding="utf-8")


def test_search_hides_superseded_by_default_and_all_status_shows_it(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _note_file(ready, "projects/alpha/old.md", "cache velha", "superseded", "old00001")
    _note_file(ready, "projects/alpha/new.md", "cache nova", "active", "new00001")
    run(capsys, "reindex")
    _, out, _ = run(capsys, "search", "cache", "--project", "alpha", "--json")
    assert [h["id"] for h in json.loads(out)] == ["new00001"]
    _, out, _ = run(capsys, "search", "cache", "--project", "alpha", "--all-status", "--json")
    assert {h["id"]: h["status"] for h in json.loads(out)} == {
        "old00001": "superseded",
        "new00001": "active",
    }


@pytest.mark.parametrize("extra", [[], ["--project", "alpha"]])
def test_log_outside_a_repo_uses_local_clock_with_offset(
    ready: Path, sao_paulo: None, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    code, out, _ = run(capsys, "log", "nota do fim do dia", *extra)
    assert code == 0
    rel = Path(out.strip())
    meta, _ = brain.parse_frontmatter((ready / rel).read_text())
    created = str(meta["created"])
    assert created.endswith("-03:00")
    assert meta["date"] == created[:10]
    assert rel.name.startswith(created[:10])


# ------------------------------------------------ supersede / archive / triage (brain-7)


@pytest.fixture
def in_repo(ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """`ready` plus the cwd inside a git repository named alpha."""
    repo = make_repo(tmp_path / "alpha")
    monkeypatch.chdir(repo)
    return repo


def _journal(repo: Path, title: str) -> brain.NoteResult:
    draft = brain.NoteDraft(kind="decision", title=title, body="corpo", author="ag")
    return brain.journal_note(repo, draft, now=datetime(2026, 12, 14, 10, 0, 0))


def _inbox(vault: Path, nid: str, created: str, title: str = "ideia") -> str:
    meta: dict[str, brain.Value] = {
        "id": nid, "title": title, "aliases": [title], "project": "inbox", "kind": "note",
        "status": "active", "date": created[:10], "created": created, "author": "ag",
        "source": "cli", "tags": [],
    }  # fmt: skip
    rel = f"inbox/{created[:10]}-{nid}.md"
    (vault / rel).parent.mkdir(exist_ok=True)
    (vault / rel).write_text(f"{brain.dump_frontmatter(meta)}\n# {title}\n\ncorpo\n", "utf-8")
    return rel


def test_supersede_cli_writes_a_replacement_and_hides_the_old_note(
    in_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _journal(in_repo, "cache v1")
    new = _journal(in_repo, "cache v2")
    code, out, _ = run(capsys, "supersede", old.note_id, "--by", new.note_id)
    assert code == 0 and ".md (" in out
    _, found, _ = run(capsys, "search", "cache", "--project", "alpha", "--json")
    assert old.note_id not in [h["id"] for h in json.loads(found)]
    _, every, _ = run(capsys, "search", "cache v1", "--project", "alpha", "--all-status", "--json")
    assert {h["id"]: h["status"] for h in json.loads(every)}[old.note_id] == "superseded"


def test_supersede_cli_unknown_ids_are_named_and_write_nothing(in_repo: Path, ready: Path) -> None:
    new = _journal(in_repo, "cache v2")
    before = sorted(ready.rglob("*.md"))
    assert code_raised("supersede", "zzzz0000", "--by", new.note_id) == "BRAIN_NOTE_NOT_FOUND"
    assert code_raised("supersede", new.note_id, "--by", "zzzz0000") == "BRAIN_NOTE_NOT_FOUND"
    assert sorted(ready.rglob("*.md")) == before


def test_archive_cli_hides_the_note_and_all_status_names_it_archived(
    in_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _journal(in_repo, "cache velha")
    code, _, _ = run(capsys, "archive", old.note_id, "--reason", "saiu de uso")
    assert code == 0
    _, found, _ = run(capsys, "search", "cache", "--project", "alpha", "--json")
    assert old.note_id not in [h["id"] for h in json.loads(found)]
    _, every, _ = run(capsys, "search", "cache", "--project", "alpha", "--all-status", "--json")
    assert {h["id"]: h["status"] for h in json.loads(every)}[old.note_id] == "archived"


def test_archive_cli_reason_is_optional_and_unknown_id_is_named(
    in_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = _journal(in_repo, "cache velha")
    assert run(capsys, "archive", old.note_id)[0] == 0
    assert code_raised("archive", "zzzz0000") == "BRAIN_NOTE_NOT_FOUND"


def test_triage_without_args_lists_the_inbox_oldest_first(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _inbox(ready, "aaaa1111", "2026-11-20T10:00:00")
    _inbox(ready, "bbbb2222", "2026-11-10T09:00:00")
    code, out, _ = run(capsys, "triage")
    assert code == 0
    assert [line.split()[0] for line in out.splitlines()] == ["bbbb2222", "aaaa1111"]


def test_triage_without_args_on_an_empty_inbox_says_so(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = run(capsys, "triage")
    assert code == 0 and out.strip() == "inbox is empty"


def test_triage_moves_the_note_with_kind_and_tags(
    in_repo: Path, ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _journal(in_repo, "semente")
    rel = _inbox(ready, "aaaa1111", "2026-11-10T09:00:00")
    code, out, _ = run(
        capsys, "triage", "--note", "aaaa1111", "--project", "alpha",
        "--kind", "p", "--tags", " cache, ttl ,",
    )  # fmt: skip
    assert code == 0
    new = Path(out.split()[0])
    assert new == Path("projects/alpha") / Path(rel).name
    meta, _ = brain.parse_frontmatter((ready / new).read_text("utf-8"))
    assert (meta["kind"], meta["tags"]) == ("pitfall", ["cache", "ttl"])
    assert git(ready, "log", "-1", "--format=%s") == "journal(alpha): triage pitfall - ideia"


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["triage", "--note", "aaaa1111"], "BRAIN_INVALID_INPUT"),
        (["triage", "--project", "alpha"], "BRAIN_INVALID_INPUT"),
        (["triage", "--note", "zzzz0000", "--project", "alpha"], "BRAIN_NOTE_NOT_FOUND"),
        (["triage", "--note", "aaaa1111", "--project", "nao-existe"], "BRAIN_PROJECT_NOT_FOUND"),
        (
            ["triage", "--note", "aaaa1111", "--project", "alpha", "--kind", "x"],
            "BRAIN_INVALID_KIND",
        ),
    ],
)
def test_triage_cli_errors_are_named(
    in_repo: Path, ready: Path, argv: list[str], code: str
) -> None:
    _journal(in_repo, "semente")
    _inbox(ready, "aaaa1111", "2026-11-10T09:00:00")
    before = sorted(ready.rglob("*.md"))
    assert code_raised(*argv) == code
    assert sorted(ready.rglob("*.md")) == before


# ---------------------------------------------------------------- brain-8: doctor warnings


def _checks() -> dict[str, Any]:
    return {c.name: c for c in cli._verify_brain()}  # pyright: ignore[reportPrivateUsage]


def _remote(vault: Path, tmp_path: Path) -> None:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(vault, "remote", "add", "origin", str(bare))
    git(vault, "push", "-q", "-u", "origin", "HEAD")


def test_verify_warns_when_the_vault_has_no_remote(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(capsys, "log", "sem remote")
    check = _checks()["brain push"]
    assert check.ok and check.warning
    assert "no git remote" in check.detail
    assert "git -C" in check.hint and "remote add" in check.hint


def test_verify_counts_unpushed_commits_and_oldest_age(
    ready: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _remote(ready, tmp_path)
    for i in range(3):
        run(capsys, "log", f"nota {i}")
    check = _checks()["brain push"]
    assert check.ok and check.warning
    assert "3 commit(s) not pushed" in check.detail and "oldest 0 day(s)" in check.detail
    assert check.hint == f"git -C {ready} push"


def test_verify_pushed_vault_has_no_brain_warning(
    ready: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _remote(ready, tmp_path)
    run(capsys, "reindex")
    assert not [c for c in cli._verify_brain() if c.warning]  # pyright: ignore[reportPrivateUsage]


def test_verify_warns_on_inbox_notes_older_than_14_days(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    today = date.today()
    old = today - timedelta(days=15)
    edge = today - timedelta(days=14)
    (ready / "inbox" / f"{old.isoformat()}-velha-aaaa1111.md").write_text(
        "---\nid: aaaa1111\n---\nx\n"
    )
    (ready / "inbox" / f"{edge.isoformat()}-borda-bbbb2222.md").write_text(
        "---\nid: bbbb2222\n---\nx\n"
    )
    run(capsys, "reindex")
    check = _checks()["brain inbox"]
    assert check.ok and check.warning
    assert f"{old.isoformat()}-velha-aaaa1111.md" in check.detail
    assert "borda-bbbb2222" not in check.detail


def test_verify_warns_on_markdown_over_one_mib_that_the_index_skips(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (ready / "projects" / "alpha").mkdir(parents=True)
    (ready / "projects" / "alpha" / "big.md").write_text("x" * (1024 * 1024 + 1))
    (ready / "projects" / "alpha" / "edge.md").write_text("y" * (1024 * 1024))
    run(capsys, "reindex")
    check = _checks()["brain oversized"]
    assert check.ok and check.warning
    assert "projects/alpha/big.md" in check.detail and "edge.md" not in check.detail


def test_verify_warns_on_broken_wikilink(ready: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "log", "veja [[fantasma]] antes")
    run(capsys, "reindex")
    check = _checks()["brain links"]
    assert check.ok and check.warning
    assert "[[fantasma]]" in check.detail


def test_bifrost_never_runs_push_or_pull(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _remote(ready, tmp_path)
    real = subprocess.run
    calls: list[list[str]] = []

    def spy(cmd: list[str], *a: Any, **kw: Any) -> Any:
        calls.append(list(cmd))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    run(capsys, "log", "sem push")
    run(capsys, "reindex")
    cli._verify_brain()  # pyright: ignore[reportPrivateUsage]
    assert calls
    assert not [tok for cmd in calls for tok in cmd if tok in ("push", "pull", "fetch")]


# ------------------------------------------------------------ brain-9: long capture


def _stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def _editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
    """EDITOR is a python script: it writes `content` into the temp file, or leaves it alone."""
    script = tmp_path / "fake_editor.py"
    write = "" if content is None else f"open(sys.argv[1], 'w').write({content!r})\n"
    script.write_text(f"import sys\n{write}")
    monkeypatch.setenv("EDITOR", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")


def test_log_stdin_writes_the_same_note_shape(
    ready: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _stdin(monkeypatch, b"First line here. Second sentence.\nmore\n")
    assert run(capsys, "log", "-", "--tag", "a")[0] == 0
    text = notes(ready, "inbox")[0].read_text()
    assert 'title: "First line here."' in text
    assert 'tags: ["a"]' in text
    assert "Second sentence." in text


def test_log_file_writes_the_same_note_shape(
    ready: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    body = tmp_path / "body.md"
    body.write_text("Long body from a file. And more detail.\n", encoding="utf-8")
    assert run(capsys, "log", "--file", str(body), "--title", "From file")[0] == 0
    text = notes(ready, "inbox")[0].read_text()
    assert "# From file\n" in text and "And more detail." in text


def test_log_edit_captures_the_saved_text(
    ready: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _editor(tmp_path, monkeypatch, "Edited note. Body from the editor.")
    assert run(capsys, "log", "--edit")[0] == 0
    text = notes(ready, "inbox")[0].read_text()
    assert 'title: "Edited note."' in text and "Body from the editor." in text


def test_log_empty_stdin_writes_nothing(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stdin(monkeypatch, b"  \n")
    assert code_raised("log", "-") == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_empty_file_writes_nothing(ready: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty.md"
    empty.write_text("\n", encoding="utf-8")
    assert code_raised("log", "--file", str(empty)) == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_missing_file_writes_nothing(ready: Path, tmp_path: Path) -> None:
    assert code_raised("log", "--file", str(tmp_path / "nope.md")) == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_editor_closed_unchanged_writes_nothing(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _editor(tmp_path, monkeypatch, None)
    assert code_raised("log", "--edit") == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_editor_saved_empty_writes_nothing(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _editor(tmp_path, monkeypatch, "   ")
    assert code_raised("log", "--edit") == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_cli_body_limit_is_64_kib_and_named(ready: Path, tmp_path: Path) -> None:
    ok = tmp_path / "ok.md"
    ok.write_text("a" * 20_000, encoding="utf-8")
    assert brain_cli.CLI_MAX_BODY_BYTES == 64 * 1024
    assert cli.main(["brain", "log", "--file", str(ok)]) == 0
    big = tmp_path / "big.md"
    big.write_text("a" * (64 * 1024 + 1), encoding="utf-8")
    with pytest.raises(BifrostError) as exc:
        cli._NO_DB["brain"](cli.build_parser().parse_args(["brain", "log", "--file", str(big)]))  # pyright: ignore[reportPrivateUsage]
    assert exc.value.code == "BRAIN_INVALID_INPUT"
    assert str(brain_cli.CLI_MAX_BODY_BYTES) in str(exc.value)
    assert len(notes(ready, "inbox")) == 1


def test_log_stdin_secret_is_refused_and_writes_nothing(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "AKIA" + "A" * 16
    _stdin(monkeypatch, f"deploy key {secret}\n".encode())
    assert code_raised("log", "-") == "BRAIN_SECRET_DETECTED"
    assert notes(ready, "inbox") == []


def test_log_file_secret_is_refused_and_writes_nothing(ready: Path, tmp_path: Path) -> None:
    secret = "AKIA" + "A" * 16
    leak = tmp_path / "leak.md"
    leak.write_text(f"token {secret}\n", encoding="utf-8")
    assert code_raised("log", "--file", str(leak)) == "BRAIN_SECRET_DETECTED"
    assert notes(ready, "inbox") == []


def test_log_editor_secret_is_refused_and_writes_nothing(
    ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _editor(tmp_path, monkeypatch, "key AKIA" + "A" * 16)
    assert code_raised("log", "--edit") == "BRAIN_SECRET_DETECTED"
    assert notes(ready, "inbox") == []


def test_log_input_sources_are_mutually_exclusive(ready: Path, tmp_path: Path) -> None:
    body = tmp_path / "body.md"
    body.write_text("text", encoding="utf-8")
    assert code_raised("log", "-", "--file", str(body)) == "BRAIN_INVALID_INPUT"
    assert code_raised("log", "inline", "--file", str(body)) == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


def test_log_empty_stdin_with_title_still_writes_nothing(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stdin(monkeypatch, b"\n")
    assert code_raised("log", "-", "--title", "Has a title") == "BRAIN_INVALID_INPUT"
    assert notes(ready, "inbox") == []


# ---------------------------------------------------------------- brain-10: filters and paging


def _tagged_note(vault: Path, rel: str, nid: str, tags: list[str], created: str) -> None:
    title = nid
    meta: dict[str, brain.Value] = {
        "id": nid, "title": title, "project": "alpha", "kind": "decision", "status": "active",
        "date": created[:10], "created": created, "author": "ag", "tags": list(tags),
    }  # fmt: skip
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{brain.dump_frontmatter(meta)}\n# {title}\n\ncorpo cache\n", encoding="utf-8")


def test_search_tag_and_date_filters_combine(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _tagged_note(ready, "projects/alpha/a.md", "a0000001", ["cache"], "2026-12-10T10:00:00")
    _tagged_note(ready, "projects/alpha/b.md", "b0000002", ["other"], "2026-12-10T10:00:00")
    _tagged_note(ready, "projects/alpha/c.md", "c0000003", ["cache"], "2025-01-01T10:00:00")
    run(capsys, "reindex")
    args = ["search", "cache", "--project", "alpha", "--json", "--tag", "cache"]
    _, out, _ = run(capsys, *args, "--since", "2026-12-01", "--until", "2026-12-31")
    assert [h["id"] for h in json.loads(out)] == ["a0000001"]


def test_search_invalid_date_status_and_offset_fail_with_codes(ready: Path) -> None:
    assert code_raised("search", "x", "--all", "--since", "2026-02-30") == "BRAIN_INVALID_DATE"
    assert code_raised("search", "x", "--all", "--until", "ontem") == "BRAIN_INVALID_DATE"
    assert code_raised("search", "x", "--all", "--status", "bogus") == "BRAIN_INVALID_STATUS"
    assert code_raised("search", "x", "--all", "--offset", "-1") == "BRAIN_INVALID_INPUT"


def test_search_offset_pages_and_json_carries_snippet(
    ready: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for i in range(3):
        run(capsys, "log", "-k", "note", "--project", "alpha", f"needle number {i}")
    _, out, _ = run(capsys, "search", "needle", "--all", "--json", "--limit", "2")
    first = json.loads(out)
    _, out, _ = run(capsys, "search", "needle", "--all", "--json", "--limit", "2", "--offset", "2")
    second = json.loads(out)
    assert len(first) == 2 and len(second) == 1 and "snippet" in first[0]
    assert {h["id"] for h in first}.isdisjoint({h["id"] for h in second})
