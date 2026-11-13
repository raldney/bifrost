"""`bifrost migrate`: leva um repositório do nome antigo (`ponte`) para o novo, sem perder dado."""

import json
from pathlib import Path

from bifrost import cli, connect, core, guard, migrate
from tests.conftest import commitar, git, phase


class Falso:
    """Executor falso: registra os comandos e responde por prefixo."""

    def __init__(self, respostas: dict[str, tuple[int, str]] | None = None):
        self.chamadas: list[str] = []
        self.respostas = respostas or {}

    def __call__(self, cmd, cwd=None):
        self.chamadas.append(" ".join(cmd))
        for prefix, resp in self.respostas.items():
            if " ".join(cmd).startswith(prefix):
                return resp
        return 1, ""


NENHUM = lambda c: None  # noqa: E731 - `which` falso: nenhum cliente instalado


def _passos(repo: Path, **kw) -> dict[str, migrate.Step]:
    kw.setdefault("lookup", NENHUM)
    return {p.name: p for p in migrate.migrate(repo, **kw)}


def _estado_antigo(repo: Path, *phases: str) -> Path:
    old = migrate.legacy_state(repo)
    con = core.open_db(old / "state.db")
    for f in phases:
        phase(con, f)
    con.close()
    (old / "sync.json").write_text("{}")
    return old


def test_estado_antigo_fica_ao_lado_do_novo_com_o_nome_antigo(repo):
    new = core.state_path(repo).parent
    assert migrate.legacy_state(repo) == new.parent.parent / "ponte" / new.name


def test_move_o_estado_com_as_fases_e_os_arquivos_vizinhos(repo):
    old = _estado_antigo(repo, "a", "b")
    p = _passos(repo)["state"]
    assert p.action == "migrated" and not old.exists() and not old.parent.exists()
    new = core.state_path(repo)
    assert (new.parent / "sync.json").is_file()
    con = core.open_db(new)
    assert con.execute("SELECT count(*) FROM phases").fetchone()[0] == 2
    con.close()


def test_banco_novo_vazio_e_guardado_e_nao_apagado(repo):
    _estado_antigo(repo, "a")
    new = core.state_path(repo)
    core.open_db(new).close()  # um comando rodado antes da migração criou o banco vazio
    p = _passos(repo)["state"]
    assert p.action == "migrated" and "kept as" in p.detail
    assert len(list(new.parent.parent.glob(f"{new.parent.name}.empty-*"))) == 1
    con = core.open_db(new)
    assert con.execute("SELECT count(*) FROM phases").fetchone()[0] == 1
    con.close()


def test_dois_bancos_com_fases_nao_sao_tocados(repo):
    old = _estado_antigo(repo, "a")
    con = core.open_db(core.state_path(repo))
    phase(con, "z")
    con.close()
    p = _passos(repo)["state"]
    assert p.action == "warning" and old.is_dir()


def test_move_o_diretorio_de_config_versionado_com_git_mv(repo):
    commitar(repo, ".ponte/config.toml", "max_agents = 5\n")
    (repo / ".ponte" / "solto.txt").write_text("não versionado\n")
    p = _passos(repo)["config directory"]
    assert p.action == "migrated" and "staged" in p.detail
    assert not (repo / ".ponte").exists() and (repo / ".bifrost" / "solto.txt").is_file()
    assert "R  .ponte/config.toml -> .bifrost/config.toml" in git(repo, "status", "--short")


def test_move_o_diretorio_de_config_nao_versionado(repo):
    (repo / ".ponte").mkdir()
    (repo / ".ponte" / "config.toml").write_text("max_agents = 5\n")
    assert _passos(repo)["config directory"].action == "migrated"
    assert (repo / ".bifrost" / "config.toml").read_text() == "max_agents = 5\n"


