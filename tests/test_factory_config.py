"""`[factory]`: what may run unattended is declared by the owner, outside any repository."""

from pathlib import Path

import pytest

from bifrost import factory_config
from bifrost.brain.config import user_config_path
from bifrost.errors import BifrostError

ROLES = ("impl", "fix", "rev")


def table(repo: Path, *, top: str = "", roles: dict[str, str] | None = None) -> str:
    bodies = {r: f'command = ["{r}-client", "-p", "{{phase}}"]\nfamily = "Claude "' for r in ROLES}
    bodies.update(roles or {})
    text = f'[factory."{repo}"]\n{top}\n'
    return text + "".join(f'[factory."{repo}".{r}]\n{b}\n' for r, b in bodies.items() if b)


def write(text: str) -> Path:
    path = user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.mark.parametrize("text", [None, "", "[brain]\n", "[factory]\n", '[factory."/elsewhere"]\n'])
def test_without_a_table_for_the_repository_the_runner_is_off(repo, text):
    if text is not None:
        write(text)

    assert factory_config.load(repo) is None


def test_the_table_of_the_repository_is_read_with_finite_defaults(repo):
    write(table(repo))

    found = factory_config.load(repo)

    assert found is not None
    assert found.impl.command == ("impl-client", "-p", "{phase}")
    assert (found.fix.command[0], found.rev.command[0]) == ("fix-client", "rev-client")
    assert found.impl.family == "claude"
    assert (found.timeout_s, found.max_attempts, found.max_runs, found.log_keep) == (
        3600, 3, 10, 50,
    )  # fmt: skip
    assert (found.client_error_patterns, found.client_error_exit_codes) == ((), ())


def test_every_key_can_be_set(repo):
    top = (
        "timeout_s = 60\nmax_attempts = 1\nmax_runs = 2\nlog_keep = 3\n"
        'client_error_patterns = ["429", "rate.?limit"]\nclient_error_exit_codes = [1, 255]'
    )
    write(table(repo, top=top))

    found = factory_config.load(repo)

    assert found is not None
    assert (found.timeout_s, found.max_attempts, found.max_runs, found.log_keep) == (60, 1, 2, 3)
    assert found.client_error_patterns == ("429", "rate.?limit")
    assert found.client_error_exit_codes == (1, 255)


def test_the_repository_is_found_through_a_symlink(repo, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(repo)
    write(table(link))

    assert factory_config.load(repo) is not None
    assert factory_config.load(link) is not None


def test_literal_braces_and_the_known_placeholders_are_accepted(repo):
    body = (
        'command = ["/usr/bin/c", "{\\"a\\": 1}", "{phase}{review}", "{worktree}", "{agent}"]\n'
        'family = "x"'
    )
    write(table(repo, roles={"rev": body}))

    found = factory_config.load(repo)

    assert found is not None
    assert found.rev.command == (
        "/usr/bin/c", '{"a": 1}', "{phase}{review}", "{worktree}", "{agent}",
    )  # fmt: skip


def role(command: str, family: str = '"x"') -> str:
    return f"command = {command}\nfamily = {family}"


@pytest.mark.parametrize(
    ("body", "snippet"),
    [
        ('family = "x"', "command"),
        ('command = ["c"]', "family"),
        (role('["c"]', '" "'), "family"),
        (role('"claude -p x"'), "list of arguments"),
        (role('["claude -p x"]'), "program"),
        (role("[]"), "list of arguments"),
        (role('["c", 1]'), "list of arguments"),
        (role('[""]'), "program"),
        (role('["./run.sh"]'), "program"),
        (role('["bin/run"]'), "program"),
        (role('["{worktree}/run.sh"]'), "program"),
        (role('["/opt/{phase}"]'), "program"),
        (role('["c", "{phse}"]'), "{phse}"),
        (role('["c"]') + '\nshell = "sh"', "shell"),
        ("", "impl"),
    ],
)
def test_an_invalid_role_is_refused(repo, body, snippet):
    write(table(repo, roles={"impl": body}))

    with pytest.raises(BifrostError) as e:
        factory_config.load(repo)

    assert e.value.code == "CONFIG_INVALID" and snippet in str(e.value)


def test_a_program_inside_the_repository_is_refused(repo):
    write(table(repo, roles={"impl": role(f'["{repo}/scripts/agent"]')}))

    with pytest.raises(BifrostError, match="inside the repository"):
        factory_config.load(repo)


@pytest.mark.parametrize(
    "top",
    [
        "timeout_s = 0",
        "max_attempts = -1",
        "max_runs = true",
        'log_keep = "3"',
        "client_error_exit_codes = [0]",
        "client_error_exit_codes = [256]",
        "client_error_exit_codes = [true]",
        "client_error_exit_codes = 1",
        'client_error_patterns = ["("]',
        'client_error_patterns = ["x*"]',
        'client_error_patterns = "429"',
        "max_run = 1",
    ],
)
def test_an_invalid_limit_is_refused(repo, top):
    write(table(repo, top=top))

    with pytest.raises(BifrostError) as e:
        factory_config.load(repo)

    assert top.split(" ")[0] in str(e.value)


@pytest.mark.parametrize(
    "text",
    [
        '[factory.impl]\ncommand = ["c"]\nfamily = "x"\n',
        '[factory."relative/path"]\n',
        "factory = 1\n",
        "[factory\n",
    ],
)
def test_a_table_that_cannot_be_understood_is_an_error_not_off(repo, text):
    write(text)

    with pytest.raises(BifrostError):
        factory_config.load(repo)


def test_two_entries_for_one_repository_are_refused(repo, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(repo)
    write(table(repo) + table(link))

    with pytest.raises(BifrostError, match="same repository"):
        factory_config.load(repo)


@pytest.mark.parametrize("how", ["override", "symlink"])
def test_a_user_file_inside_the_repository_is_refused(repo, monkeypatch, how):
    inside = repo / "config.toml"
    inside.write_text(table(repo), encoding="utf-8")
    if how == "override":
        monkeypatch.setenv("BIFROST_USER_CONFIG", str(inside))
    else:
        path = user_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(inside)

    with pytest.raises(BifrostError, match="inside the repository"):
        factory_config.load(repo)


def test_an_unreadable_user_file_is_an_error(repo):
    write("").write_bytes(b"\xff\xfe")

    with pytest.raises(BifrostError):
        factory_config.load(repo)
