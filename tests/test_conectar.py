"""`bifrost connect|disconnect|doctor`: os comandos de cada cliente, sem tocar em config real."""

import json
import os
import stat
from pathlib import Path

import pytest

from bifrost import cli, conectar, core
from tests.conftest import fase

REPO = Path("/projetos/alvo")
LANC = Path("/opt/bifrost/bin/bifrost-server")
TODOS = lambda c: f"/usr/bin/{c}"  # noqa: E731 - `which` falso: todos instalados


class Falso:
    """Executor falso: registra os comandos e responde por prefixo."""

    def __init__(self, respostas: dict[str, tuple[int, str]] | None = None):
        self.chamadas: list[tuple[list[str], Path | None]] = []
        self.respostas = respostas or {}

    def __call__(self, cmd, cwd=None):
        self.chamadas.append((list(cmd), cwd))
        for prefixo, resp in self.respostas.items():
            if " ".join(cmd).startswith(prefixo):
                return resp
        return 0, ""

    def comandos(self) -> list[str]:
        return [" ".join(c) for c, _ in self.chamadas]


def test_detecta_so_os_clientes_instalados():
    assert conectar.detectar(lambda c: "/x" if c in ("agy", "codex") else None) == ["agy", "codex"]


def test_comandos_de_adicao_de_cada_cliente():
    env = ["BIFROST_REPO=/projetos/alvo", "BIFROST_AGENT=A"]
    add = lambda c: conectar.comando_de_adicao(c, REPO, "A", LANC)  # noqa: E731
    claude = add("claude")
    assert claude[:4] == ["claude", "mcp", "add", "bifrost"] and claude[-2:] == ["--", str(LANC)]
    assert all(f"-e {e}" in " ".join(claude) for e in env)
    agy = add("agy")  # as flags vêm ANTES do nome, exigência do agy
    assert agy.index("bifrost") > max(i for i, x in enumerate(agy) if x == "-e")
    assert agy[-2:] == ["bifrost", str(LANC)]
    gem = add("gemini")
    assert gem[:5] == ["gemini", "mcp", "add", "bifrost", str(LANC)] and "user" in gem
    cod = add("codex")
    assert cod[:3] == ["codex", "mcp", "add"] and "--env" in cod and cod[-2:] == ["--", str(LANC)]
    assert "BIFROST_CLIENT=agy" in agy and "BIFROST_CLIENT=claude-code" in claude


def test_dry_run_nao_executa_e_usa_o_agente_padrao_de_cada_cliente():
    ex = Falso()
    r = conectar.conectar(REPO, ["claude", "agy"], executar=ex, procurar=TODOS, simular=True,
                          lancador=LANC)  # fmt: skip
    assert ex.chamadas == []
    assert [(x.cliente, x.acao, x.detalhe) for x in r] == [
        ("claude", "simulado", "agent claude-1"),
        ("agy", "simulado", "agent gemini-1"),
    ]


def test_conecta_removendo_o_registro_antigo_antes_de_adicionar():
    ex = Falso({"claude mcp get": (1, "")})
    r = conectar.conectar(REPO, ["claude"], executar=ex, procurar=TODOS, lancador=LANC)
    assert [x.acao for x in r] == ["conectado"]
    cmds = ex.comandos()
    assert cmds[0].startswith("claude mcp get") and cmds[1] == "claude mcp remove bifrost -s local"
    assert cmds[2].startswith("claude mcp add bifrost")
    assert ex.chamadas[2][1] == REPO  # o escopo local do Claude pertence ao projeto


def test_ja_conectado_nao_mexe_a_menos_que_force():
    mostra = f"Command: {LANC}\n BIFROST_REPO={REPO}\n BIFROST_AGENT=claude-1"
    ex = Falso({"claude mcp get": (0, mostra)})
    r = conectar.conectar(REPO, ["claude"], executar=ex, procurar=TODOS, lancador=LANC)
    assert [x.acao for x in r] == ["ja_conectado"] and len(ex.chamadas) == 1
    ex2 = Falso({"claude mcp get": (0, mostra)})
    r2 = conectar.conectar(REPO, ["claude"], executar=ex2, procurar=TODOS, lancador=LANC,
                           forcar=True)  # fmt: skip
    assert [x.acao for x in r2] == ["conectado"] and len(ex2.chamadas) == 2  # remove + add


def test_registro_com_outro_agente_e_refeito():
    mostra = f"Command: {LANC}\n BIFROST_REPO={REPO}\n BIFROST_AGENT=outro"
    ex = Falso({"claude mcp get": (0, mostra)})
    r = conectar.conectar(REPO, ["claude"], executar=ex, procurar=TODOS, lancador=LANC)
    assert [x.acao for x in r] == ["conectado"]


def test_falha_do_cliente_e_reportada_e_avisa_que_o_registro_antigo_saiu():
    ex = Falso({"gemini mcp add": (1, "erro de rede")})
    r = conectar.conectar(REPO, ["gemini"], executar=ex, procurar=TODOS, lancador=LANC)
    assert r[0].acao == "falhou" and "erro de rede" in r[0].detalhe
    assert "previous registration was removed" in r[0].detalhe


