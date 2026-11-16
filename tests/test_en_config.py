"""English config keys, with the Portuguese spellings still accepted as aliases."""

import dataclasses
import re
import tomllib
from pathlib import Path

import pytest

from bifrost import cli, config, init
from bifrost.errors import BifrostError


def write(repo: Path, text: str) -> None:
    (repo / ".bifrost").mkdir(exist_ok=True)
    (repo / ".bifrost" / "config.toml").write_text(text)


NEW_TEXT = """
critical_paths = ["db/"]
protected_branches = ["trunk"]
integration_script = "tools/integrate.sh"
units_glob = "u-*.md"
common_rules = "_rules.md"
branch_pattern = "wip/(?P<phase>.+)"
max_agents = 5
max_rounds = 2
empty_touches = "allow"

[review_gate]
commands = ["ruff check {files}"]
extensions = [".py", ".pyi"]
timeout_s = 10

[merge]
checks = ["make check"]
after = ["echo done"]

[sync]
destination = "dir:/tmp/x"
name = "my-repo"
interval = 5
keep = 7

[specs]
required_existing_paths = '`(src/[\\w./-]+)`'

[[specs.forbidden_patterns]]
pattern = "TODO"
reason = "close it"
"""

OLD_TEXT = """
criticos = ["db/"]
branches_protegidas = ["trunk"]
integrar = "tools/integrate.sh"
fichas_glob = "u-*.md"
comum = "_rules.md"
branch_padrao = "wip/(?P<fase>.+)"
limite_agentes = 5
max_rodadas = 2
touches_vazio = "livre"

[review_gate]
comandos = ["ruff check {arquivos}"]
extensoes = [".py", ".pyi"]
timeout_s = 10

[merge]
checks = ["make check"]
depois = ["echo done"]

[sync]
destino = "dir:/tmp/x"
nome = "my-repo"
intervalo = 5
reter = 7

[specs]
exigir_caminhos_existentes = '`(src/[\\w./-]+)`'

[[specs.proibir_padroes]]
padrao = "TODO"
motivo = "close it"
"""


def test_english_keys_fill_the_english_fields(tmp_path):
    write(tmp_path, NEW_TEXT)
    c = config.load(tmp_path)
    assert c.critical_paths == ("db/",)
    assert c.protected_branches == frozenset({"trunk"})
    assert c.integration_script == Path("tools/integrate.sh")
    assert c.units_glob == "u-*.md"
    assert c.common_rules == Path("_rules.md")
    assert c.branch_pattern == "wip/(?P<phase>.+)"
    assert (c.max_agents, c.max_rounds, c.empty_touches) == (5, 2, "allow")
    assert c.review_gate == config.ReviewGate(
        commands=("ruff check {files}",), extensions=(".py", ".pyi"), timeout_s=10
    )
    assert c.merge.after == ("echo done",)
    assert c.sync == config.SyncCfg("dir:/tmp/x", name="my-repo", interval=5, keep=7)
    assert c.specs["required_existing_paths"] == "`(src/[\\w./-]+)`"
    assert c.specs["forbidden_patterns"] == [{"pattern": "TODO", "reason": "close it"}]


def test_portuguese_keys_give_exactly_the_same_config(tmp_path):
    write(tmp_path, NEW_TEXT)
    new = config.load(tmp_path)
    write(tmp_path, OLD_TEXT)
    old = config.load(tmp_path)
    # `{arquivos}` is the old spelling of the placeholder: it is normalized to `{files}`
    assert old == new


def test_old_value_recusar_still_means_refuse(tmp_path):
    write(tmp_path, 'touches_vazio = "recusar"\n')
    assert config.load(tmp_path).empty_touches == "refuse"


def test_new_values_refuse_and_allow(tmp_path):
    write(tmp_path, 'empty_touches = "refuse"\n')
    assert config.load(tmp_path).empty_touches == "refuse"
    write(tmp_path, 'empty_touches = "maybe"\n')
    with pytest.raises(BifrostError, match="empty_touches") as e:
        config.load(tmp_path)
    assert e.value.code == "CONFIG_INVALID"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('criticos = ["a"]\ncritical_paths = ["b"]', "criticos"),
        ("max_rodadas = 2\nmax_rounds = 3", "max_rodadas"),
        ("[merge]\ndepois = []\nafter = []", "depois"),
        ('[sync]\ndestino = "dir:/a"\ndestination = "dir:/a"', "destino"),
        ('[review_gate]\ncomandos = ["x {files}"]\ncommands = ["x {files}"]', "comandos"),
    ],
)
def test_both_spellings_of_one_key_is_error(tmp_path, old, new):
    write(tmp_path, old + "\n")
    with pytest.raises(BifrostError, match=new) as e:
        config.load(tmp_path)
    assert e.value.code == "CONFIG_INVALID"


