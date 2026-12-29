"""`.bifrost/config.toml`: per-repository values in place of constants tied to one project."""

import re
import stat
from pathlib import Path

import pytest

from bifrost import cli, config, core, plan
from bifrost.brain.config import user_config_path
from bifrost.core import BifrostError
from tests.conftest import commit_file, merge_, phase

T0 = 1_000_000.0


def write(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


# ── load: defaults, file, errors ───────────────────────────────────────────────────────


def test_without_file_applies_generic_defaults(tmp_path):
    c = config.load(tmp_path)
    assert c.critical_paths == ()
    assert c.protected_branches == frozenset({"main", "master"})
    assert c.integration_script is None
    assert (c.units_glob, c.specs_glob) == ("ut-*.md", "SPEC-*.md")
    assert c.max_agents == 3 and c.max_rounds == 3
    assert c.common_rules == Path("_common.md")
    assert re.fullmatch(c.branch_pattern, "feat/ut-1.4").group("phase") == "1.4"
    assert re.fullmatch(c.branch_pattern, "feat/t2-a").group("phase") == "a"  # digit in the plan


def test_reads_all_keys(tmp_path):
    write(
        tmp_path,
        'critical_paths = ["db/", "Dockerfile"]\nprotected_branches = ["trunk"]\n'
        'integration_script = "tools/integrar.sh"\nunits_glob = "fic-*.md"\nspecs_glob = "S-*.md"\n'
        'branch_pattern = "wip/(?P<phase>.+)"\nmax_agents = 5\nmax_rounds = 2\n',
    )
    c = config.load(tmp_path)
    assert c.critical_paths == ("db/", "Dockerfile")
    assert c.protected_branches == frozenset({"trunk"})
    assert c.integration_script == Path("tools/integrar.sh")
    assert (c.units_glob, c.specs_glob) == ("fic-*.md", "S-*.md")
    assert c.branch_pattern == "wip/(?P<phase>.+)"
    assert (c.max_agents, c.max_rounds) == (5, 2)


def test_config_is_immutable():
    with pytest.raises(AttributeError):
        config.Config().max_rounds = 9  # type: ignore[misc]


@pytest.mark.parametrize(
    ("text", "snippet"),
    [
        ("nada = 1", "nada"),
        ("max_agents = 0", "max_agents"),
        ('max_agents = "3"', "max_agents"),
        ("max_agents = true", "max_agents"),
        ("max_rounds = 0", "max_rounds"),
        ("max_rounds = 1.5", "max_rounds"),
        ('critical_paths = "db/"', "critical_paths"),
        ("critical_paths = [1]", "critical_paths"),
        ('critical_paths = ["db/", ""]', "critical_paths"),
        ('critical_paths = ["  "]', "critical_paths"),
        ('protected_branches = [""]', "protected_branches"),
        ('protected_branches = ["main", " "]', "protected_branches"),
        ('protected_branches = "main"', "protected_branches"),
        ("protected_branches = [2]", "protected_branches"),
        ("integration_script = 3", "integration_script"),
        ('integration_script = ""', "integration_script"),
        ('integration_script = "   "', "integration_script"),
        ('integration_script = "/bin/sh"', "integration_script"),
        ('integration_script = "tools/../../x.sh"', "integration_script"),
        ('integration_script = "../x.sh"', "integration_script"),
        ('common_rules = "/etc/regras.md"', "common_rules"),
        ('common_rules = "../regras.md"', "common_rules"),
        ('common_rules = ""', "common_rules"),
        ("units_glob = 1", "units_glob"),
        ('specs_glob = ""', "specs_glob"),
        ('branch_pattern = "feat/("', "branch_pattern"),
        ('branch_pattern = "feat/(.+)"', "phase"),
        ("isto não é toml", "config.toml"),
    ],
)
def test_invalid_value_cites_key_and_file(tmp_path, text, snippet):
    write(tmp_path, text)
    with pytest.raises(BifrostError, match=re.escape(snippet)) as e:
        config.load(tmp_path)
    assert "config.toml" in str(e.value)


# ── critical ────────────────────────────────────────────────────────────────────────────────


def _criticality(con, repo, file, cfg):
    core.upsert_phase(con, "a", plan="t", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, file)
    return core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)["criticality"]