def test_cliente_ausente_e_pulado_sem_executar_nada():
    ex = Falso()
    r = conectar.conectar(REPO, ["codex"], executar=ex, procurar=lambda _c: None)
    assert [x.acao for x in r] == ["ausente"] and ex.chamadas == []


def test_agent_so_vale_com_um_cliente():
    with pytest.raises(ValueError, match="single --client"):
        conectar.conectar(REPO, ["claude", "agy"], agente="x", executar=Falso(), procurar=TODOS)


def test_desconectar():
    ex = Falso({"agy mcp remove": (1, "não existe")})
    r = conectar.desconectar(REPO, ["claude", "agy"], executar=ex, procurar=TODOS)
    assert [(x.cliente, x.acao) for x in r] == [("claude", "removido"), ("agy", "sem_registro")]


# ── doctor ──────────────────────────────────────────────────────────────────────────────────


def instalados(*nomes: str):
    return lambda c: f"/bin/{c}" if c in nomes else None


def lancador_executavel(tmp_path: Path) -> Path:
    arq = tmp_path / "bifrost-server"
    arq.write_text("#!/bin/sh\n")
    arq.chmod(arq.stat().st_mode | stat.S_IXUSR)
    return arq


def test_doctor_tudo_certo(con, tmp_path):
    fase(con, "a")
    ex = Falso(
        {
            "git -C": (0, "git@x:y/z.git"),
            "claude mcp get": (0, "ok"),
            "agy mcp list": (0, "bifrost stdio enabled"),
        }
    )
    v = conectar.diagnosticar(REPO, caminho_db=tmp_path / "estado" / "state.db",
                              lancador=lancador_executavel(tmp_path), executar=ex,
                              procurar=instalados("uv", "claude", "agy"))  # fmt: skip
    assert [x.nome for x in v] == ["launcher", "uv", "target repository", "phase database",
                                   "open reviews",
                                   "claude: registration", "agy: registration"]  # fmt: skip
    assert all(x.ok for x in v), [x for x in v if not x.ok]


def test_doctor_aponta_cada_falha_com_a_dica(tmp_path):
    ex = Falso({"git -C": (128, ""), "agy mcp list": (0, "No MCP servers configured.")})
    v = {x.nome: x for x in conectar.diagnosticar(
        REPO, caminho_db=tmp_path / "nao-existe.db", lancador=tmp_path / "faltando", executar=ex,
        procurar=lambda c: "/bin/agy" if c == "agy" else None)}  # fmt: skip
    assert not any(x.ok for x in v.values())
    assert "chmod +x" in v["launcher"].dica and "uv" in v["uv"].dica
    assert "origin" in v["target repository"].dica and "bifrost seed" in v["phase database"].dica
    assert v["agy: registration"].dica == "bifrost connect --client agy"


def test_doctor_detecta_registro_desativado_por_pasta_nao_confiavel(tmp_path):
    ex = Falso({"git -C": (0, "x"), "gemini mcp list": (0, "○ bifrost: /x (stdio) - Disabled")})
    v = conectar.diagnosticar(
        REPO, caminho_db=tmp_path / "s.db", lancador=lancador_executavel(tmp_path),
        executar=ex, procurar=instalados("gemini"),
    )  # fmt: skip
    gem = next(x for x in v if x.nome == "gemini: registration")
    assert not gem.ok and "DISABLED" in gem.detalhe and "trust the folder" in gem.dica


def test_sondar_sobe_o_servidor_de_verdade(repo, tmp_path):
    banco = tmp_path / "s.db"
    core.abrir(banco).close()
    v = conectar.sondar_servidor(repo, banco=banco)
    assert v.ok and "14 tools" in v.detalhe


def test_sondar_reporta_falha_do_servidor(repo, tmp_path):
    ruim = tmp_path / "quebrado"
    ruim.write_text("#!/bin/sh\nexit 3\n")
    ruim.chmod(0o755)
    v = conectar.sondar_servidor(repo, banco=tmp_path / "s.db", lancador=ruim)
    assert not v.ok and "uv sync --extra server" in v.dica


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