def test_config_nos_dois_nomes_nao_e_tocada(repo):
    for d in (".ponte", ".bifrost"):
        (repo / d).mkdir()
        (repo / d / "config.toml").write_text(f"# {d}\n")
    assert _passos(repo)["config directory"].action == "warning"
    assert (repo / ".ponte" / "config.toml").read_text() == "# .ponte\n"


def test_troca_os_marcadores_da_tabela_do_plano(repo):
    text = "# Plano\n<!-- ponte:fila:inicio -->\n| a |\n<!-- ponte:fila:fim -->\nfim\n"
    commitar(repo, "docs/plano.md", text)
    p = _passos(repo)["plan markers"]
    assert p.action == "migrated" and "docs/plano.md" in p.detail
    new = (repo / "docs" / "plano.md").read_text()
    assert new == (
        "# Plano\n<!-- bifrost:queue:start -->\n| a |\n<!-- bifrost:queue:end -->\nfim\n"
    )


def test_reescreve_o_hook_antigo_e_respeita_o_alheio(repo):
    hook = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    hook = hook / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text('#!/bin/sh\n# ponte-hook: managed by `ponte install-hook`\nexec "/x/ponte"\n')
    assert _passos(repo)["pre-commit hook"].action == "migrated"
    assert guard.SIGNATURE in hook.read_text() and "/x/ponte" not in hook.read_text()
    hook.write_text("#!/bin/sh\nmake lint\n")
    assert _passos(repo)["pre-commit hook"].action == "nothing"
    assert hook.read_text() == "#!/bin/sh\nmake lint\n"


def test_simular_nao_altera_nada(repo):
    old = _estado_antigo(repo, "a")
    commitar(repo, ".ponte/config.toml", "max_agents = 5\n")
    commitar(repo, "plano.md", "<!-- ponte:fila:inicio -->\n<!-- ponte:fila:fim -->\n")
    p = _passos(repo, simulate=True)
    assert {p[n].action for n in ("state", "config directory", "plan markers")} == {"simulated"}
    assert old.is_dir() and (repo / ".ponte").is_dir() and not (repo / ".bifrost").exists()
    assert "ponte:fila" in (repo / "plano.md").read_text()
    assert git(repo, "status", "--short") == ""


def test_repetir_a_migracao_nao_faz_nada(repo):
    _estado_antigo(repo, "a")
    commitar(repo, ".ponte/config.toml", "max_agents = 5\n")
    _passos(repo)
    segunda = _passos(repo)
    assert {segunda[n].action for n in ("state", "config directory", "plan markers")} == {"nothing"}


def test_claude_troca_o_registro_mantendo_o_agente(repo):
    ex = Falso(
        {
            "claude mcp get ponte": (0, f"Environment:\n  PONTE_REPO={repo}\n  PONTE_AGENT=rev-2"),
            "claude mcp add bifrost": (0, ""),
            "claude mcp remove ponte": (0, ""),
        }
    )
    p = _passos(repo, runner=ex, lookup=lambda c: "/bin/claude" if c == "claude" else None)
    assert p["claude: registration"].action == "migrated"
    adicao = next(c for c in ex.chamadas if c.startswith("claude mcp add bifrost"))
    assert "BIFROST_AGENT=rev-2" in adicao and f"BIFROST_REPO={repo}" in adicao
    remocao = "claude mcp remove ponte -s local"
    assert ex.chamadas.index(remocao) > ex.chamadas.index(adicao)  # só remove depois de registrar


def test_registro_antigo_e_mantido_quando_o_novo_falha(repo):
    ex = Falso({"codex mcp get ponte": (0, "PONTE_AGENT=codex-1"), "codex mcp add": (1, "boom")})
    p = _passos(repo, runner=ex, lookup=lambda c: "/bin/codex" if c == "codex" else None)
    assert p["codex: registration"].action == "failed"
    assert not any(c.startswith("codex mcp remove ponte") for c in ex.chamadas)