def test_critical_default_is_empty_and_marks_nothing_critical(con, repo):
    assert _criticality(con, repo, "Dockerfile", config.Config()) == "normal"


def test_configured_critical_prefix_marks_files_critical(con, repo):
    assert _criticality(con, repo, "db/x.sql", config.Config(critical_paths=("db/",))) == "critical"


def test_configured_critical_prefix_does_not_mark_outside_files(con, repo):
    assert _criticality(con, repo, "src/x.py", config.Config(critical_paths=("db/",))) == "normal"


CRITICOS_DO_EXTRATOR = (
    "backend/migrations/", ".github/workflows/", "Dockerfile", "backend/server.py",
)  # fmt: skip


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        ("Dockerfile", "critical"),
        ("Dockerfile.dev", "normal"),
        ("sub/Dockerfile", "normal"),
        ("backend/server.py", "critical"),
        ("backend/server.pyc", "normal"),
        ("backend/migrations/0001.py", "critical"),
        ("backend/migrations/sub/0002.py", "critical"),
        ("backend/migrationsx/a.py", "normal"),
        (".github/workflows/ci.yml", "critical"),
        (".github/CODEOWNERS", "normal"),
    ],
)
def test_critical_trailing_slash_prefix_and_exact_file_match(con, repo, file, expected):
    cfg = config.Config(critical_paths=CRITICOS_DO_EXTRATOR)
    assert _criticality(con, repo, file, cfg) == expected


# ── protected branches ─────────────────────────────────────────────────────────────────────


def test_protected_branch_config_blocks_review_request(con, repo):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "a.txt")
    cfg = config.Config(protected_branches=frozenset({"feat/t-a"}))
    with pytest.raises(BifrostError, match="protected"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)


def test_branch_outside_protected_list_is_not_protected(con, repo):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=config.Config())
    assert r["review"]


# ── agent limit and max rounds ────────────────────────────────────────────────────────────


def test_agent_limit_config_cuts_queue(con, repo):
    phase(con, "a")
    phase(con, "b")
    um = core.ready_work(con, "g1", T0, config=config.Config(max_agents=1))
    assert [x["phase"] for x in um["queue"]] == ["a"]
    two = core.ready_work(con, "g1", T0, config=config.Config(max_agents=2))
    assert [x["phase"] for x in two["queue"]] == ["a", "b"]


def test_agent_limit_refuses_start_beyond_ceiling(con, repo):
    phase(con, "a", touches=["a/**"])
    phase(con, "b", touches=["b/**"])
    cfg = config.Config(max_agents=1)
    core.start_phase(con, repo, "g1", "a", now=T0, config=cfg)
    with pytest.raises(BifrostError, match="limit of 1 agents"):
        core.start_phase(con, repo, "g2", "b", now=T0, config=cfg)


def _give_back(con, repo, cfg, rounds):
    phase(con, "a")
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    for i in range(rounds):
        commit_file(wt, f"a{i}.txt")
        r = core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)
        core.claim_review(con, "c1", r["review"], T0)
        finding = [{"file": "a", "line": 1, "problem": "p", "expected": "e"}]
        core.submit_review(
            con, repo, "c1", r["review"], "changes_requested", findings=finding, now=T0
        )
    commit_file(wt, "final.txt")
    return wt


def test_max_rounds_config_at_ceiling_is_accepted(con, repo):
    cfg = config.Config(max_rounds=1)
    wt = _give_back(con, repo, cfg, 1)
    with pytest.raises(BifrostError, match="limit of 1 returns"):
        core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)