def test_cli_connect_dry_run_usa_o_repositorio_git_do_diretorio_atual(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    monkeypatch.setattr(conectar.shutil, "which", lambda c: f"/bin/{c}" if c == "agy" else None)
    assert cli.main(["connect", "--dry-run"]) == 0
    saida = capsys.readouterr().out
    assert "agy" in saida and f"BIFROST_REPO={repo}" in saida and "gemini-1" in saida


def test_cli_connect_sem_nenhum_cliente_falha_com_mensagem(repo, monkeypatch, capsys):
    monkeypatch.setattr(conectar.shutil, "which", lambda _c: None)
    assert cli.main(["--repo", str(repo), "connect"]) == 1
    assert "no MCP client" in capsys.readouterr().err


def test_cli_connect_agent_com_varios_clientes_e_recusado(repo, monkeypatch, capsys):
    monkeypatch.setattr(conectar.shutil, "which", lambda c: f"/bin/{c}")
    assert cli.main(["--repo", str(repo), "connect", "--agent", "x"]) == 1
    assert "single --client" in capsys.readouterr().err


def test_cli_sem_repo_fora_de_um_repositorio_git_diz_o_que_fazer(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    assert cli.main(["doctor"]) == 1
    assert "could not find the repository" in capsys.readouterr().err
    assert cli.main(["status"]) == 1  # os demais comandos têm o mesmo padrão
    assert "could not find the repository" in capsys.readouterr().err


def test_comandos_acham_o_repositorio_pelo_diretorio_atual_mesmo_num_worktree(
    con, repo, tmp_path, monkeypatch, capsys
):
    """O agente roda `bifrost wait` de dentro do worktree da fase, sem --repo nem BIFROST_REPO."""
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=1_000_000.0)
    monkeypatch.chdir(repo / ".claude/worktrees/feat-t-a")
    monkeypatch.delenv("BIFROST_REPO", raising=False)
    monkeypatch.setattr(core.Path, "home", lambda: tmp_path / "home")
    assert cli.main(["wait", "--reviews", "--timeout", "0.2", "--intervalo", "0.05"]) == 2
    assert "timed out" in capsys.readouterr().err  # chegou ao banco do repositório certo


def test_raiz_do_repo_resolve_o_checkout_principal_a_partir_de_um_worktree(con, repo):
    fase(con, "a")
    core.start_phase(con, repo, "g1", "a", agora=1_000_000.0)
    wt = repo / ".claude/worktrees/feat-t-a"
    assert conectar.raiz_do_repo(wt) == repo.resolve() and os.access(repo, os.R_OK)


# ── opencode: sem `mcp add`, o registro é a chave mcp.bifrost do opencode.json ─────────────────


def test_opencode_grava_a_entrada_e_preserva_o_resto(tmp_path, monkeypatch):
    arq = tmp_path / "oc.json"
    arq.write_text('{"autoupdate": false, "mcp": {"outro": {"type": "local", "command": ["x"]}}}')
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(arq))
    r = conectar.conectar(tmp_path, ["opencode"], procurar=lambda c: f"/bin/{c}")
    assert r[0].acao == "conectado"
    dado = json.loads(arq.read_text())
    assert dado["autoupdate"] is False and "outro" in dado["mcp"]
    e = dado["mcp"]["bifrost"]
    assert e["type"] == "local" and e["command"] == [str(conectar.LANCADOR)]
    assert e["environment"]["BIFROST_REPO"] == str(tmp_path)
    assert e["environment"]["BIFROST_AGENT"] == "opencode-1"
    assert (tmp_path / "oc.json.bifrost.bak").exists()


def test_opencode_e_idempotente_e_forcar_regrava(tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(tmp_path / "oc.json"))
    achar = lambda c: f"/bin/{c}"  # noqa: E731
    assert conectar.conectar(tmp_path, ["opencode"], procurar=achar)[0].acao == "conectado"
    assert conectar.conectar(tmp_path, ["opencode"], procurar=achar)[0].acao == "ja_conectado"
    assert (
        conectar.conectar(tmp_path, ["opencode"], procurar=achar, forcar=True)[0].acao
        == "conectado"
    )


def test_opencode_com_comentarios_nao_e_reescrito(tmp_path, monkeypatch):
    arq = tmp_path / "oc.json"
    arq.write_text('{\n  // meu comentário\n  "mcp": {}\n}\n')
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(arq))
    r = conectar.conectar(tmp_path, ["opencode"], procurar=lambda c: f"/bin/{c}")
    assert r[0].acao == "falhou" and "register it by hand" in r[0].detalhe
    assert "// meu comentário" in arq.read_text()


def test_opencode_simulado_nao_escreve(tmp_path, monkeypatch):
    arq = tmp_path / "oc.json"
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(arq))
    r = conectar.conectar(tmp_path, ["opencode"], procurar=lambda c: f"/bin/{c}", simular=True)
    assert r[0].acao == "simulado" and not arq.exists()


def test_opencode_desconectar_e_diagnostico(tmp_path, monkeypatch):
    monkeypatch.setenv("BIFROST_OPENCODE_CONFIG", str(tmp_path / "oc.json"))
    achar = lambda c: f"/bin/{c}"  # noqa: E731
    conectar.conectar(tmp_path, ["opencode"], procurar=achar)
    assert conectar._registrado("opencode", tmp_path, None).ok  # type: ignore[arg-type]
    outro = tmp_path / "outro"
    assert "points to" in conectar._registrado("opencode", outro, None).detalhe  # type: ignore[arg-type]
    assert conectar.desconectar(tmp_path, ["opencode"], procurar=achar)[0].acao == "removido"
    assert not conectar._registrado("opencode", tmp_path, None).ok  # type: ignore[arg-type]