def test_default_branch_pattern_uses_the_phase_group():
    m = re.fullmatch(config.Config().branch_pattern, "feat/ut-1.4")
    assert m is not None and m.group("phase") == "1.4"


def test_branch_pattern_needs_phase_group_but_old_fase_still_counts(tmp_path):
    write(tmp_path, 'branch_pattern = "wip/(?P<other>.+)"\n')
    with pytest.raises(BifrostError, match="phase"):
        config.load(tmp_path)
    write(tmp_path, 'branch_pattern = "wip/(?P<fase>.+)"\n')
    c = config.load(tmp_path)
    assert config.branch_phase(c.branch_pattern, "wip/x1") == "x1"
    write(tmp_path, 'branch_pattern = "wip/(?P<phase>.+)"\n')
    assert config.branch_phase(config.load(tmp_path).branch_pattern, "wip/x2") == "x2"
    assert config.branch_phase(config.load(tmp_path).branch_pattern, "other/x2") is None


def test_review_gate_accepts_either_placeholder_and_requires_one(tmp_path):
    write(tmp_path, '[review_gate]\ncommands = ["ruff {arquivos}"]\n')
    assert config.load(tmp_path).review_gate == config.ReviewGate(commands=("ruff {files}",))
    write(tmp_path, '[review_gate]\ncommands = ["ruff"]\n')
    with pytest.raises(BifrostError, match=r"\{files\}"):
        config.load(tmp_path)


def test_builtin_critical_has_the_old_and_the_new_state_files():
    for name in ("estado.jsonl", "memoria.jsonl", "state.jsonl", "memory.jsonl"):
        assert f".bifrost/{name}" in config.BUILTIN_CRITICAL
        assert config.Config().is_critical(f".bifrost/{name}")


def test_legacy_keys_lists_every_old_spelling_with_the_new_one(tmp_path):
    write(tmp_path, OLD_TEXT)
    found = config.legacy_keys(tmp_path)
    assert ("criticos", "critical_paths") in found
    assert ("touches_vazio", "empty_touches") in found
    assert ("review_gate.comandos", "review_gate.commands") in found
    assert ("merge.depois", "merge.after") in found
    assert ("sync.reter", "sync.keep") in found
    assert ("specs.proibir_padroes", "specs.forbidden_patterns") in found
    assert ("specs.proibir_padroes.padrao", "specs.forbidden_patterns.pattern") in found
    assert ("branch_pattern: (?P<fase>)", "branch_pattern: (?P<phase>)") in found


def test_legacy_keys_is_empty_for_english_config_and_missing_file(tmp_path):
    assert config.legacy_keys(tmp_path) == []
    write(tmp_path, NEW_TEXT)
    assert config.legacy_keys(tmp_path) == []


def test_old_value_is_reported_by_legacy_keys(tmp_path):
    write(tmp_path, 'touches_vazio = "livre"\n')
    assert ("touches_vazio", "empty_touches") in config.legacy_keys(tmp_path)
    write(tmp_path, 'empty_touches = "allow"\n')
    assert config.legacy_keys(tmp_path) == []


def test_doctor_warns_about_old_keys_without_failing(repo, tmp_path, capsys):
    db = tmp_path / "s.db"
    write(repo, 'criticos = ["a"]\n')
    cli.main(["--repo", str(repo), "--db", str(db), "doctor"])
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if "critical_paths" in x)
    assert line.startswith("!!") and "criticos" in line
    write(repo, 'critical_paths = ["a"]\n')
    cli.main(["--repo", str(repo), "--db", str(db), "doctor"])
    assert "critical_paths" not in capsys.readouterr().out


def test_init_template_writes_only_english_keys():
    text = init.config_template()
    keys = {f.name for f in dataclasses.fields(config.Config)}
    assert {"critical_paths", "units_glob", "empty_touches"} <= keys
    old_words = (
        "criticos", "fichas_glob", "branch_padrao", "limite_agentes", "max_rodadas",
        "touches_vazio", "integrar", "comandos", "extensoes", "depois", "destino", "intervalo",
        "reter", "proibir_padroes", "{arquivos}", "ficha", "recusar", "livre",
    )  # fmt: skip
    for old in old_words:
        assert old not in text, old
    assert "critical_paths = " in text and "# empty_touches = " in text
    assert 'commands = ["ruff check {files}"]' in text


def test_init_template_uncommented_is_valid_english_config():
    lines = init.config_template().splitlines()
    uncommented = "\n".join(x[2:] for x in lines if re.match(r"# [a-z_]+ = ", x))
    assert tomllib.loads(uncommented)  # parses
