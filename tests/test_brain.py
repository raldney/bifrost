"""brain-1a: trusted config, project binding, YAML codec, guards and atomic writer."""

import json
import os
import stat
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bifrost import brain
from bifrost.brain import config as brain_config
from bifrost.errors import BifrostError
from tests.conftest import commit_file, git

NOW = datetime(2026, 11, 25, 20, 45, 0)


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git(path, "config", "user.email", "t@t")
    git(path, "config", "user.name", "t")
    commit_file(path, "README.md", "base\n", "base")
    return path


def write_user_config(text: str) -> Path:
    path = brain_config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def code_of(exc: pytest.ExceptionInfo[BifrostError]) -> str:
    return exc.value.code


def draft(**over: object) -> brain.NoteDraft:
    base: dict[str, object] = {"kind": "decision", "title": "Use LRU cache", "body": "Because."}
    base.update(over)
    return brain.NoteDraft(**base)  # type: ignore[arg-type]


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    return tmp_path / "vault"


@pytest.fixture
def ready_vault(vault: Path) -> Path:
    brain.init_vault(vault)
    return vault


# ---------------------------------------------------------------- user config


def test_user_config_env_is_isolated_by_conftest() -> None:
    assert "BIFROST_USER_CONFIG" not in os.environ


def test_user_config_path_defaults_to_xdg(tmp_path: Path) -> None:
    expected = Path(os.environ["XDG_CONFIG_HOME"]) / "bifrost" / "config.toml"
    assert brain_config.user_config_path() == expected


def test_user_config_path_honours_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BIFROST_USER_CONFIG", str(tmp_path / "x.toml"))
    assert brain_config.user_config_path() == tmp_path / "x.toml"


def test_missing_config_gives_safe_defaults() -> None:
    cfg = brain_config.load_config()
    assert cfg.vault_path is None
    assert cfg.auto_commit is True
    assert cfg.allow_cross_project_recall is False
    assert cfg.recent_in_prime == 5
    assert cfg.projects == {}


def test_config_loads_values(tmp_path: Path) -> None:
    root = tmp_path / "api"
    write_user_config(
        f'[brain]\nvault_path = "{tmp_path}/v"\nauto_commit = false\n'
        f"allow_cross_project_recall = true\nrecent_in_prime = 7\n"
        f'[brain.projects]\n"{root}" = "client-api"\n'
    )
    cfg = brain_config.load_config()
    assert cfg.vault_path == tmp_path / "v"
    assert cfg.auto_commit is False
    assert cfg.allow_cross_project_recall is True
    assert cfg.recent_in_prime == 7
    assert cfg.projects == {str(root.resolve()): "client-api"}


@pytest.mark.parametrize(
    "text",
    [
        "[brain]\nunknown = 1\n",
        '[brain]\nauto_commit = "yes"\n',
        "[brain]\nrecent_in_prime = true\n",
        "[brain]\nrecent_in_prime = -1\n",
        "[brain]\nvault_path = 3\n",
        '[brain.projects]\n"/x" = "Bad Slug"\n',
        '[brain.projects]\n"/x" = 3\n',
        '[brain.projects]\n"relative" = "ok"\n',
        "[brain\n",
    ],
)
def test_invalid_config_is_refused(text: str) -> None:
    write_user_config(text)
    with pytest.raises(BifrostError) as exc:
        brain_config.load_config()
    assert code_of(exc) == "BRAIN_CONFIG_INVALID"


def test_other_tables_in_user_config_are_ignored() -> None:
    write_user_config("[other]\nx = 1\n[brain]\nauto_commit = false\n")
    assert brain_config.load_config().auto_commit is False


def test_repo_local_config_never_sets_brain(repo: Path, tmp_path: Path) -> None:
    (repo / ".bifrost").mkdir()
    (repo / ".bifrost" / "config.toml").write_text(f'[brain]\nvault_path = "{tmp_path}/evil"\n')
    assert brain_config.load_config().vault_path is None


# ------------------------------------------------------------ vault path guard


def test_vault_path_ok(vault: Path) -> None:
    assert brain_config.check_vault_path(vault) == vault


def test_vault_path_refuses_root() -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(Path("/"))
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_home() -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(Path.home())
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_allows_child_of_home() -> None:
    child = Path.home() / "second-brain"
    assert brain_config.check_vault_path(child) == child