def test_max_rounds_below_ceiling_is_accepted(con, repo):
    cfg = config.Config(max_rounds=2)
    wt = _give_back(con, repo, cfg, 1)
    assert core.request_review(con, wt, "g1", "r", "ok", now=T0, config=cfg)["review"]


def test_release_round_raises_max_rounds_config(con):
    phase(con, "a")
    assert core.grant_round(con, "a", config=config.Config(max_rounds=5))["cap"] == 6


# ── cards_glob and specs_glob ────────────────────────────────────────────────────────────────


def _card(folder: Path, name: str, id_: str) -> None:
    (folder / name).write_text(f'+++\nid = "{id_}"\ntitulo = "T"\n+++\n\ncorpo\n')


def test_units_glob_selects_files(tmp_path):
    _card(tmp_path, "fic-1.md", "p-1")
    _card(tmp_path, "ut-2.md", "p-2")
    cfg = config.Config(units_glob="fic-*.md")
    assert [f.id for f in plan.read_units(tmp_path, config=cfg)] == ["p-1"]
    assert [f.id for f in plan.read_units(tmp_path)] == ["p-2"]


def test_specs_glob_selects_specs(tmp_path):
    specs = tmp_path / "specs"
    specs.mkdir()
    _card(specs, "S-1.md", "p-1")
    _card(specs, "SPEC-2.md", "p-2")
    cfg = config.Config(specs_glob="S-*.md")
    assert [f.id for f in plan.read_units(tmp_path, specs, config=cfg)] == ["p-1"]
    assert [f.id for f in plan.read_units(tmp_path, specs)] == ["p-2"]


def test_discover_specs_uses_specs_glob(tmp_path):
    area = tmp_path / "docs" / "specs" / "a"
    area.mkdir(parents=True)
    _card(area, "S-1.md", "p-1")
    units = tmp_path / "docs" / "plans" / "unidades"
    units.mkdir(parents=True)
    assert plan.discover_specs(units) == []
    assert plan.discover_specs(units, config.Config(specs_glob="S-*.md")) == [area]


def test_common_config_becomes_instruction_rules_file(con, repo, tmp_path):
    _card(tmp_path, "ut-1.md", "p-1")
    cfg = config.Config(common_rules=Path("regras.md"))
    plan.synchronize(
        con,
        repo,
        plan.read_units(tmp_path, config=cfg),
        base_branch="integ",
        plan="p",
        config=cfg,
    )
    instruction = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(tmp_path / "regras.md") in instruction and "_comum.md" not in instruction