def test_registro_que_aponta_para_outro_repositorio_nao_e_tocado(repo):
    ex = Falso({"codex mcp get ponte": (0, "PONTE_REPO=/outro/repo\nPONTE_AGENT=codex-1")})
    p = _passos(repo, runner=ex, lookup=lambda c: "/bin/codex" if c == "codex" else None)
    assert (
        p["codex: registration"].action == "warning"
        and "/outro/repo" in p["codex: registration"].detail
    )
    assert ex.chamadas == ["codex mcp get ponte"]


def test_cliente_que_so_lista_usa_o_agente_padrao(repo):
    ex = Falso(
        {
            "gemini mcp list": (0, "✓ ponte: /x/bin/ponte-server (stdio) - Connected"),
            "gemini mcp add": (0, ""),
            "gemini mcp remove": (0, ""),
        }
    )
    p = _passos(repo, runner=ex, lookup=lambda c: "/bin/gemini" if c == "gemini" else None)
    assert (
        p["gemini: registration"].action == "migrated"
        and "gemini-1" in p["gemini: registration"].detail
    )
    assert "gemini mcp remove ponte -s user" in ex.chamadas


def test_cliente_sem_registro_antigo_nao_e_tocado(repo):
    ex = Falso({"gemini mcp list": (0, "✓ bifrost: /x (stdio)\n✓ ponteiro: /y (stdio)")})
    p = _passos(repo, runner=ex, lookup=lambda c: "/bin/gemini" if c == "gemini" else None)
    assert p["gemini: registration"].action == "nothing" and ex.chamadas == ["gemini mcp list"]


def test_opencode_troca_a_chave_e_mantem_o_resto(repo):
    file = connect.opencode_file()
    old = {"type": "local", "environment": {"PONTE_REPO": str(repo), "PONTE_AGENT": "oc-9"}}
    file.write_text(json.dumps({"theme": "x", "mcp": {"ponte": old, "outro": {"a": 1}}}))
    p = _passos(repo, lookup=lambda c: "/bin/opencode" if c == "opencode" else None)
    assert p["opencode: registration"].action == "migrated"
    parsed = json.loads(file.read_text())
    assert set(parsed["mcp"]) == {"bifrost", "outro"} and parsed["theme"] == "x"
    assert parsed["mcp"]["bifrost"]["environment"]["BIFROST_AGENT"] == "oc-9"


def test_aponta_as_mencoes_que_sobraram_sem_reescrever(repo, monkeypatch):
    commitar(repo, "CLAUDE.md", "use mcp__ponte__ready_work\n")
    commitar(repo, "notas.md", "o ponteiro apontei\n")
    monkeypatch.setenv("PONTE_REPO", "/x")
    p = _passos(repo)
    assert "1 tracked file(s)" in p["mentions"].detail and "CLAUDE.md" in p["mentions"].detail
    assert "PONTE_REPO" in p["environment"].detail
    assert (repo / "CLAUDE.md").read_text() == "use mcp__ponte__ready_work\n"


def test_cli_migrate_nao_cria_o_banco_novo_e_imprime_os_passos(repo, capsys, monkeypatch):
    monkeypatch.setattr(connect, "detect", lambda lookup=None: [])
    assert cli.main(["--repo", str(repo), "migrate", "--dry-run"]) == 0
    assert not core.state_path(repo).exists()
    assert "nothing to do" in capsys.readouterr().out
    _estado_antigo(repo, "a")
    assert cli.main(["--repo", str(repo), "migrate"]) == 0
    assert "migrated" in capsys.readouterr().out and core.state_path(repo).is_file()


def test_doctor_aponta_o_que_falta_migrar(repo):
    assert cli._check_legacy(repo) == []  # pyright: ignore[reportPrivateUsage]
    _estado_antigo(repo, "a")
    (repo / ".ponte").mkdir()
    (v,) = cli._check_legacy(repo)  # pyright: ignore[reportPrivateUsage]
    assert not v.ok and ".ponte/" in v.detail and v.hint == "bifrost migrate"