def test_vault_path_refuses_relative() -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(Path("vault"))
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_symlink_leaf(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(link)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_symlink_ancestor(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(link / "sub")
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_inside_repo(repo: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(repo / "notes", repo)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_equal_to_repo(repo: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(repo, repo)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_refuses_containing_repo(repo: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain_config.check_vault_path(repo.parent, repo)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_vault_path_sibling_of_repo_is_fine(repo: Path) -> None:
    sibling = repo.parent / "projeto-vault"
    assert brain_config.check_vault_path(sibling, repo) == sibling


# ------------------------------------------------------------ project binding


def test_sanitize_slug() -> None:
    assert brain.sanitize_slug("My Client_API!") == "my-client_api"
    assert brain.sanitize_slug("..hidden") == "hidden"
    assert brain.sanitize_slug("v1.2_x-y") == "v1.2_x-y"
    assert brain.sanitize_slug("###") == "project"


def test_slug_identical_for_main_worktree_and_sibling(repo: Path) -> None:
    nested = repo / ".claude" / "worktrees" / "feat-x"
    sibling = repo.parent / "projeto-sibling"
    git(repo, "worktree", "add", "-q", "-b", "feat-x", str(nested))
    git(repo, "worktree", "add", "-q", "-b", "feat-y", str(sibling))
    cfg = brain_config.load_config()
    refs = [brain.resolve_project(p, cfg) for p in (repo, nested, sibling)]
    assert {r.slug for r in refs} == {"projeto"}
    assert {r.root for r in refs} == {repo.resolve()}


def test_explicit_mapping_wins(repo: Path) -> None:
    write_user_config(f'[brain.projects]\n"{repo}" = "client-api"\n')
    ref = brain.resolve_project(repo, brain_config.load_config())
    assert ref.slug == "client-api"


def test_resolve_project_outside_git_is_refused(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(BifrostError) as exc:
        brain.resolve_project(plain, brain_config.load_config())
    assert code_of(exc) == "BRAIN_NOT_A_REPO"


def test_same_folder_name_collides_unless_mapped(tmp_path: Path, ready_vault: Path) -> None:
    first = make_repo(tmp_path / "a" / "app")
    second = make_repo(tmp_path / "b" / "app")
    cfg = brain_config.load_config()
    brain.bind_project(ready_vault, brain.resolve_project(first, cfg), cfg)
    brain.bind_project(ready_vault, brain.resolve_project(first, cfg), cfg)  # same root: fine
    with pytest.raises(BifrostError) as exc:
        brain.bind_project(ready_vault, brain.resolve_project(second, cfg), cfg)
    assert code_of(exc) == "BRAIN_PROJECT_COLLISION"
    write_user_config(f'[brain.projects]\n"{second}" = "app"\n')
    mapped = brain_config.load_config()
    brain.bind_project(ready_vault, brain.resolve_project(second, mapped), mapped)


def test_collision_blocks_the_write(tmp_path: Path, ready_vault: Path) -> None:
    first = make_repo(tmp_path / "a" / "app")
    second = make_repo(tmp_path / "b" / "app")
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\n')
    brain.save_note(first, draft(), now=NOW)
    with pytest.raises(BifrostError) as exc:
        brain.save_note(second, draft(title="Other"), now=NOW)
    assert code_of(exc) == "BRAIN_PROJECT_COLLISION"
    assert len(list((ready_vault / "projects" / "app").glob("2026-*.md"))) == 1


def test_bindings_file_is_private_and_json(tmp_path: Path, ready_vault: Path) -> None:
    app = make_repo(tmp_path / "app")
    cfg = brain_config.load_config()
    brain.bind_project(ready_vault, brain.resolve_project(app, cfg), cfg)
    bindings = ready_vault / ".brain" / "projects.json"
    assert json.loads(bindings.read_text()) == {"app": str(app.resolve())}
    assert stat.S_IMODE(bindings.stat().st_mode) == 0o600
    assert stat.S_IMODE(bindings.parent.stat().st_mode) == 0o700


def test_corrupt_bindings_file_fails_closed(tmp_path: Path, ready_vault: Path) -> None:
    app = make_repo(tmp_path / "app")
    (ready_vault / ".brain" / "projects.json").write_text("[1, 2]")
    cfg = brain_config.load_config()
    with pytest.raises(BifrostError) as exc:
        brain.bind_project(ready_vault, brain.resolve_project(app, cfg), cfg)
    assert code_of(exc) == "BRAIN_BINDINGS_INVALID"


# ----------------------------------------------------------------- init_vault


def test_init_vault_builds_layout_and_git(vault: Path) -> None:
    brain.init_vault(vault)
    assert (vault / "projects").is_dir()
    assert (vault / "inbox").is_dir()
    assert stat.S_IMODE((vault / ".brain").stat().st_mode) == 0o700
    lines = (vault / ".gitignore").read_text().splitlines()
    for needed in (".brain/", "**/.tmp.*", ".obsidian/workspace*.json", ".obsidian/cache"):
        assert needed in lines
    assert git(vault, "rev-parse", "--verify", "HEAD")
    assert git(vault, "ls-files") == ".gitignore"
    assert not (vault / "daily").exists()
    assert not list(vault.rglob("*.base"))


def test_init_vault_writes_user_config(vault: Path) -> None:
    brain.init_vault(vault)
    assert brain_config.load_config().vault_path == vault


def test_init_vault_updates_existing_brain_table(vault: Path) -> None:
    write_user_config('[other]\nx = 1\n[brain]\nvault_path = "/old"\nauto_commit = false\n')
    brain.init_vault(vault)
    cfg = brain_config.load_config()
    assert cfg.vault_path == vault
    assert cfg.auto_commit is False
    assert "[other]" in brain_config.user_config_path().read_text()


def test_init_vault_is_idempotent(vault: Path) -> None:
    brain.init_vault(vault)
    head = git(vault, "rev-parse", "HEAD")
    config_text = brain_config.user_config_path().read_text()
    ignore = (vault / ".gitignore").read_text()
    brain.init_vault(vault)
    assert git(vault, "rev-parse", "HEAD") == head
    assert brain_config.user_config_path().read_text() == config_text
    assert (vault / ".gitignore").read_text() == ignore


def test_init_vault_commits_without_git_identity(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    brain.init_vault(vault)
    assert git(vault, "rev-parse", "--verify", "HEAD")


def test_init_vault_refuses_unsafe_path(tmp_path: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.init_vault(Path.home())
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"
    assert not brain_config.user_config_path().exists()


def test_init_vault_refuses_overlap_with_repo(repo: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.init_vault(repo / "vault", repo)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


def test_save_note_requires_configured_vault(repo: Path) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.save_note(repo, draft(), now=NOW)
    assert code_of(exc) == "BRAIN_NOT_CONFIGURED"


def test_save_note_requires_existing_vault(repo: Path, vault: Path) -> None:
    write_user_config(f'[brain]\nvault_path = "{vault}"\n')
    with pytest.raises(BifrostError) as exc:
        brain.save_note(repo, draft(), now=NOW)
    assert code_of(exc) == "BRAIN_VAULT_MISSING"


def test_save_note_revalidates_vault_on_every_call(repo: Path, ready_vault: Path) -> None:
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\n')
    brain.save_note(repo, draft(), now=NOW)
    moved = ready_vault.parent / "real"
    ready_vault.rename(moved)
    ready_vault.symlink_to(moved)
    with pytest.raises(BifrostError) as exc:
        brain.save_note(repo, draft(title="again"), now=NOW)
    assert code_of(exc) == "BRAIN_VAULT_UNSAFE"


# ---------------------------------------------------------------- YAML codec


def test_dump_uses_obsidian_native_date_and_quotes_strings() -> None:
    text = brain.dump_frontmatter(
        {
            "date": "2026-11-25",
            "created": "2026-11-25T20:45:00",
            "title": "a: b",
            "tags": ["x", "y"],
        }
    )
    assert text == (
        "---\ndate: 2026-11-25\ncreated: 2026-11-25T20:45:00\n"
        'title: "a: b"\ntags: ["x", "y"]\n---\n'
    )


def test_dump_quotes_date_like_value_that_is_not_a_date() -> None:
    assert 'date: "tomorrow"' in brain.dump_frontmatter({"date": "tomorrow"})


def test_dump_empty_list_and_none() -> None:
    text = brain.dump_frontmatter({"tags": [], "supersedes": None})
    assert "tags: []\n" in text
    assert "supersedes:\n" in text


def test_parse_block_and_flow_lists() -> None:
    text = '---\ntags:\n  - a\n  - "b c"\naliases: [x, \'y z\', "w"]\n---\nbody\n'
    meta, body = brain.parse_frontmatter(text)
    assert meta["tags"] == ["a", "b c"]
    assert meta["aliases"] == ["x", "y z", "w"]
    assert body == "body\n"


def test_parse_scalars_and_nulls() -> None:
    text = "---\na: plain\nb: 'it''s'\nc: \"q\\\"x\"\nd:\ne: null\nf: ~\ng: 2026-11-25\n---\n"
    meta, _ = brain.parse_frontmatter(text)
    assert meta == {
        "a": "plain", "b": "it's", "c": 'q"x', "d": None, "e": None, "f": None, "g": "2026-11-25",
    }  # fmt: skip


def test_parse_crlf() -> None:
    meta, body = brain.parse_frontmatter('---\r\ntitle: "t"\r\ntags:\r\n  - a\r\n---\r\nhi\r\n')
    assert meta == {"title": "t", "tags": ["a"]}
    assert body == "hi\n"


def test_parse_ignores_unknown_and_malformed_lines() -> None:
    text = (
        "---\ncssclasses: [wide]\nnotes: >\n  folded text\n  more\n: nokey\n"
        "weird line\nkind: note\n---\nb"
    )
    meta, body = brain.parse_frontmatter(text)
    assert meta["kind"] == "note"
    assert meta["cssclasses"] == ["wide"]
    assert body == "b"


def test_parse_without_frontmatter() -> None:
    assert brain.parse_frontmatter("just text\n") == ({}, "just text\n")
    assert brain.parse_frontmatter("---\nunterminated: 1\n") == ({}, "---\nunterminated: 1\n")


def test_round_trip_of_injection_payloads() -> None:
    payloads = [
        "x\nkind: decision\n---\nbody",
        "a: b # c \"d\" 'e'",
        "line1\r\nline2",
        "\u2028sep\u0085nel",
        "- looks like list",
        "[not, a, list]",
        "null",
        "~",
        "",
    ]
    for payload in payloads:
        meta, body = brain.parse_frontmatter(brain.dump_frontmatter({"author": payload}) + "B\n")
        assert meta == {"author": payload}
        assert body == "B\n"


def test_round_trip_list_items_with_commas_and_quotes() -> None:
    tags = ["a,b", 'q"x', "]", "plain"]
    meta, _ = brain.parse_frontmatter(brain.dump_frontmatter({"tags": tags}))
    assert meta["tags"] == tags


# ------------------------------------------------------------- input validation


def test_invalid_kind() -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(kind="rant"))
    assert code_of(exc) == "BRAIN_INVALID_KIND"


@pytest.mark.parametrize("kind", ["decision", "pitfall", "meeting", "note"])
def test_valid_kinds(kind: str) -> None:
    brain.check_draft(draft(kind=kind))


@pytest.mark.parametrize(
    "bad",
    [
        {"title": ""},
        {"title": "x" * 161},
        {"title": "two\nlines"},
        {"title": "cr\rhere"},
        {"body": "x" * (16 * 1024 + 1)},
        {"body": "é" * (8 * 1024 + 1)},
        {"tags": tuple(f"t{i}" for i in range(11))},
        {"tags": ("x" * 41,)},
    ],
)
def test_invalid_input(bad: dict[str, object]) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(**bad))
    assert code_of(exc) == "BRAIN_INVALID_INPUT"


@pytest.mark.parametrize(
    "ok",
    [
        {"title": "x" * 160},
        {"body": "x" * (16 * 1024)},
        {"body": "é" * (8 * 1024)},
        {"tags": tuple(f"t{i}" for i in range(10))},
        {"tags": ("x" * 40,)},
    ],
)
def test_input_at_the_limit_passes(ok: dict[str, object]) -> None:
    brain.check_draft(draft(**ok))


# ---------------------------------------------------------------- secret guard


def _secrets() -> dict[str, str]:
    return {
        "private_key": "-----BEGIN RSA " + "PRIVATE KEY-----",
        "aws": "AKIA" + "ABCDEFGHIJKLMNOP",
        "aws_temp": "ASIA" + "ABCDEFGHIJKLMNOP",
        "github": "ghp_" + "a" * 36,
        "github_s": "ghs_" + "B1" * 20,
        "gitlab": "glpat-" + "x" * 20,
        "openai": "sk-" + "a1B2" * 10,
        "anthropic": "sk-ant-" + "a1B2-" * 8,
        "slack": "xoxb-" + "1234567890-abcdef",
        "stripe": "sk_" + "live_" + "a" * 24,
        "jwt": "eyJhbGciOiJI" + ".eyJzdWIiOiIxMjM0" + ".SflKxwRJSMeKKF2Q",
        "url_creds": "postgres://admin:hunter2pass@db.internal/app",
        "bearer": "Authorization: Bearer " + "abcdef0123456789",
        "assign_secret": "secret = " + "A" * 16,
        "assign_token": 'token="' + "z9" * 8 + '"',
        "assign_password": "PASSWORD=" + "p" * 16,
    }


@pytest.mark.parametrize("name", sorted(_secrets()))
@pytest.mark.parametrize("field", ["title", "body", "tags"])
def test_secret_patterns_fail_closed(name: str, field: str) -> None:
    secret = _secrets()[name]
    value: object = (secret,) if field == "tags" else f"note {secret} end"
    if field == "tags" and len(secret) > 40:
        pytest.skip("tag too long: rejected by the length rule first")
    if field == "title" and "\n" in secret:
        pytest.skip("multi-line secret cannot be a title")
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(**{field: value}))
    assert code_of(exc) == "BRAIN_SECRET_DETECTED"
    assert secret not in str(exc.value)


def test_secret_blocks_write_and_creates_no_files(repo: Path, ready_vault: Path) -> None:
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\n')
    before = sorted(p.name for p in ready_vault.rglob("*"))
    with pytest.raises(BifrostError) as exc:
        brain.save_note(repo, draft(body=_secrets()["github"]), now=NOW)
    assert code_of(exc) == "BRAIN_SECRET_DETECTED"
    assert sorted(p.name for p in ready_vault.rglob("*")) == before


@pytest.mark.parametrize(
    "text",
    [
        "Decided to use sk-learn style naming for the risk-adjusted task-force",
        "The token bucket refills at rate=10 per second",
        "password policy: rotate every 90 days",
        "See https://example.com/docs/page for the user guide",
        "git ghost branch ghp_short and AKIA short",
        "secret = short",
        "Authorization header is documented in RFC 6750",
        "eyJ is the base64 prefix of a JSON object",
        "Use postgres://db.internal/app without credentials",
        "BEGIN PRIVATE section of the wiki",
    ],
)
def test_false_positive_corpus_passes(text: str) -> None:
    brain.check_draft(draft(body=text, title=text[:100]))


def test_body_limit_defaults_to_the_mcp_limit() -> None:
    big = "x" * (brain.MAX_BODY_BYTES + 1)
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(body=big))
    assert exc.value.code == "BRAIN_INVALID_INPUT"
    assert str(brain.MAX_BODY_BYTES) in str(exc.value)


def test_body_limit_parameter_lets_the_cli_take_more() -> None:
    body = "x" * (brain.MAX_BODY_BYTES + 100)
    brain.check_draft(draft(body=body), max_body_bytes=64 * 1024)


def test_body_limit_parameter_is_enforced_and_named() -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(body="x" * 101), max_body_bytes=100)
    assert exc.value.code == "BRAIN_INVALID_INPUT"
    assert "100 bytes" in str(exc.value)


# -------------------------------------------------------------- safe vault path


def test_safe_path_accepts_plain_relative(ready_vault: Path) -> None:
    assert brain.safe_vault_path(ready_vault, "projects/x/a.md") == ready_vault / "projects/x/a.md"


@pytest.mark.parametrize("rel", ["../escape.md", "projects/../../escape.md", "/etc/passwd", ""])
def test_safe_path_refuses_traversal_and_absolute(ready_vault: Path, rel: str) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.safe_vault_path(ready_vault, rel)
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"


def test_safe_path_refuses_symlinked_directory(ready_vault: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (ready_vault / "projects" / "evil").symlink_to(outside)
    with pytest.raises(BifrostError) as exc:
        brain.safe_vault_path(ready_vault, "projects/evil/a.md")
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"


def test_safe_path_refuses_symlinked_leaf(ready_vault: Path, tmp_path: Path) -> None:
    target = tmp_path / "target.md"
    target.write_text("x")
    (ready_vault / "inbox" / "a.md").symlink_to(target)
    with pytest.raises(BifrostError) as exc:
        brain.safe_vault_path(ready_vault, "inbox/a.md")
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"


def test_write_through_symlinked_project_dir_is_refused(
    repo: Path, ready_vault: Path, tmp_path: Path
) -> None:
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\n')
    outside = tmp_path / "outside"
    outside.mkdir()
    (ready_vault / "projects" / "projeto").symlink_to(outside)
    with pytest.raises(BifrostError) as exc:
        brain.save_note(repo, draft(), now=NOW)
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"
    assert list(outside.iterdir()) == []


# ---------------------------------------------------------------- atomic writer


def test_write_note_layout_and_content(ready_vault: Path) -> None:
    rel = brain.write_note(
        ready_vault, "app", draft(tags=("cache", "perf"), author="codex", phase="p1"), now=NOW
    )
    assert rel.parent == Path("projects/app")
    assert rel.name.startswith("2026-11-25-use-lru-cache-")
    path = ready_vault / rel
    meta, body = brain.parse_frontmatter(path.read_text())
    assert path.stem.rsplit("-", 1)[1] == meta["id"]
    assert isinstance(meta["id"], str)
    assert len(meta["id"]) == 8
    assert all(c in "0123456789abcdef" for c in meta["id"])
    assert meta["project"] == "app"
    assert meta["title"] == "Use LRU cache"
    assert meta["aliases"] == ["Use LRU cache"]
    assert meta["kind"] == "decision"
    assert meta["status"] == "active"
    assert meta["date"] == "2026-11-25"
    assert meta["created"] == "2026-11-25T20:45:00"
    assert meta["author"] == "codex"
    assert meta["phase"] == "p1"
    assert meta["source"] == "explicit"
    assert meta["tags"] == ["cache", "perf"]
    assert "supersedes" not in meta
    assert "date: 2026-11-25\n" in path.read_text()
    assert body.startswith("[[app]]\n")
    assert body.rstrip().endswith("Because.")
    assert stat.S_IMODE(path.stat().st_mode) & 0o600 == 0o600


def test_write_note_emits_supersedes_when_given(ready_vault: Path) -> None:
    rel = brain.write_note(
        ready_vault, "app", draft(supersedes="Old", supersedes_id="ab12cd34"), now=NOW
    )
    meta, _ = brain.parse_frontmatter((ready_vault / rel).read_text())
    assert meta["supersedes"] == "Old"
    assert meta["supersedes_id"] == "ab12cd34"


def test_folder_note_created_once(ready_vault: Path) -> None:
    brain.write_note(ready_vault, "app", draft(), now=NOW)
    hub = ready_vault / "projects" / "app" / "app.md"
    assert hub.is_file()
    first = hub.read_text()
    hub.write_text(first + "human edit\n")
    brain.write_note(ready_vault, "app", draft(title="Second"), now=NOW)
    assert hub.read_text() == first + "human edit\n"


def test_each_write_creates_a_new_file(ready_vault: Path) -> None:
    a = brain.write_note(ready_vault, "app", draft(), now=NOW)
    b = brain.write_note(ready_vault, "app", draft(), now=NOW)
    assert a != b
    assert (ready_vault / a).exists()
    assert (ready_vault / b).exists()


@pytest.mark.parametrize(
    ("title", "slug"),
    [("Ação & Café!", "acao-cafe"), ("!!!", "note"), ("x" * 100, "x" * 60), ("a  b--c", "a-b-c")],
)
def test_slug_rules(ready_vault: Path, title: str, slug: str) -> None:
    rel = brain.write_note(ready_vault, "app", draft(title=title), now=NOW)
    assert rel.name.startswith(f"2026-11-25-{slug}-")
    assert len(rel.stem) == len(f"2026-11-25-{slug}-") + 8


def test_failed_replace_leaves_no_note_and_no_tmp(
    ready_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(src: str | Path, dst: str | Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        brain.write_note(ready_vault, "app", draft(), now=NOW)
    leftovers = [p for p in (ready_vault / "projects").rglob("*") if p.is_file()]
    assert leftovers == []


def test_tmp_files_use_pid_and_random_suffix(
    ready_vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    real_replace = os.replace

    def spy(src: str | Path, dst: str | Path) -> None:
        seen.append(Path(src).name)
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    brain.write_note(ready_vault, "app", draft(), now=NOW)
    assert seen
    assert all(n.startswith(f".tmp.{os.getpid()}.") for n in seen)
    assert not [p for p in ready_vault.rglob(".tmp.*")]


def test_failed_fsync_leaves_no_note(ready_vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(fd: int) -> None:
        raise OSError("io error")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError, match="io error"):
        brain.write_note(ready_vault, "app", draft(), now=NOW)
    assert [p for p in (ready_vault / "projects").rglob("*") if p.is_file()] == []


def test_save_note_end_to_end_from_worktree(repo: Path, ready_vault: Path) -> None:
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\n')
    nested = repo / ".claude" / "worktrees" / "feat-x"
    git(repo, "worktree", "add", "-q", "-b", "feat-x", str(nested))
    rel = brain.save_note(nested, draft(), now=NOW)
    assert rel.parts[:2] == ("projects", "projeto")
    assert (ready_vault / rel).is_file()
    assert (ready_vault / "projects" / "projeto" / "projeto.md").is_file()


def test_safe_path_refuses_symlink_that_stays_inside_the_vault(ready_vault: Path) -> None:
    (ready_vault / "projects" / "alias").symlink_to(ready_vault / "inbox")
    with pytest.raises(BifrostError) as exc:
        brain.safe_vault_path(ready_vault, "projects/alias/a.md")
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"


# ------------------------------------------------------------ review 1 fixes


def test_parse_zero_indented_block_list() -> None:
    meta, _ = brain.parse_frontmatter('---\ntags:\n- a\n- "b c"\nkind: note\n---\n')
    assert meta == {"tags": ["a", "b c"], "kind": "note"}


@pytest.mark.parametrize(
    "title",
    [
        "   ",
        "\t",
        "nul\x00byte",
        "bell\x07",
        "del\x7f",
        "ls" + chr(0x2028) + "x",
        "ps" + chr(0x2029) + "x",
        "nl\x85x",
    ],
)
def test_title_rejects_blank_and_control_chars(title: str) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(title=title))
    assert code_of(exc) == "BRAIN_INVALID_INPUT"


@pytest.mark.parametrize("tag", ["", "   ", "a\nb", "a\x00b", "a" + chr(0x2028) + "b", "a\x7fb"])
def test_tags_reject_empty_blank_and_control_chars(tag: str) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(tags=(tag,)))
    assert code_of(exc) == "BRAIN_INVALID_INPUT"


def test_bindings_file_symlink_is_refused(tmp_path: Path, ready_vault: Path) -> None:
    app = make_repo(tmp_path / "app")
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    (ready_vault / ".brain" / "projects.json").symlink_to(target)
    cfg = brain_config.load_config()
    with pytest.raises(BifrostError) as exc:
        brain.bind_project(ready_vault, brain.resolve_project(app, cfg), cfg)
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"
    assert target.read_text() == "{}"


def test_init_vault_refuses_symlinked_gitignore(vault: Path, tmp_path: Path) -> None:
    vault.mkdir()
    target = tmp_path / "ignore-target"
    target.write_text("keep\n")
    (vault / ".gitignore").symlink_to(target)
    with pytest.raises(BifrostError) as exc:
        brain.init_vault(vault)
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"
    assert target.read_text() == "keep\n"


@pytest.mark.parametrize("name", ["projects", "inbox", ".brain"])
def test_init_vault_refuses_symlinked_layout_dirs(vault: Path, tmp_path: Path, name: str) -> None:
    vault.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / name).symlink_to(outside)
    with pytest.raises(BifrostError) as exc:
        brain.init_vault(vault)
    assert code_of(exc) == "BRAIN_PATH_UNSAFE"
    assert list(outside.iterdir()) == []


def test_init_vault_ignores_failing_hooks_and_closes_stdin(
    vault: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("pre-commit", "commit-msg", "post-commit"):
        hook = hooks / name
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f"[user]\n\tname = t\n\temail = t@t\n[core]\n\thooksPath = {hooks}\n"
        "[commit]\n\tgpgsign = true\n[tag]\n\tgpgsign = true\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    brain.init_vault(vault)
    assert git(vault, "rev-parse", "--verify", "HEAD")


def test_git_calls_are_non_interactive(monkeypatch: pytest.MonkeyPatch, vault: Path) -> None:
    seen: list[dict[str, object]] = []
    real = subprocess.run

    def spy(*args: object, **kw: object) -> subprocess.CompletedProcess[str]:
        seen.append(kw)
        return real(*args, **kw)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(subprocess, "run", spy)
    brain.init_vault(vault)
    assert seen
    assert all(kw["stdin"] is subprocess.DEVNULL for kw in seen)
    assert all(kw["env"]["GCM_INTERACTIVE"] == "never" for kw in seen)  # type: ignore[index]


@pytest.mark.parametrize(
    "secret",
    ["ghp_" + "a_B" * 12, "github_pat_" + "A1_" * 10],
)
def test_github_token_variants_fail_closed(secret: str) -> None:
    with pytest.raises(BifrostError) as exc:
        brain.check_draft(draft(body=f"x {secret} y"))
    assert code_of(exc) == "BRAIN_SECRET_DETECTED"
    assert secret not in str(exc.value)


def test_set_vault_path_does_not_duplicate_commented_table_header(vault: Path) -> None:
    write_user_config("[brain] # my notes\nauto_commit = false\n")
    brain_config.set_vault_path(vault)
    text = brain_config.user_config_path().read_text()
    assert text.count("[brain]") == 1
    cfg = brain_config.load_config()
    assert cfg.vault_path == vault
    assert cfg.auto_commit is False


def test_set_vault_path_writes_atomically(vault: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_user_config('[brain]\nvault_path = "/old"\n')
    seen: list[str] = []
    real = os.replace

    def spy(src: str | Path, dst: str | Path) -> None:
        seen.append(Path(src).name)
        real(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    brain_config.set_vault_path(vault)
    assert seen
    assert all(n.startswith(".tmp.") for n in seen)
    assert not list(brain_config.user_config_path().parent.glob(".tmp.*"))


def test_set_vault_path_failed_replace_keeps_old_config(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_user_config('[brain]\nvault_path = "/old"\n')

    def boom(src: str | Path, dst: str | Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        brain_config.set_vault_path(vault)
    assert path.read_text() == '[brain]\nvault_path = "/old"\n'
    assert not list(path.parent.glob(".tmp.*"))


# ---------------------------------------------------------------- brain-6: local clock

NIGHT = datetime(2026, 12, 14, 21, 0, 0, tzinfo=timezone(timedelta(hours=-3)))


@pytest.fixture
def local_minus3(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Process clock at UTC-3 (POSIX TZ string, no tzdata needed)."""
    monkeypatch.setenv("TZ", "<-03>3")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_write_note_at_21h_local_uses_local_date_and_keeps_offset(ready_vault: Path) -> None:
    rel = brain.write_note(ready_vault, "app", draft(), now=NIGHT)
    assert rel.name.startswith("2026-12-14-")
    meta, _ = brain.parse_frontmatter((ready_vault / rel).read_text())
    assert meta["date"] == "2026-12-14"
    assert meta["created"] == "2026-12-14T21:00:00-03:00"


def test_journal_note_default_clock_is_local(
    repo: Path, ready_vault: Path, local_minus3: None
) -> None:
    write_user_config(f'[brain]\nvault_path = "{ready_vault}"\nauto_commit = false\n')
    res = brain.journal_note(repo, draft())
    meta, _ = brain.parse_frontmatter((ready_vault / res.path).read_text())
    created = str(meta["created"])
    assert created.endswith("-03:00")
    assert meta["date"] == created[:10]
    assert res.path.name.startswith(created[:10])


# ------------------------------------------------------------ inbox triage (brain-7)


@pytest.fixture
def ready_app(ready_vault: Path) -> Path:
    """A vault with the `app` and `x` project folder notes, committed."""
    for slug in ("app", "x"):
        note = ready_vault / "projects" / slug / f"{slug}.md"
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(f"---\ntitle: {slug}\n---\n# {slug}\n", "utf-8")
    commit_vault(ready_vault, "projects")
    return ready_vault


def put_inbox(
    vault: Path, nid: str, created: str, title: str = "ideia", tags: tuple[str, ...] = ()
) -> str:
    meta: dict[str, brain.Value] = {
        "id": nid, "title": title, "aliases": [title], "project": "inbox", "kind": "note",
        "status": "active", "date": created[:10], "created": created, "author": "ag",
        "source": "cli", "tags": list(tags),
    }  # fmt: skip
    rel = f"inbox/{created[:10]}-{nid}.md"
    path = vault / rel
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"{brain.dump_frontmatter(meta)}\n# {title}\n\ncorpo da ideia\n", "utf-8")
    return rel


def commit_vault(vault: Path, message: str = "seed") -> None:
    git(vault, "add", "-A")
    git(vault, "-c", "user.name=h", "-c", "user.email=h@h", "commit", "-q", "-m", message)


def vault_commits(vault: Path) -> list[str]:
    return git(vault, "log", "--format=%s").splitlines()


def test_list_inbox_is_oldest_first_and_skips_tmp_files(ready_app: Path) -> None:
    put_inbox(ready_app, "bbbb2222", "2026-11-20T10:00:00")
    put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    (ready_app / "inbox" / ".tmp.1.abcd.md").write_text("---\n---\n", "utf-8")
    assert [n.id for n in brain.list_inbox(ready_app)] == ["aaaa1111", "bbbb2222"]


def test_triage_moves_the_note_sets_kind_tags_and_hub_link(ready_app: Path) -> None:
    rel = put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00", tags=("x",))
    commit_vault(ready_app)
    opts = brain.TriageOptions(kind="pitfall", tags=("cache", "ttl"))
    new = brain.triage_inbox_note(ready_app, "aaaa1111", "app", opts)
    assert new == f"projects/app/{Path(rel).name}"
    assert not (ready_app / rel).exists()
    meta, body = brain.parse_frontmatter((ready_app / new).read_text("utf-8"))
    assert (meta["project"], meta["kind"], meta["tags"]) == ("app", "pitfall", ["cache", "ttl"])
    assert "[[app]]" in body and "# ideia" in body


def test_triage_keeps_kind_and_tags_when_not_given(ready_app: Path) -> None:
    put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00", tags=("keep",))
    commit_vault(ready_app)
    new = brain.triage_inbox_note(ready_app, "aaaa1111", "app")
    meta, _ = brain.parse_frontmatter((ready_app / new).read_text("utf-8"))
    assert (meta["kind"], meta["tags"]) == ("note", ["keep"])


def test_triage_is_one_commit_with_the_move(ready_app: Path) -> None:
    put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    commit_vault(ready_app)
    before = len(vault_commits(ready_app))
    brain.triage_inbox_note(ready_app, "aaaa1111", "app", brain.TriageOptions("decision"))
    assert len(vault_commits(ready_app)) == before + 1
    assert vault_commits(ready_app)[0] == "journal(app): triage decision - ideia"
    assert git(ready_app, "diff", "--cached", "--name-only") == ""


def test_triage_without_auto_commit_moves_but_does_not_commit(
    ready_app: Path,
) -> None:
    put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    commit_vault(ready_app)
    before = vault_commits(ready_app)
    brain.triage_inbox_note(ready_app, "aaaa1111", "app", brain.TriageOptions(auto_commit=False))
    assert vault_commits(ready_app) == before
    assert (ready_app / "projects" / "app" / "2026-11-10-aaaa1111.md").exists()


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (("zzzz0000", "app"), "BRAIN_NOTE_NOT_FOUND"),
        (("aaaa1111", "nao-existe"), "BRAIN_PROJECT_NOT_FOUND"),
        (("aaaa1111", "app", {"kind": "tarefa"}), "BRAIN_INVALID_KIND"),
        (("aaaa1111", "app", {"tags": ("x" * 41,)}), "BRAIN_INVALID_INPUT"),
    ],
)
def test_triage_bad_input_fails_with_a_named_code_and_writes_nothing(
    ready_app: Path, args: tuple[object, ...], code: str
) -> None:
    put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    put_inbox(ready_app, "bbbb2222", "2026-11-11T09:00:00")
    commit_vault(ready_app)
    snapshot = sorted(str(p.relative_to(ready_app)) for p in ready_app.rglob("*.md"))
    before = vault_commits(ready_app)
    pos, kw = args[:2], (args[2] if len(args) > 2 else {})
    with pytest.raises(BifrostError) as exc:
        brain.triage_inbox_note(ready_app, *pos, brain.TriageOptions(**kw))  # pyright: ignore[reportArgumentType]
    assert code_of(exc) == code
    assert sorted(str(p.relative_to(ready_app)) for p in ready_app.rglob("*.md")) == snapshot
    assert vault_commits(ready_app) == before


def test_triage_interrupted_during_commit_leaves_no_half_move(
    ready_app: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    commit_vault(ready_app)
    original = (ready_app / rel).read_bytes()
    before = vault_commits(ready_app)

    def interrupted(*_args: object) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(brain.brain_git, "commit_rename", interrupted)
    with pytest.raises(KeyboardInterrupt):
        brain.triage_inbox_note(ready_app, "aaaa1111", "app", brain.TriageOptions("decision"))
    assert (ready_app / rel).read_bytes() == original
    assert not (ready_app / "projects" / "app" / Path(rel).name).exists()
    assert vault_commits(ready_app) == before
    assert git(ready_app, "diff", "--cached", "--name-only") == ""


def test_triage_refused_commit_rolls_the_move_back(
    ready_app: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel = put_inbox(ready_app, "aaaa1111", "2026-11-10T09:00:00")
    commit_vault(ready_app)
    original = (ready_app / rel).read_bytes()
    monkeypatch.setattr(brain.brain_git, "commit_rename", lambda *_a: False)
    with pytest.raises(BifrostError) as exc:
        brain.triage_inbox_note(ready_app, "aaaa1111", "app")
    assert code_of(exc) == "BRAIN_GIT_FAILED"
    assert (ready_app / rel).read_bytes() == original
    assert not (ready_app / "projects" / "app" / Path(rel).name).exists()


def test_triage_accepts_a_long_cli_note_when_given_the_cli_limit(ready_app: Path) -> None:
    rel = put_inbox(ready_app, "bbbb2222", "2026-11-10T09:00:00")
    path = ready_app / rel
    path.write_text(path.read_text("utf-8") + "linha longa\n" * 2000, "utf-8")  # ~24 KiB
    commit_vault(ready_app)
    with pytest.raises(BifrostError):
        brain.triage_inbox_note(ready_app, "bbbb2222", "app", brain.TriageOptions())
    opts = brain.TriageOptions(max_body_bytes=64 * 1024)
    assert brain.triage_inbox_note(ready_app, "bbbb2222", "app", opts).startswith("projects/app/")