def test_cli_plan_sync_uses_common_config(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_DB", str(tmp_path / "p.db"))
    folder = repo / "unidades"
    folder.mkdir()
    _card(folder, "ut-1.md", "p-1")
    write(repo, 'common_rules = "regras.md"\n')
    assert (
        cli.main(["--repo", str(repo), "plan", "sync", str(folder), "--base-branch", "integ"]) == 0
    )
    con = core.open_db(tmp_path / "p.db")
    instruction = con.execute("SELECT instructions FROM phases WHERE id='p-1'").fetchone()[0]
    assert str(folder / "regras.md") in instruction


def test_empty_plan_error_cites_units_glob(con, repo):
    cfg = config.Config(units_glob="fic-*.md")
    with pytest.raises(BifrostError, match=re.escape("fic-*.md")):
        plan.synchronize(con, repo, [], base_branch="integ", plan="p", config=cfg)


def test_index_uses_specs_glob(con, tmp_path):
    area = tmp_path / "a"
    area.mkdir()
    _card(area, "S-1.md", "p-1")
    assert "[S-1]" not in plan.index(con, tmp_path, T0)
    assert "[S-1]" in plan.index(con, tmp_path, T0, config=config.Config(specs_glob="S-*.md"))


# ── integrate and default branch in `bifrost merge` ───────────────────────────────────────────────


def _approved(repo, tmp_path, monkeypatch, phase_id="a"):
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)  # the owner at the terminal
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "m.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    phase(con, phase_id)
    data = core.start_phase(con, repo, "g1", phase_id, now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    merge_(repo, f"feat/t-{phase_id}")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    con.close()
    return r["review"]


def _script(repo: Path, name: str = "integrar.sh") -> Path:
    s = repo / name
    s.write_text('#!/bin/sh\nprintf "%s|%s|%s" "$1" "$2" "$3" > "$(dirname "$0")/saida.txt"\n')
    s.chmod(s.stat().st_mode | stat.S_IXUSR)
    return s


def test_merge_without_integrate_is_native_and_explains_integration_checkout(
    repo, tmp_path, monkeypatch, capsys
):
    _approved(repo, tmp_path, monkeypatch)
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    err = capsys.readouterr().err
    assert (
        "[merge].worktree" in err
    )  # no script: native merge; the current checkout is not on the base


def test_merge_with_configured_integrate_runs_script_with_contract(repo, tmp_path, monkeypatch):
    rid = _approved(repo, tmp_path, monkeypatch)
    _script(repo, "meu.sh")
    write(repo, 'integration_script = "meu.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "msg"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|msg"


def test_merge_script_on_command_line_overrides_config(repo, tmp_path, monkeypatch):
    rid = _approved(repo, tmp_path, monkeypatch)
    s = _script(repo)
    assert cli.main(["--repo", str(repo), "merge", "a", "--script", str(s), "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_merge_branch_outside_configured_default_cites_default(repo, tmp_path, monkeypatch, capsys):
    _approved(repo, tmp_path, monkeypatch)
    write(repo, 'branch_pattern = "wip/(?P<phase>.+)"\nintegration_script = "x.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a"]) == 1
    assert "wip/(?P<phase>.+)" in capsys.readouterr().err


def test_merge_extracts_suffix_by_configured_phase_group(repo, tmp_path, monkeypatch):
    rid = _approved(repo, tmp_path, monkeypatch)
    _script(repo)
    write(repo, 'branch_pattern = "feat/t-(?P<phase>.+)"\nintegration_script = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text() == f"a|{rid}|m"


def test_default_merge_branch_accepts_digit_in_phase(repo, tmp_path, monkeypatch):
    # the old pattern (feat/[a-z]+-) refused `feat/t2-a`
    monkeypatch.setattr(cli, "_interactive_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    db = tmp_path / "d.db"
    monkeypatch.setenv("BIFROST_DB", str(db))
    con = core.open_db(db)
    core.upsert_phase(con, "a", plan="t2", phase="a", slug="a", title="A", instructions="x",
                      base_branch="integ", touches=["**"])  # fmt: skip
    data = core.start_phase(con, repo, "g1", "a", now=T0)
    wt = repo / data["worktree"].split("/projeto/")[-1]
    commit_file(wt, "a.txt")
    r = core.request_review(con, wt, "g1", "r", "ok", now=T0)
    merge_(repo, "feat/t2-a")
    core.claim_review(con, "c1", r["review"], T0)
    core.submit_review(con, repo, "c1", r["review"], "approved", now=T0)
    con.close()
    _script(repo)
    write(repo, 'integration_script = "integrar.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 0
    assert (repo / "saida.txt").read_text().startswith("a|")


def test_bifrost_error_lives_in_neutral_module_and_core_reexports():
    from bifrost import core, errors

    assert core.BifrostError is errors.BifrostError


def test_merge_refuses_integrate_script_symlinked_outside_repo(repo, tmp_path, monkeypatch, capsys):
    _approved(repo, tmp_path, monkeypatch)
    outside = tmp_path / "fora"
    outside.mkdir()
    target = _script(outside)
    (repo / "link.sh").symlink_to(target)
    write(repo, 'integration_script = "link.sh"\n')
    assert cli.main(["--repo", str(repo), "merge", "a", "--message", "m"]) == 1
    err = capsys.readouterr().err
    assert "integration_script" in err and "outside the repository" in err
    assert not (outside / "saida.txt").exists() and not (repo / "saida.txt").exists()


# ── builtin critical ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "file", [".bifrost/config.toml", ".bifrost/estado.jsonl", ".bifrost/memoria.jsonl"]
)
def test_bifrost_files_are_critical_without_critical_config(con, repo, file):
    assert _criticality(con, repo, file, config.Config(critical_paths=())) == "critical"


def test_integrate_script_is_critical_without_critical_config(con, repo):
    cfg = config.Config(integration_script=Path("bin/integrar.sh"))
    assert _criticality(con, repo, "bin/integrar.sh", cfg) == "critical"


def test_integrate_with_dot_slash_prefix_stays_critical(con, repo, tmp_path):
    write(tmp_path, 'integration_script = "./bin/integrar.sh"\n')
    cfg = config.load(tmp_path)
    assert _criticality(con, repo, "bin/integrar.sh", cfg) == "critical"


def test_other_script_is_not_critical_just_because_integrate_exists(con, repo):
    cfg = config.Config(integration_script=Path("bin/integrar.sh"))
    assert _criticality(con, repo, "bin/outro.sh", cfg) == "normal"


def test_common_file_stays_normal(con, repo):
    assert _criticality(con, repo, "src/a.py", config.Config()) == "normal"


def test_builtin_critical_adds_to_configured_critical(con, repo):
    cfg = config.Config(critical_paths=("Dockerfile",))
    assert _criticality(con, repo, ".bifrost/config.toml", cfg) == "critical"


def test_configured_critical_still_counts_with_builtin(con, repo):
    cfg = config.Config(critical_paths=("Dockerfile",))
    assert _criticality(con, repo, "Dockerfile", cfg) == "critical"


def test_similar_file_to_builtin_is_not_critical(con, repo):
    assert _criticality(con, repo, ".bifrost/config.toml.bak", config.Config()) == "normal"


# ── [phase_env] and the common rules file ──────────────────────────────────────────────────────


def test_phase_env_is_read_and_fills_the_agent(tmp_path):
    write(tmp_path, '[phase_env]\nAPP_KEY_PREFIX = "dev-{agent}"\nSTAGE = "local"\n')
    c = config.load(tmp_path)
    assert c.phase_environment("g1") == {"APP_KEY_PREFIX": "dev-g1", "STAGE": "local"}
    assert config.Config().phase_environment("g1") == {}


@pytest.mark.parametrize(
    "body",
    ['"not a name" = "x"', 'BIFROST_AGENT = "someone-else"', "PORT = 8080"],
)
def test_phase_env_refuses_bad_names_and_values(tmp_path, body):
    write(tmp_path, f"[phase_env]\n{body}\n")
    with pytest.raises(BifrostError, match="phase_env"):
        config.load(tmp_path)


def test_common_rules_default_falls_back_to_the_old_file_name(tmp_path):
    cfg = config.Config()
    assert cfg.common_rules_file(tmp_path) == tmp_path / "_common.md"
    (tmp_path / "_comum.md").write_text("# Regras\n")
    assert cfg.common_rules_file(tmp_path) == tmp_path / "_comum.md"
    (tmp_path / "_common.md").write_text("# Rules\n")
    assert cfg.common_rules_file(tmp_path) == tmp_path / "_common.md"
    # a name the config chose is never replaced
    chosen = config.Config(common_rules=Path("rules.md"))
    assert chosen.common_rules_file(tmp_path) == tmp_path / "rules.md"


@pytest.mark.parametrize("text", ["[factory]\n", "factory = false\n", '[factory."/x".impl]\n'])
def test_a_repository_cannot_declare_the_factory(tmp_path, text):
    write(tmp_path, text)

    with pytest.raises(BifrostError) as e:
        config.load(tmp_path)

    message = str(e.value)
    assert e.value.code == "CONFIG_INVALID" and "valid keys" not in message
    assert str(user_config_path()) in message[:200]
